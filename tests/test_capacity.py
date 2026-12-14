import asyncio
import math
from contextlib import AsyncExitStack
from unittest.mock import patch

from urag.ann import names
from urag.runtime import work_as
from urag.search import keyword_sql
from urag.types import Error, Knowledge, Patch, Retention, Text
from urag_models.local import cpu_threads

from .support import ADMIN, Case


class Capacity(Case):
    async def test_negative_table_evidence_survives(self):
        await self.push(self.doc(text="|类别|处理|\n|---|---|\n|餐费|报销|\n|车费|自费|", format="md"))
        result = await self.search("车费可以报销吗", mode="keyword", min_score=0)
        self.assertTrue(any("车费" in r["text"] and "自费" in r["text"] for r in result["evidence"]))

    async def test_queries_can_borrow_unused_capacity(self):
        sdk = await self.instance(workers=1, pool_size=8)
        async with AsyncExitStack() as s, asyncio.timeout(2):
            with work_as("query"):
                for _ in range(6):
                    await s.enter_async_context(sdk.db.pool.connection())
            await s.enter_async_context(sdk.db.pool.connection())
            with work_as("heartbeat"):
                await s.enter_async_context(sdk.db.pool.connection())

    async def test_partition_failure_is_atomic_and_never_silent(self):
        info = await self.sdk.kb(ADMIN, self.kb)
        self.assertEqual(info["partition"], "dedicated")
        self.assertFalse(
            await self.sdk.db.read(
                "SELECT FROM pg_partitioned_table WHERE partrelid='er_chunk'::regclass AND partdefid<>0"
            )
        )
        name = Knowledge(name="busy", acl=["*"])
        self.sdk.options.partition_on_create = False
        with self.assertRaisesRegex(Error, "shared_partition_missing"):
            await self.sdk.create(ADMIN, name)
        self.sdk.options.partition_on_create = None
        async with self.sdk.db.pool.connection() as c:
            await c.execute("LOCK ONLY er_chunk IN SHARE UPDATE EXCLUSIVE MODE")
            with self.assertRaisesRegex(Error, "partition_busy"):
                await self.sdk.create(ADMIN, name)
        info = await self.sdk.create(ADMIN, name)
        self.assertEqual(info["partition"], "dedicated")
        self.assertEqual({r["partition"] for r in await self.sdk.list_kbs(ADMIN)}, {"dedicated"})
        self.assertTrue(
            await self.sdk.db.read(
                "SELECT FROM pg_inherits WHERE inhrelid=to_regclass(%s)", (names(info["id"])[0],)
            )
        )

    async def test_lexical_signals_use_only_delivered_excerpt(self):
        await self.push(self.doc(text="alpine map and trail guide"))
        for mode in ("keyword", "vector", "hybrid", "rerank"):
            item = (await self.search("alpine summit alpine", mode=mode, min_score=0))["evidence"][0]
            self.assertEqual(item["missing_terms"], ["summit"])
            self.assertEqual(item["lexical_coverage"], 0.5)
        item = (await self.search("alpine guide", mode="keyword", max_chars=6, min_score=0))[
            "evidence"
        ][0]
        self.assertIn("guide", item["missing_terms"])
        self.assertNotIn("guide", item["text"])

    async def test_joint_terms_beat_noisy_singletons_before_candidate_cutoff(self):
        await self.push(self.doc(text="alpha"))
        async with self.sdk.db.pool.connection() as c:
            await c.execute("""INSERT INTO er_chunk(kb,edition,parent,pos,body,terms,input_hash,embedding)
                SELECT kb,edition,parent,i,'body',to_tsvector('simple',CASE
                  WHEN i=1200 THEN 'alpha beta gamma delta'
                  WHEN i BETWEEN 700 AND 950 THEN 'hello'
                  ELSE (ARRAY['alpha','beta','gamma','delta'])[1+mod(i,4)] END),
                  input_hash,embedding FROM er_chunk CROSS JOIN generate_series(1,1200) i""")
            await c.execute("UPDATE er_edition SET chunk_count=1201")
        for words in ("alpha beta gamma delta hello", "alpha beta gamma delta hello absent"):
            p = dict(
                kb=self.kb,
                tenant=ADMIN.tenant,
                grants=["*", "d:ops"],
                model=self.fake.embedding,
                dims=8,
                filters="{}",
                terms=words.split(),
                tsq=" | ".join(words.split()),
                codes="",
                bonus=None,
                width=40,
            )
            hits = await self.sdk.db.read(keyword_sql(p), p)
            self.assertEqual(hits[0]["pos"], 1200)
            self.assertEqual(len(hits), 40)

    async def test_rare_entity_and_core_intersection_both_reach_ranking(self):
        await self.push(self.doc(text="background"))
        async with self.sdk.db.pool.connection() as c:
            await c.execute("""INSERT INTO er_chunk(kb,edition,parent,pos,body,terms,input_hash,embedding)
                SELECT kb,edition,parent,i,'body',to_tsvector('simple',CASE
                  WHEN i=4095 THEN 'nacre annex office'
                  WHEN i<=1024 THEN 'office policy review process'
                  ELSE 'background' END),input_hash,embedding
                FROM er_chunk CROSS JOIN generate_series(1,4095) i""")
            await c.execute("UPDATE er_edition SET chunk_count=4096")
        words = "nacre annex office policy review process".split()
        p = dict(
            kb=self.kb,
            tenant=ADMIN.tenant,
            grants=["*", "d:ops"],
            model=self.fake.embedding,
            dims=8,
            filters="{}",
            terms=words,
            tsq=" | ".join(words),
            codes="",
            bonus=None,
            width=40,
        )
        hits = await self.sdk.db.read(keyword_sql(p), p)
        self.assertEqual(hits[0]["pos"], 4095)
        self.assertEqual(len(hits), 40)
        self.assertTrue(all(1 <= h["pos"] <= 1024 for h in hits[1:]))

    async def test_lexical_signals_include_title_without_joining_words(self):
        await self.push(self.doc(text="路径指南"))
        hit = (await self.search("规则路径", mode="keyword", min_score=0))["evidence"][0]
        self.assertEqual(hit["missing_terms"], ["则路"])
        self.assertAlmostEqual(hit["lexical_coverage"], 2 / 3, places=6)

    async def test_vector_only_client_without_optional_tokenizer(self):
        await self.push()
        async with self.sdk.db.pool.connection() as c:
            await c.execute(
                """UPDATE er_kb SET config=jsonb_set(config,'{split,segmenter}','"jieba"')"""
            )
        with patch.dict("sys.modules", {"jieba": None}):
            hit = (await self.search(mode="vector"))["evidence"][0]
            self.assertIsNone(hit["lexical_coverage"])
            self.assertEqual(hit["missing_terms"], [])

    def test_thread_budget_under_cpu_quota(self):
        with (
            patch("os.sched_getaffinity", return_value=set(range(8)), create=True),
            patch("pathlib.Path.read_text", return_value="400000 100000"),
        ):
            self.assertEqual(cpu_threads(8), 4)
            self.assertEqual(cpu_threads(3), 3)
            self.assertEqual(cpu_threads(1), 1)

    async def test_upgrade_replaces_short_index_without_losing_children(self):
        await self.push(self.doc(text="orchard"))
        await self.sdk.jobs.stop()
        async with self.sdk.db.pool.connection() as c:
            await c.execute("DROP INDEX er_child_order")
            await c.execute("CREATE INDEX er_children ON er_chunk(edition,parent)")
        for _ in range(2):
            other = await self.instance(workers=0)
            indexes = await other.db.read("""SELECT pg_get_indexdef(indexrelid) AS definition FROM pg_index
              WHERE indrelid='er_chunk'::regclass AND indexrelid IN
                (to_regclass('er_child_order'),to_regclass('er_children'))""")
            self.assertEqual(len(indexes), 1)
            self.assertIn("(edition, parent, pos)", indexes[0]["definition"])
        self.assertTrue((await self.search("orchard", mode="keyword"))["evidence"])

    async def test_bm25_title_overlap_acl_and_upgrade(self):
        await self.push(
            *(
                Text(
                    external_id=str(i),
                    version=1,
                    title=t,
                    text=b,
                    acl=["u:hidden"] if i == 3 else ["*"],
                )
                for i, (t, b) in enumerate(
                    [
                        ("alpha", "alpha beta"),
                        ("beta", "alpha noise"),
                        ("gamma", "beta"),
                        ("alpha", "alpha alpha beta"),
                    ]
                )
            )
        )
        p = dict(
            kb=self.kb,
            tenant=ADMIN.tenant,
            grants=["*", "d:ops"],
            model=self.fake.embedding,
            dims=8,
            filters="{}",
            terms=["alpha", "beta"],
            tsq="alpha | beta",
            codes="",
            bonus=None,
            width=40,
        )

        def bm(tf, df, length):
            return math.log(4 / (df + 0.5)) * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / (8 / 3)))

        expected = [bm(2, 2, 3) + bm(1, 3, 3), bm(1, 2, 3) + bm(1, 3, 3), bm(1, 3, 2)]
        records = await self.sdk.db.read(keyword_sql(p), p)
        self.assertEqual(len(records), len(expected))
        for r, score in zip(records, expected, strict=True):
            self.assertAlmostEqual(float(r["rank"]), score, places=9)
        self.assertEqual(await self.sdk.db.read(keyword_sql(p), dict(p, width=1)), records[:1])
        await self.sdk.jobs.stop()
        async with self.sdk.db.pool.connection() as c:
            self.assertIsNone(
                (
                    await (
                        await c.execute("SELECT to_regclass(current_schema()||'.er_posting') AS old")
                    ).fetchone()
                )["old"]
            )
        other = await self.instance(workers=0)
        self.assertEqual(await other.db.read(keyword_sql(p), p), records)

    async def test_collect_keeps_gin_matches_until_last_active_alias_retires(self):
        await self.sdk.update(ADMIN, self.kb, Patch(retention=Retention(index_days=0)))
        doc = self.doc(text="cobalt")
        await self.push(doc)
        await self.push(doc.model_copy(update={"version": 2, "title": "new title"}))
        await self.sdk.collect(ADMIN, self.kb)
        self.assertTrue((await self.search("cobalt", mode="keyword"))["evidence"])
        await self.push(self.doc(version=3, text="silver"))
        await self.sdk.collect(ADMIN, self.kb)
        self.assertTrue(
            await self.sdk.db.read("SELECT id FROM er_edition WHERE retired_at IS NOT NULL")
        )
        self.assertFalse((await self.search("cobalt", mode="keyword"))["evidence"])
        self.assertTrue((await self.search("silver", mode="keyword"))["evidence"])
