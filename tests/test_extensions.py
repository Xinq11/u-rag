import asyncio
import os
import unittest
from importlib.util import find_spec
from unittest.mock import AsyncMock, patch

from urag import RAG
from urag.cache import Cache
from urag.parser import tokens
from urag.runtime import Stats, uid
from urag.types import BGE_INT8, Options, Query
from urag_models.local import serve

from .support import ADMIN, Case
from .test_models import StubEngine


class Extras(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_respects_ownership_and_aliases(self):
        adapter = AsyncMock()
        for owned in (False, True):
            sdk = RAG("dbname=test", connectors={"a": adapter, "b": adapter}, close_connectors=owned)
            await sdk.__aexit__(None, None, None)
            self.assertEqual(adapter.aclose.await_count, int(owned))

    async def test_cpu_embedding_runs_between_rerank_microbatches(self):
        import threading

        from urag_models.local import Local

        entered = threading.Event()
        release = threading.Event()

        calls = []

        class Blocked(StubEngine):
            def infer(self, texts, query=None):
                calls.append("rank" if query else "embed")
                if query:
                    entered.set()
                    release.wait(5)
                return super().infer(texts, query)

        with patch("urag_models.local.Engine", Blocked), patch.dict(os.environ, RERANK_BATCH="2"):
            async with Local() as local:
                pending = asyncio.create_task(local.rerank("q", ["abc"] * 6))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    query = asyncio.create_task(local.embed(["xyz"], background=False))
                    await asyncio.sleep(0.02)
                    self.assertEqual(calls, ["rank"])
                finally:
                    release.set()
                self.assertEqual((await query)[0][0], 3)
                self.assertEqual(len(await pending), 6)
                self.assertEqual(calls, ["rank", "embed", "rank", "rank"])

    async def test_zero_wait_combines_compatible_backlog(self):
        queue = asyncio.PriorityQueue()
        calls = []
        engine = StubEngine(BGE_INT8)

        def infer(texts, queries):
            calls.append((texts, queries))
            return StubEngine.infer(engine, texts, queries)

        pending = []
        for i, query in enumerate(["first", None, "second"]):
            result = asyncio.get_running_loop().create_future()
            pending.append(result)
            queue.put_nowait((i, i, result, ([str(i)], query)))
        with (
            patch.object(engine, "infer", infer),
            patch.dict(os.environ, MODEL_BATCH_WAIT_MS="0", RERANK_BATCH="8"),
        ):
            worker = asyncio.create_task(serve(engine, queue, BGE_INT8))
            try:
                await asyncio.wait_for(queue.join(), 2)
                self.assertEqual(calls, [(["0", "2"], ["first", "second"]), (["1"], None)])
                self.assertEqual(pending[2].result(), [0.001])
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    @unittest.skipUnless(find_spec("jieba"), "requires chinese extra")
    async def test_segmenter(self):
        words = await asyncio.to_thread(tokens, "中华人民共和国 ＸＸ９２", "jieba")
        self.assertIn("中华人民共和国", words)
        self.assertIn("idxx92", words)

    @unittest.skipUnless(os.getenv("TEST_REDIS"), "requires test Redis")
    async def test_pair_sharing_only_with_correct_identity(self):
        from redis.asyncio import Redis

        async with Redis.from_url(os.environ["TEST_REDIS"]) as shared:
            await shared.ping()
            key = uid()
            seen = []

            async def score(texts):
                seen.append(texts)
                return [0.5 if t == "a" else 0 for t in texts]

            for identity, texts, expected in [
                (key, ["a", "b"], [0.5, 0]),
                (key, ["b", "a", "c"], [0, 0.5, 0]),
                (uid(), ["a"], [0.5]),
            ]:
                cache = Cache(Options(cache_ttl=60), Stats(), shared)
                self.assertEqual(await cache.score_pairs(identity, texts, score), expected)
                await cache.close()
            self.assertEqual(seen, [["a", "b"], ["c"], ["a"]])


@unittest.skipUnless(find_spec("opentelemetry"), "requires otel extra")
class Tracing(Case):
    async def test_instrument_one_instance(self):
        from urag.otel import InstrumentedRAG

        await self.push()
        async with InstrumentedRAG(
            self.dsn, models=[self.fake], root=self.tmp.name, options=Options(scheduler=False)
        ) as sdk:
            result = await sdk.search(ADMIN, Query(kbs=[self.kb], query="星河差旅"))
            self.assertTrue(result["evidence"])
            self.assertEqual(self.fake.calls["rerank"], 1)
