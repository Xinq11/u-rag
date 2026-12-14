import asyncio
import io
import threading
from unittest.mock import patch

import psycopg

from urag.ann import build, names, provision
from urag.parser import parse, split
from urag.types import BGE, Knowledge, Options, Query, Rebuild, Split

from .support import ADMIN, READER, Case


class RetrievalTests(Case):
    async def test_gate_preserves_companion_and_explicit_overrides(self):
        self.fake.reranker = BGE
        await self.push(self.doc("1", text="星河差旅住宿标准"), self.doc("2", text="星河差旅补贴另计"))
        with patch.object(self.fake, "rerank", return_value=[0.41, 0.12]):
            self.assertEqual(len((await self.search())["evidence"]), 2)
            self.assertEqual((await self.search(min_evidence=0.45))["status"], "no_evidence")
            self.assertEqual(len((await self.search(min_score=0.2))["evidence"]), 1)

    async def test_table_constraints_and_multi_value_comparisons(self):
        from urag.search import consistent_row

        header = "仓库 | 品类 | 存量"
        body = header + "\n北仓 | 水果 | 19\n北仓 | 饮料 | 27\n南仓 | 饮料 | 11"
        self.assertFalse(consistent_row("南仓水果存量", header, body))
        self.assertTrue(consistent_row("北仓水果存量", header, body))
        self.assertTrue(consistent_row("南仓和北仓的水果分别有多少", header, body))
        self.assertTrue(consistent_row("南仓饮料", header, body))
        self.assertTrue(consistent_row("南仓水果", header, body + "\n合计 57"))

    async def test_required_terms_checked_on_delivered_text_and_one_row(self):
        await self.push(
            self.doc(
                text="|仓库|品类|存量|\n|---|---|---|\n|北仓|水果|19|\n|北仓|饮料|27|\n|南仓|饮料|11|",
                format="md",
            )
        )

        async def fetch(terms, **kw):
            return (await self.search("仓库", mode="keyword", required_terms=terms, **kw))["status"]

        self.assertEqual(await fetch(["北仓", "存量", "水果"]), "hit")
        self.assertEqual(await fetch(["南仓", "水果"]), "no_evidence")
        self.assertEqual(await fetch(["南仓", "饮料"], max_chars=4), "no_evidence")
        self.assertEqual(await fetch(["南仓", "电话"]), "no_evidence")

    async def test_global_frequencies_and_title_replacement(self):
        async def frequencies():
            rows = await self.sdk.db.read(
                """SELECT term,count(*) AS df FROM er_doc d
               JOIN er_edition e ON e.id=d.active JOIN er_chunk x ON x.edition=coalesce(e.physical,e.id)
               CROSS JOIN LATERAL unnest(x.terms||e.title_terms) t(term,positions,weights)
               WHERE d.kb=%s GROUP BY term""",
                (self.kb,),
            )
            return {r["term"]: r["df"] for r in rows}

        a = self.doc(text="red red blue").model_copy(update={"title": "red"})
        await self.push(a, self.doc("b", text="blue"))
        self.assertEqual(await frequencies(), {"red": 1, "blue": 2, "规则": 1})
        await self.push(a.model_copy(update={"version": 2, "title": "green"}))
        self.assertEqual(await frequencies(), {"red": 1, "green": 1, "blue": 2, "规则": 1})
        await self.done(await self.sdk.rebuild(ADMIN, self.kb, Rebuild(split=Split(child=100))))
        await self.sdk.withdraw(ADMIN, self.kb, "a", 3)
        self.assertEqual(await frequencies(), {"blue": 1, "规则": 1})
        await self.sdk.withdraw(ADMIN, self.kb, "b", 2)
        self.assertEqual(await frequencies(), {})
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["token_count"], 0)

    async def test_backfill_counts_physical_with_active_rename_only_once(self):
        doc = self.doc(text="cobalt sky").model_copy(update={"title": "legacy"})
        await self.push(doc)
        await self.push(doc.model_copy(update={"version": 2, "title": "sky"}))
        await self.sdk.jobs.stop()
        async with self.sdk.db.pool.connection() as c:
            await c.execute("ALTER TABLE er_edition DROP COLUMN lexical_length")
            await c.execute("UPDATE er_edition SET token_count=NULL")
            await c.execute("ALTER TABLE er_kb DROP COLUMN token_count")
        for _ in range(2):
            other = await self.instance(workers=0)
            self.assertEqual((await other.kb(ADMIN, self.kb))["token_count"], 3)
            self.assertEqual(
                (await other.db.get("SELECT lexical_length FROM er_edition WHERE retired_at IS NULL"))[
                    "lexical_length"
                ],
                3,
            )
        self.assertTrue((await self.search("cobalt", mode="keyword"))["evidence"])

    async def test_invisible_content_does_not_affect_ranking(self):
        from urag.types import Source

        await self.push(self.doc("one", text="copper"), self.doc("two", text="silver"))

        async def order():
            return [
                r["external_id"]
                for r in (await self.search("copper silver", mode="keyword"))["evidence"]
            ]

        base = await order()
        self.assertEqual(set(base), {"one", "two"})
        common = "copper" if base[0] == "one" else "silver"
        await self.push(*(self.doc(str(i), text=common, acl=["u:nobody"]) for i in range(10)))
        self.assertEqual(await order(), base)
        source = await self.sdk.save_source(
            ADMIN,
            self.kb,
            Source(
                name="source",
                options={"documents": [self.doc("source", text=common).model_dump(mode="json")]},
            ),
        )
        await self.done(await self.sdk.sync(ADMIN, self.kb, source))
        self.assertEqual((await order())[0], base[1])
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["active_chunks"], 13)
        await self.sdk.save_source(ADMIN, self.kb, Source(name="source", enabled=False), source)
        self.assertEqual(await order(), base)
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["active_chunks"], 12)
        await self.sdk.save_source(ADMIN, self.kb, Source(name="source"), source)
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["active_chunks"], 13)
        await self.sdk.remove_source(ADMIN, self.kb, source)
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["active_chunks"], 12)

    async def test_checkout_budget_reserves_admin_and_heartbeat(self):
        from contextlib import AsyncExitStack

        from urag.runtime import work_as

        other = await self.instance(pool_size=4, workers=1)
        async with AsyncExitStack() as stack:
            for name in ("ingest", "query"):
                with work_as(name):
                    await stack.enter_async_context(other.db.pool.connection())
                    with self.assertRaises(TimeoutError):
                        async with asyncio.timeout(0.1):
                            await other.db.read("SELECT 1")
            async with asyncio.timeout(3):
                await stack.enter_async_context(other.db.pool.connection())
                with work_as("heartbeat"):
                    self.assertTrue(await other.db.read("SELECT 1"))

    async def test_ingest_during_sixteen_library_queries(self):
        # Exercise both workers and both retrieval lanes in a four-connection pool.
        await self.sdk.jobs.stop()
        sdk = await self.instance(workers=2, pool_size=4, ingest_parallel=8, cache_size=0)
        ids = [
            (await sdk.create(ADMIN, Knowledge(name="multiple" + str(i), acl=["*"])))["id"]
            for i in range(16)
        ]
        jobs = [
            await sdk.import_texts(ADMIN, k, [self.doc(str(i)) for i in range(24)]) for k in ids[:2]
        ]

        async def search(i):
            res = await sdk.search(READER, Query(query="星河差旅" + str(i), kbs=ids, mode="hybrid"))
            self.assertFalse(res["reasons"])

        await asyncio.gather(*(search(i) for i in range(4)))
        for task in jobs:
            await self.done(task)
        result = await sdk.search(READER, Query(query="星河差旅", kbs=ids))
        self.assertEqual(result["status"], "hit")
        self.assertTrue(all(r["kb"] in ids[:2] for r in result["evidence"]))

    async def test_rare_term_survives_common_candidates(self):
        for n in range(3):
            await self.push(*(self.doc(str(n * 80 + i), text="routine " * 8) for i in range(80)))
        await self.push(self.doc("rare", text="cobalt"))
        result = await self.search("routine cobalt", mode="keyword")
        self.assertEqual(result["evidence"][0]["external_id"], "rare")

    async def test_late_intersection_beats_early_partial_matches(self):
        for word in ["alpha", "beta", "gamma"]:
            await self.push(*(self.doc(f"{word}{i}", text=word) for i in range(90)))
        await self.push(self.doc("joint", text="alpha beta gamma"))
        async with self.sdk.db.pool.connection() as c:
            await c.execute(
                "SELECT gin_clean_pending_list(inhrelid) FROM pg_inherits WHERE inhparent='er_sparse'::regclass"
            )
            await c.execute("ANALYZE er_chunk")
        result = await self.search("alpha beta gamma", mode="keyword")
        self.assertEqual(result["evidence"][0]["external_id"], "joint")
        # A header and a body can contribute different terms.
        await self.push(
            self.doc("joint", version=2, text="beta gamma").model_copy(update={"title": "alpha"})
        )
        result = await self.search("alpha beta gamma", mode="keyword")
        self.assertEqual(result["evidence"][0]["external_id"], "joint")

    async def test_migration_copy_allows_unrelated_reads_and_rollback(self):
        async with self.sdk.db.pool.connection() as conn:
            await conn.execute("CREATE TABLE er_chunk_shared PARTITION OF er_chunk DEFAULT")
        self.sdk.options.partition_on_create = False
        self.kb = (await self.sdk.create(ADMIN, Knowledge(name="moving", acl=["*"])))["id"]
        await self.push()
        other = (await self.sdk.create(ADMIN, Knowledge(name="other", acl=["*"])))["id"]
        await self.done(await self.sdk.import_texts(ADMIN, other, [self.doc()]))
        async with self.sdk.db.pool.connection() as conn, conn.transaction(force_rollback=True):
            commands = iter(provision(self.kb, migrate=True))
            await conn.execute(next(commands))
            await conn.execute(next(commands))
            self.assertFalse(
                await (
                    await conn.execute("SELECT id FROM er_chunk_shared WHERE kb=%s", (self.kb,))
                ).fetchall()
            )
            async with asyncio.timeout(2):
                self.assertTrue(
                    await self.sdk.db.get("SELECT id FROM er_chunk_shared WHERE kb=%s", (other,))
                )
                self.assertTrue(
                    await self.sdk.db.read(
                        "UPDATE er_chunk_shared SET body=body WHERE kb=%s RETURNING id", (other,)
                    )
                )
        self.assertTrue(await self.sdk.db.get("SELECT id FROM er_chunk_shared WHERE kb=%s", (self.kb,)))

    async def test_live_writer_waits_for_legacy_move_and_uses_new_partition(self):
        async with self.sdk.db.pool.connection() as c:
            await c.execute("CREATE TABLE er_chunk_shared PARTITION OF er_chunk DEFAULT")
        self.sdk.options.partition_on_create = False
        self.kb = (await self.sdk.create(ADMIN, Knowledge(name="moving", acl=["*"])))["id"]
        await self.push()
        moved, release = threading.Event(), threading.Event()

        def slow_copy(*args, **kwargs):
            for step in provision(*args, **kwargs):
                yield step
                if "WITH moved" in step.as_string():
                    moved.set()
                    if not release.wait(8):
                        raise TimeoutError

        def migrate():
            with psycopg.connect(self.dsn, autocommit=True) as c:
                return build(c, self.kb, partition=True)

        with patch("urag.ann.provision", slow_copy):
            future = asyncio.create_task(asyncio.to_thread(migrate))
            try:
                self.assertTrue(await asyncio.to_thread(moved.wait, 4))
                task = await self.sdk.import_texts(
                    ADMIN, self.kb, [self.doc("concurrent", text="another record")]
                )
                async with asyncio.timeout(3):
                    while not await self.sdk.db.read(
                        """SELECT FROM pg_locks w JOIN pg_locks h
                           USING(locktype,database,classid,objid,objsubid)
                           WHERE w.locktype='advisory' AND NOT w.granted AND h.granted
                           AND w.mode='ShareLock' AND h.mode='ExclusiveLock'
                           AND h.objid=(hashtextextended(%s,3) & 4294967295)::oid""",
                        (self.kb,),
                    ):
                        await asyncio.sleep(0.02)
            finally:
                release.set()
                await future
        await self.done(task)
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["partition"], "dedicated")
        rows = await self.sdk.db.read(
            "SELECT tableoid::regclass::text AS leaf FROM er_chunk WHERE kb=%s", (self.kb,)
        )
        self.assertEqual([r["leaf"] for r in rows], [names(self.kb)[0]] * 2)

    async def test_graph_lifecycle(self):
        self.fake.dimension = 768
        async with self.sdk.db.pool.connection() as conn:
            await conn.execute("CREATE TABLE er_chunk_shared PARTITION OF er_chunk DEFAULT")
        for i, automatic in enumerate([False, False, True]):
            self.sdk.options.partition_on_create = None if automatic else False
            self.kb = (await self.sdk.create(ADMIN, Knowledge(name=f"book{i}", acl=["*"])))["id"]
            part, idx = names(self.kb)

            async def exists(name):
                return (
                    await self.sdk.db.get("SELECT to_regclass(%s) IS NOT NULL AS present", (name,))
                )["present"]

            self.assertEqual(await exists(part), automatic)
            self.assertEqual(
                (await self.sdk.kb(ADMIN, self.kb))["partition"], "dedicated" if automatic else "shared"
            )
            await self.push()
            chunk = (await self.search(mode="keyword"))["evidence"][0]["chunk_id"]

            def provision(move):
                with psycopg.connect(self.dsn, autocommit=True) as c:
                    return build(c, self.kb, partition=move)

            self.sdk.options.result_cache = False
            await asyncio.to_thread(provision, False)
            if i == 1:
                await asyncio.to_thread(provision, True)
                self.assertTrue(await exists(part))
            self.assertEqual((await self.search(mode="keyword"))["evidence"][0]["chunk_id"], chunk)
            self.assertTrue(await exists(idx))
            await self.sdk.delete_kb(ADMIN, self.kb)
            self.assertFalse(await exists(idx))
            self.assertFalse(await exists(part))

    async def test_default_partition_without_startup_ddl(self):
        from urag import RAG

        async with RAG(
            self.dsn,
            models=[self.fake],
            initialize=False,
            options=Options(workers=0, scheduler=False),
            root=self.tmp.name,
        ) as sdk:
            kb = (await sdk.create(ADMIN, Knowledge(name="managed")))["id"]
            self.assertTrue(
                await sdk.db.read(
                    "SELECT 1 FROM pg_inherits WHERE inhparent='er_chunk'::regclass AND inhrelid=to_regclass(%s)",
                    (names(kb)[0],),
                )
            )

    async def test_fanout_and_plan_reuse(self):
        self.fake.dimension = 768
        sdk = await self.instance(pool_size=4, workers=0, result_cache=False, exact_max_chunks=0)
        kbs = [(await sdk.create(ADMIN, Knowledge(name=str(i), acl=["*"])))["id"] for i in range(16)]
        q = Query(query="hello", kbs=kbs, mode="vector")
        await sdk.search(READER, q)
        self.assertEqual(sdk.stats.counts["ann_plan_checks"], 16)
        await sdk.db.read("UPDATE er_kb SET epoch=epoch+1 RETURNING id")
        await asyncio.gather(
            *(sdk.search(READER, q.model_copy(update={"query": str(i)})) for i in range(4))
        )
        self.assertEqual(sdk.stats.counts["ann_plan_checks"], 16)
        self.assertEqual(sdk.stats.counts["dense_exact"], 80)

    async def test_xlsx_nested_headers_rectangles_and_second_table(self):
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        for row in [
            ["区域", "费用", None],
            [None, "原价", "折后"],
            ["南区", 16, 12],
            [],
            ["省", "市", "类型", "编号"],
            ["沿海", None, "普快", 5],
            [None, None, "加急", 6],
        ]:
            sheet.append(row)
        for area in ["A1:A2", "B1:C1", "A6:B7"]:
            sheet.merge_cells(area)
        data = io.BytesIO()
        book.save(data)
        rows = await parse(data.getvalue(), "xlsx", Options())
        self.assertEqual([r.row for r in rows], [3, 6, 7])
        self.assertEqual(rows[0].header, "区域 | 费用 / 原价 | 费用 / 折后")
        self.assertEqual(rows[-1].text, "沿海 | 沿海 | 加急 | 6")
        parents = split(rows, Split(), Options())
        self.assertEqual(len(parents), 2)
        self.assertIn("费用 / 折后：12", parents[0].children[0][1])
        self.assertIn("类型：加急", parents[1].children[-1][1])
