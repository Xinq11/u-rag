"""Integration tests for per-KB publication, recovery and failure boundaries."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import psycopg

from urag import index
from urag.ann import build
from urag.connectors import Page
from urag.types import BGE, Change, DocumentError, Knowledge, Source

from .support import ADMIN, OTHER, Case
from .test_sync import Feed


class Boundaries(Case):
    async def test_long_kb_lock_does_not_repeat_indexing(self):
        ready, release = asyncio.Event(), asyncio.Event()
        write = index.write_chunks

        async def delay(*args):
            await write(*args)
            ready.set()
            await release.wait()

        with patch.object(index, "write_chunks", delay):
            task = await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
            await asyncio.wait_for(ready.wait(), 4)
            async with self.sdk.db.write(self.kb):
                release.set()
                await asyncio.sleep(0.8)
                self.assertTrue(
                    await self.sdk.db.read("SELECT id FROM er_edition WHERE published_at IS NULL")
                )
                self.assertFalse((await self.search())["evidence"])
            await self.done(task)
        self.assertEqual(self.fake.calls["ingest"], 1)
        self.assertTrue((await self.search())["evidence"])

    async def test_lease_recovery_at_commit_boundary(self):
        await self.sdk.jobs.stop()
        task = await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
        self.sdk.options.lease_seconds = 60
        old = await self.sdk.jobs.claim()
        payload = (await self.sdk.db.get("SELECT payload FROM er_item WHERE task=%s", (task,)))[
            "payload"
        ]
        real = self.sdk.db.write

        @asynccontextmanager
        async def die(kb):
            if await self.sdk.db.read("SELECT id FROM er_edition WHERE published_at IS NULL"):
                raise asyncio.CancelledError()
            async with real(kb) as c:
                yield c

        with patch.object(self.sdk.db, "write", die), self.assertRaises(asyncio.CancelledError):
            await index.index_item(self.sdk, old, payload, attempts=1)
        self.assertFalse((await self.search())["evidence"])
        await self.sdk.collect(ADMIN, self.kb)
        await self.sdk.db.read("UPDATE er_task SET lease_until=now() RETURNING id")
        new = await self.sdk.jobs.claim()
        await self.sdk.jobs.execute(new)
        await self.done(task)
        self.assertTrue((await self.search())["evidence"])
        self.assertEqual(self.fake.calls["ingest"], 1)
        self.assertEqual(len(await self.sdk.db.read("SELECT id FROM er_edition")), 1)

    async def test_concurrent_purge_does_not_wait_on_its_own_writer(self):
        ready, release = asyncio.Event(), asyncio.Event()
        writer = None
        write = index.write_chunks

        async def pause(c, *args):
            nonlocal writer
            writer = c.info.backend_pid
            await write(c, *args)
            ready.set()
            await release.wait()

        with patch.object(index, "write_chunks", pause):
            await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
            await asyncio.wait_for(ready.wait(), 4)
            purge = asyncio.create_task(self.sdk.delete_kb(ADMIN, self.kb))
            try:
                async with asyncio.timeout(3):
                    while not await self.sdk.db.read(
                        "SELECT 1 FROM pg_stat_activity WHERE %s=ANY(pg_blocking_pids(pid))", (writer,)
                    ):
                        await asyncio.sleep(0.01)
            finally:
                release.set()
                await asyncio.wait_for(purge, 4)
        self.assertFalse(await self.sdk.db.read("SELECT id FROM er_edition"))

    async def test_rename_preserves_physical_chunks(self):
        await self.push()
        before = await self.sdk.db.read("SELECT id FROM er_chunk")
        await self.push(self.doc(version=2).model_copy(update={"title": "新标题"}))
        self.assertEqual(before, await self.sdk.db.read("SELECT id FROM er_chunk"))
        self.assertTrue((await self.search("新标题", mode="keyword"))["evidence"])
        self.assertFalse((await self.search("规则", mode="keyword"))["evidence"])

    async def test_fault_class_and_explicit_retry(self):
        f = Feed()
        self.sdk.syncer.connectors["f"] = f
        source = await self.sdk.save_source(ADMIN, self.kb, Source(name="f", connector="f"))

        async def sync(status):
            t = await self.sdk.sync(ADMIN, self.kb, source)
            await self.done(t, status)
            return t

        await sync("succeeded")
        f.items = {"broken": 1, "ok": 1}
        f.rev = 2
        old = f.read
        reads = []

        async def broken(spec, change):
            if change.external_id == "broken":
                reads.append(change.version)
                return bytes([255])
            return await old(spec, change)

        with patch.object(f, "read", broken):
            task = await sync("partial")
            state = await self.sdk.source(ADMIN, self.kb, source)
            self.assertEqual(
                (state["cursor_value"], state["quarantined_docs"], state["last_error"]),
                ("2", 1, "invalid_text"),
            )
            await sync("succeeded")
            f.items = {}
            await sync("succeeded")
            self.assertEqual(reads, [1])
        await self.done(await self.sdk.retry(ADMIN, task))
        self.assertEqual((await self.sdk.source(ADMIN, self.kb, source))["quarantined_docs"], 0)

    async def test_unsafe_failure_keeps_checkpoint(self):
        f = Feed()
        self.sdk.syncer.connectors["f"] = f
        source = await self.sdk.save_source(ADMIN, self.kb, Source(name="f", connector="f"))
        await self.done(await self.sdk.sync(ADMIN, self.kb, source))
        f.items = {"bad": 1, "offline": 1}
        f.rev = 2

        async def read(spec, change):
            if change.external_id == "bad":
                return b""
            raise OSError()

        f.read = read
        await self.done(await self.sdk.sync(ADMIN, self.kb, source), "failed")
        self.assertEqual((await self.sdk.source(ADMIN, self.kb, source))["cursor_value"], "1")

    async def test_failed_commit_keeps_snapshot_blocked(self):
        feed = Feed()
        self.sdk.syncer.connectors["f"] = feed
        source = await self.sdk.save_source(ADMIN, self.kb, Source(name="f", connector="f"))
        original = self.sdk.syncer.finish

        async def interrupted(c, task, error):
            await original(c, task, error)
            if not error:
                raise ConnectionError()

        with patch.object(self.sdk.syncer, "finish", interrupted):
            await self.done(await self.sdk.sync(ADMIN, self.kb, source), "partial")
        state = await self.sdk.source(ADMIN, self.kb, source)
        self.assertIsNone(state["cursor_value"])
        self.assertIsNone(state["last_sync_at"])
        self.assertTrue(state["last_error"])

    async def test_bounded_parallel_binary_download_and_custom_content_error(self):
        changes = [Change(external_id=str(i), title=str(i), version=1, format="docx") for i in range(5)]
        adapter = Feed()
        adapter.page = AsyncMock(return_value=Page(changes, None, "next", True))
        active = peak = 0
        together = asyncio.Event()

        async def read(spec, change):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            if active == 2:
                together.set()
            await asyncio.wait_for(together.wait(), 2)
            active -= 1
            raise DocumentError("unsupported_source_encoding")

        adapter.read = read
        self.sdk.syncer.connectors["f"] = adapter
        source = await self.sdk.save_source(ADMIN, self.kb, Source(name="f", connector="f"))
        await self.done(await self.sdk.sync(ADMIN, self.kb, source), "failed")
        self.assertEqual(peak, self.sdk.options.parse_concurrency)
        state = await self.sdk.source(ADMIN, self.kb, source)
        self.assertEqual((state["cursor_value"], state["quarantined_docs"]), ("next", 5))
        await self.done(await self.sdk.sync(ADMIN, self.kb, source))

    async def test_busy_tenant_does_not_stop_scheduler(self):
        await self.sdk.jobs.stop()
        self.sdk.options.queue_size = 1
        other = (await self.sdk.create(OTHER, Knowledge(name="other")))["id"]
        await self.sdk.save_source(ADMIN, self.kb, Source(name="a"))
        await self.sdk.save_source(OTHER, other, Source(name="b"))
        await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
        await self.sdk.db.read(
            "UPDATE er_source SET next_run=now()-interval '1 day'*(CASE WHEN kb=%s THEN 2 ELSE 1 END) RETURNING id",
            (self.kb,),
        )
        await self.sdk.syncer.schedule_due()
        self.assertTrue(await self.sdk.db.read("SELECT id FROM er_task WHERE kb=%s", (other,)))
        self.assertEqual(self.sdk.stats.counts["schedule_deferred"], 1)

    async def test_semantic_candidate_reaches_model_independent_of_family(self):
        self.fake.reranker = BGE
        await self.push(self.doc(text="ZL-20 至 ZL-50 均由质保部负责"))
        with patch.object(self.fake, "rerank", return_value=[0.9]) as rank:
            self.assertTrue((await self.search("ZL-34 是谁负责"))["evidence"])
            rank.assert_awaited_once()
        self.assertFalse((await self.search("ZL-34 是谁负责", strict_codes=True))["evidence"])

    async def test_partition_and_cli(self):
        self.fake.dimension = 768
        self.kb = (await self.sdk.create(ADMIN, Knowledge(name="graph", acl=["*"])))["id"]

        def provision():
            with psycopg.connect(self.dsn, autocommit=True) as c:
                return build(c, self.kb, partition=True)

        idx = await asyncio.to_thread(provision)
        self.assertTrue(
            await self.sdk.db.read(
                "SELECT 1 FROM pg_index WHERE indexrelid=%s::regclass AND indisvalid", (idx,)
            )
        )
        await self.push()
        # The planner reasonably prefers a scan for a one-row table.
        async with self.sdk.db.pool.connection() as c:
            await c.execute(
                """INSERT INTO er_chunk(kb,edition,parent,pos,body,terms,input_hash,embedding)
              SELECT kb,edition,parent,pos,body,terms,input_hash,embedding
              FROM er_chunk CROSS JOIN generate_series(1,1500) WHERE kb=%s""",
                (self.kb,),
            )
            await c.execute("ANALYZE er_chunk")
        self.sdk.options.exact_max_chunks = 0
        self.assertTrue((await self.search(mode="vector"))["evidence"])
        self.assertEqual(self.sdk.stats.counts["dense_ann"], 1)
        await self.sdk.withdraw(ADMIN, self.kb, "a", 2)
        self.assertFalse((await self.search(mode="vector"))["evidence"])
