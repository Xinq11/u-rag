"""Regression cases for retrieval, publication, ingestion and isolation."""

import asyncio
import io
import unittest
from unittest.mock import patch

import httpx

from urag import index
from urag.parser import parse, tokens
from urag.types import Access, Error, Knowledge, Options, Patch, Rebuild, Retention, Source, Split, Sync
from urag_server.api import create_app

from .support import ADMIN, OTHER, Case
from .test_sync import Feed


class Publication(Case):
    async def test_versions_share_physical_chunks_and_survive_gc(self):
        await self.push()
        ids = await self.sdk.db.read("SELECT id FROM er_chunk")
        await self.done(
            await self.sdk.permissions(
                ADMIN, self.kb, Access(external_id="a", version=2, acl=["d:ops"])
            )
        )
        await self.push(self.doc("a", 3, link="https://example.org/", metadata={"city": "上海"}))
        await self.sdk.update(ADMIN, self.kb, Patch(retention=Retention(index_days=0, history_days=0)))
        await self.sdk.collect(ADMIN, self.kb)
        self.assertEqual(ids, await self.sdk.db.read("SELECT id FROM er_chunk"))
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["active_chunks"], len(ids))
        self.assertFalse((await self.search(filters={"city": "北京"}))["evidence"])
        hit = (await self.search(filters={"city": "上海"}))["evidence"][0]
        self.assertEqual((hit["version"], hit["link"]), (3, "https://example.org/"))
        self.assertEqual(self.fake.calls["ingest"], 1)
        await self.sdk.withdraw(ADMIN, self.kb, "a", 4)
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["active_chunks"], 0)
        await self.sdk.collect(ADMIN, self.kb)
        self.assertFalse(await self.sdk.db.read("SELECT id FROM er_chunk"))

    async def test_revoke_during_physical_write(self):
        await self.push()
        started = asyncio.Event()
        release = asyncio.Event()
        original = index.write_chunks

        async def slow(*args):
            await original(*args)
            started.set()
            await release.wait()

        with patch.object(index, "write_chunks", slow):
            task = await self.sdk.import_texts(ADMIN, self.kb, [self.doc("a", 2, "星河差旅第二版")])
            try:
                await asyncio.wait_for(started.wait(), 3)
                await asyncio.wait_for(self.sdk.withdraw(ADMIN, self.kb, "a", 3), 2)
                self.assertFalse((await self.search())["evidence"])
            finally:
                release.set()
            await self.done(task)
        self.assertFalse(
            await self.sdk.db.read(
                "SELECT id FROM er_edition WHERE version=2 AND (retired_at IS NULL OR published_at IS NOT NULL)"
            )
        )

    async def test_failed_delete_then_same_content_reupload(self):
        await self.push()
        await self.sdk.withdraw(ADMIN, self.kb, "a", 2)
        await self.sdk.update(ADMIN, self.kb, Patch(retention=Retention(original_days=0)))
        await self.sdk.db.read("UPDATE er_blob SET created_at=now()-interval '2 days' RETURNING key")

        async def offline(key):
            async with asyncio.timeout(2), self.sdk.db.write(self.kb):
                raise OSError("offline")

        with patch.object(self.sdk.blobs, "delete", offline):
            with self.assertRaisesRegex(Error, "storage_failure"):
                await self.sdk.collect(ADMIN, self.kb)
        old = (await self.sdk.db.get("SELECT key FROM er_discard"))["key"]
        await self.push(self.doc("a", 3))
        new = (await self.sdk.db.get("SELECT key FROM er_blob"))["key"]
        self.assertNotEqual(old, new)
        await self.sdk.collect(ADMIN, self.kb)
        self.assertTrue(await self.sdk.blobs.get(new))
        self.assertFalse(await self.sdk.db.read("SELECT key FROM er_discard"))

    async def test_sync_retries_isolated_file_only_on_explicit_request(self):
        feed = Feed()
        self.sdk.syncer.connectors["f"] = feed
        source = await self.sdk.save_source(ADMIN, self.kb, Source(name="f", connector="f"))

        async def run(status="succeeded", full=False):
            task = await self.sdk.sync(ADMIN, self.kb, source, Sync(full=full))
            await self.done(task, status)
            return await self.sdk.source(ADMIN, self.kb, source)

        await run()
        feed.items = {"a": 2, "bad": 1}
        feed.rev = 2
        reader = feed.read

        async def broken(spec, change):
            return b"  " if change.external_id == "bad" else await reader(spec, change)

        feed.read = broken
        state = await run("partial", True)
        self.assertEqual((state["cursor_value"], state["last_error"]), ("2", "empty_document"))
        self.assertEqual([x["external_id"] for x in (await self.search())["evidence"]], ["a"])
        feed.read = reader
        feed.items = {}
        feed.authority = False
        feed.rev = 3
        state = await run()
        self.assertEqual(state["cursor_value"], "3")
        self.assertEqual(state["quarantined_docs"], 1)
        self.assertIsNotNone(state["last_sync_at"])
        await self.done(await self.sdk.sync(ADMIN, self.kb, source, Sync(retry_isolated=True)))
        self.assertFalse(
            await self.sdk.db.read("SELECT id FROM er_doc WHERE failed_change IS NOT NULL")
        )
        self.assertEqual(len((await self.search())["evidence"]), 2)

    async def test_changed_scope_never_restores_a_quarantined_old_copy(self):
        feed = Feed()
        self.sdk.syncer.connectors["f"] = feed
        spec = Source(name="f", connector="f")
        source = await self.sdk.save_source(ADMIN, self.kb, spec)
        await self.done(await self.sdk.sync(ADMIN, self.kb, source))
        self.assertEqual(len((await self.search())["evidence"]), 2)
        spec.scope = "other"
        await self.sdk.save_source(ADMIN, self.kb, spec, source)
        feed.items = {"a": 2, "b": 2}
        reader = feed.read

        async def broken(spec, change):
            return b"  " if change.external_id == "b" else await reader(spec, change)

        with patch.object(feed, "read", broken):
            await self.done(await self.sdk.sync(ADMIN, self.kb, source), "partial")
        self.assertEqual([r["external_id"] for r in (await self.search())["evidence"]], ["a"])
        feed.items = {"b": 2}
        await self.done(await self.sdk.sync(ADMIN, self.kb, source, Sync(external_id="b")))
        self.assertEqual([r["version"] for r in (await self.search())["evidence"]], [2, 2])

    async def test_queue_capacity_is_per_tenant(self):
        await self.sdk.jobs.stop()
        self.sdk.options.queue_size = 1
        other = (await self.sdk.create(OTHER, Knowledge(name="x")))["id"]
        await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
        await self.sdk.import_texts(OTHER, other, [self.doc()])
        with self.assertRaisesRegex(Error, "queue_full"):
            await self.sdk.import_texts(ADMIN, self.kb, [self.doc("b")])

    async def test_probes_have_capacity_while_business_gate_full(self):
        self.sdk.options.http_concurrency = 1
        app = create_app(self.sdk, identities={"key": ADMIN})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer key"},
        ) as client:
            started, release = asyncio.Event(), asyncio.Event()

            async def wait(*args, **kwargs):
                started.set()
                await release.wait()
                return []

            with patch.object(self.sdk, "list_kbs", wait):
                job = asyncio.create_task(client.get("/kbs"))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    self.assertEqual((await client.get("/kbs")).status_code, 429)
                    self.assertEqual((await client.get("/live")).status_code, 200)
                    self.assertEqual((await client.get("/health")).status_code, 200)
                finally:
                    release.set()
                    await job

    async def test_code_inside_question_does_not_block_dense(self):
        await self.push(self.doc(text="导入只接受 UTF8 格式"))
        for question in ["UTF-8", "UTF-8 如何导入", "如何与 GPT-4 对比"]:
            self.assertTrue((await self.search(question, mode="hybrid"))["evidence"])
        self.assertFalse(
            (await self.search("如何与 GPT-4 对比", mode="hybrid", strict_codes=True))["evidence"]
        )

    async def test_default_bge_cutoff_respects_query_and_saved_library_settings(self):
        from urag.types import BGE, Retrieval

        await self.push()
        self.fake.reranker = BGE
        with patch.object(self.fake, "rerank", return_value=[0.2]):
            self.assertTrue((await self.search())["evidence"])
            self.assertEqual((await self.search(min_evidence=0.4))["status"], "no_evidence")
            self.assertFalse((await self.search(min_score=0.35))["evidence"])
            await self.sdk.update(ADMIN, self.kb, Patch(retrieval=Retrieval(min_score=0.35)))
            self.assertFalse((await self.search())["evidence"])
            self.assertTrue((await self.search(min_score=0.1))["evidence"])

    async def test_opt_in_hnsw_and_rebuild_counter(self):
        query = "SELECT 1 FROM pg_indexes WHERE schemaname=current_schema() AND indexname='er_dense'"
        self.assertFalse(await self.sdk.db.read(query))
        await self.instance(exact_max_chunks=1000, workers=0)
        self.assertFalse(await self.sdk.db.read(query))
        await self.push(self.doc(text="星河差旅" * 220))
        await self.done(
            await self.sdk.rebuild(
                ADMIN, self.kb, Rebuild(split=Split(parent=120, child=60, overlap=10))
            )
        )
        total = await self.sdk.db.get(
            "SELECT count(*) AS n FROM er_chunk x JOIN er_doc d ON x.edition=d.active"
        )
        self.assertGreater(total["n"], 10)
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["active_chunks"], total["n"])

    async def test_neighbors_cross_rows_but_not_tables(self):
        from urag.types import Retrieval

        await self.sdk.update(ADMIN, self.kb, Patch(retrieval=Retrieval(neighbors=2)))
        await self.push(
            self.doc(
                text="|区|价|\n|---|---|\n|南京|30|\n|合肥|40|\n\n|区|价|\n|---|---|\n|沈阳|50|",
                format="md",
            )
        )
        hit = (await self.search("南京"))["evidence"][0]
        self.assertIn("合肥", hit["text"])
        self.assertNotIn("沈阳", hit["text"])
        self.assertEqual(hit["text"].count("|区|价|"), 1)


class Structure(unittest.IsolatedAsyncioTestCase):
    async def test_fences_and_unicode(self):
        parts = await parse("# 正文\n~~~py\n# 注释\n~~~\n文末".encode(), "md", Options())
        self.assertEqual(parts[0].heading, ["正文"])
        self.assertIn("文末", parts[0].text)
        self.assertEqual(tokens("ＡＢＣ café α"), ["abc", "café", "α"])
        self.assertTrue(tokens("𠀀词"))

    async def test_numbered_scan(self):
        from reportlab.pdfgen.canvas import Canvas

        target = io.BytesIO()
        c = Canvas(target)
        c.drawString(10, 20, "1")
        c.save()
        with self.assertRaisesRegex(Error, "ocr_required"):
            await parse(target.getvalue(), "pdf", Options())


class InferenceIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_microbatch_preserves_pairs_and_order(self):
        from urag_models.local import Local

        calls = []

        class Engine:
            device = "cpu"

            def infer(self, texts, queries):
                calls.append((texts, queries))
                return list(zip(queries, texts, strict=True))

        with (
            patch("urag_models.local.Engine", return_value=Engine()),
            patch.dict("os.environ", {"MODEL_RERANKER": "", "MODEL_BATCH_WAIT_MS": "5"}),
        ):
            async with Local() as model:
                a, b = await asyncio.gather(
                    model.rerank("甲", ["长文本", "短"]), model.rerank("乙", ["另一条"])
                )
                self.assertEqual(a, [("甲", "长文本"), ("甲", "短")])
                self.assertEqual(b, [("乙", "另一条")])
                self.assertEqual(len(calls), 1)

    async def test_busy_does_not_trip_and_only_one_probe_after_outage(self):
        from urag.inference import Inference
        from urag.runtime import Stats

        from .support import Fake

        model = Fake()
        inference = Inference([model], Options(), Stats())

        async def busy(*args, **kwargs):
            httpx.Response(429, request=httpx.Request("POST", "http://local/embed")).raise_for_status()

        with patch.object(model, "embed", busy):
            for _ in range(6):
                with self.assertRaisesRegex(Error, "query_embed_busy"):
                    await inference.call(model, ["x"])
        self.assertFalse(inference.open_until)
        model.fail.add("query")
        for _ in range(4):
            with self.assertRaisesRegex(Error, "query_embed_timeout"):
                await inference.call(model, ["x"])
        model.fail.clear()
        inference.open_until[(model.embedding, "query_embed")] = 0
        probe = asyncio.create_task(inference.call(model, ["x"]))
        await asyncio.sleep(0)
        with self.assertRaisesRegex(Error, "query_embed_circuit_open"):
            await inference.call(model, ["x"])
        await probe
        await inference.call(model, ["x"])
        self.assertFalse(inference.open_until)
