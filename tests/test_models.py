import asyncio
import hashlib
import os
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from urag.inference import Inference, Remote
from urag.runtime import Stats
from urag.types import BGE, BGE_INT8, Error, Options
from urag_models import weights
from urag_models.local import Engine
from urag_models.sidecar import app


class StubEngine:
    device = "cpu"

    def __init__(self, reranker):
        self.reranker = reranker

    def infer(self, texts, query=None):
        if "error" in texts:
            raise RuntimeError("private diagnostic")
        if query:
            return [min(1, len(t) / 1000) for t in texts]
        return [[len(t)] + [0] * 767 for t in texts]


class ModelInterfaces(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_cancels_inference_before_response(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        class Blocked:
            reranker = BGE

            async def rerank(self, query, texts):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

        body = b'{"query":"q","texts":["x"]}'
        scope = dict(
            type="http",
            method="POST",
            path="/rerank",
            query_string=b"",
            headers=[
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        )
        events = asyncio.Queue()
        events.put_nowait(dict(type="http.request", body=body))
        with (
            patch.dict(os.environ, {"MODEL_TOKEN": ""}),
            patch.object(app.state, "model", Blocked(), create=True),
        ):
            request = asyncio.create_task(app(scope, events.get, asyncio.Queue().put))
            try:
                await asyncio.wait_for(started.wait(), 1)
                events.put_nowait(dict(type="http.disconnect"))
                await asyncio.wait_for(cancelled.wait(), 1)
                await asyncio.wait_for(request, 1)
            finally:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)

    async def test_deadlines_bound_remote_calls_without_leaking_into_later_requests(self):
        remote = Remote()
        await remote.close()
        seen = []

        def respond(request):
            seen.append((request.url.path, request.headers.get("X-URAG-Timeout-Ms")))
            return httpx.Response(504)

        async with httpx.AsyncClient(
            base_url="http://models", transport=httpx.MockTransport(respond)
        ) as client:
            remote.client = client
            inference = Inference([remote], Options(model_seconds=2), Stats())
            for q in [None, "q"]:
                with self.assertRaisesRegex(Error, "_timeout"):
                    await inference.call(remote, ["text"], query=q)
            with self.assertRaises(TimeoutError):
                await remote.rerank("direct", ["text"])
            self.assertEqual([p for p, _ in seen], ["/embed", "/rerank", "/rerank"])
            for _, deadline in seen[:2]:
                self.assertTrue(0 < int(deadline) <= 2000)
            self.assertIsNone(seen[-1][1])

    async def test_relative_budget_survives_model_host_clock_skew(self):
        skew = 0

        async def skewed(scope, receive, send):
            with patch("time.time", return_value=time.time() + skew):
                await app(scope, receive, send)

        with patch("urag_models.local.Engine", StubEngine), patch.dict(os.environ, {"MODEL_TOKEN": ""}):
            remote = Remote()
            await remote.close()
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=skewed), base_url="http://models"
                ) as client,
            ):
                remote.client = client
                inf = Inference([remote], Options(model_seconds=1), Stats())
                for skew in (60, 60, 60, 60, -60):
                    with self.subTest(seconds=skew):
                        self.assertEqual(await inf.call(remote, ["x"], query="q"), [0.001])
                self.assertFalse(inf.open_until)

    async def test_exhausted_caller_budgets_do_not_open_model_circuit(self):
        from urag.runtime import RequestExpired, time_budget

        remote = Remote()
        await remote.close()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(504)), base_url="http://models"
        ) as client:
            remote.client = client
            inf = Inference([remote], Options(model_seconds=10), Stats())
            for _ in range(5):
                async with time_budget(1):
                    with self.assertRaises(RequestExpired):
                        await inf.call(remote, ["x"])
            self.assertFalse(inf.open_until)
            self.assertEqual(inf.stats.counts["query_embed_request_timeout"], 5)

    async def test_expired_and_abandoned_microbatches_never_reach_engine(self):
        started, release = threading.Event(), threading.Event()
        calls = []

        class Slow(StubEngine):
            def infer(self, texts, query=None):
                calls.extend(texts)
                started.set()
                release.wait(3)
                return super().infer(texts, query)

        with (
            patch("urag_models.local.Engine", Slow),
            patch.dict(os.environ, {"MODEL_TOKEN": "", "RERANK_BATCH": "1"}),
        ):
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://models"
                ) as client,
            ):

                async def encode(deadline):
                    return await client.post(
                        "/embed",
                        json={"texts": ["stale"]},
                        headers={"X-URAG-Timeout-Ms": str(deadline)},
                    )

                self.assertEqual((await encode("invalid")).status_code, 400)
                self.assertEqual((await encode(0)).status_code, 504)
                try:
                    request = asyncio.create_task(
                        client.post(
                            "/rerank",
                            json={"query": "q", "texts": ["first", "second", "third"]},
                            headers={"X-URAG-Timeout-Ms": "250"},
                        )
                    )
                    self.assertTrue(await asyncio.to_thread(started.wait, 1))
                    # The embed worker can submit work behind the active CPU batch.
                    self.assertEqual((await encode(50)).status_code, 504)
                    self.assertEqual((await request).status_code, 504)
                finally:
                    release.set()
                await asyncio.wait_for(
                    asyncio.gather(*(q.join() for q in app.state.model.queues.values())), 1
                )
                self.assertEqual(calls, ["first"])
                self.assertEqual(
                    (await client.post("/embed", json={"texts": ["live"]})).status_code, 200
                )
                self.assertEqual(calls, ["first", "live"])

    async def test_model_budget_counts_body_read_time(self):
        async def slow_body():
            await asyncio.sleep(0.05)
            yield b'{"texts":["text"]}'

        with (
            patch("urag_models.local.Engine", StubEngine),
            patch.dict(os.environ, {"MODEL_TOKEN": ""}),
            patch.object(StubEngine, "infer") as infer,
        ):
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://models"
                ) as client,
            ):
                reply = await client.post(
                    "/embed",
                    content=slow_body(),
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": "18",
                        "X-URAG-Timeout-Ms": "10",
                    },
                )
                self.assertEqual(reply.status_code, 504)
                infer.assert_not_called()

    async def test_malformed_microbatch_does_not_deliver_partial_results(self):
        with (
            patch("urag_models.local.Engine", StubEngine),
            patch.object(StubEngine, "infer", return_value=[0.1]),
            patch.dict(os.environ, {"RERANK_BATCH": "4"}),
        ):
            async with app.router.lifespan_context(app):
                with self.assertRaisesRegex(RuntimeError, "inference_failed"):
                    await app.state.model.rerank("q", ["first", "second"])

    async def test_quantized_service_has_a_separate_wire_identity(self):
        self.assertEqual(BGE_INT8, weights.BGE_INT8)
        with (
            patch("urag_models.local.Engine", StubEngine),
            patch.dict(os.environ, {"MODEL_RERANKER": BGE_INT8, "MODEL_TOKEN": ""}),
        ):
            async with app.router.lifespan_context(app):
                remote = Remote()
                await remote.close()
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://models"
                ) as client:
                    remote.client = client
                    self.assertEqual((await remote.health())["reranker"], BGE_INT8)
                    self.assertEqual(await remote.rerank("问题", ["甲"]), [0.001])
                    remote.reranker = BGE
                    with self.assertRaisesRegex(Error, "model_mismatch"):
                        await remote.health()
                    with self.assertRaisesRegex(Error, "model_mismatch"):
                        await remote.rerank("问题", ["甲"])

    def test_reject_invalid_backend_before_loading_weights(self):
        with self.assertRaisesRegex(ValueError, "MODEL_RERANKER"):
            Engine("unknown")
        with patch.dict(os.environ, {"DEVICE": "cuda"}), self.assertRaisesRegex(ValueError, "cpu"):
            Engine(BGE_INT8)

    async def test_http_identity_order_health_and_failure(self):
        token = secrets.token_hex(16)
        with (
            patch("urag_models.local.Engine", StubEngine),
            patch.dict(os.environ, {"MODEL_TOKEN": token, "EMBED_BATCH": "2"}),
        ):
            async with app.router.lifespan_context(app):
                remote = Remote(token=token)
                await remote.close()
                remote.client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://models",
                    headers={"Authorization": "Bearer " + token},
                )
                try:
                    health = await remote.health()
                    self.assertEqual(health["dimension"], 768)
                    texts = ["长" * 300, "一", "短句", "段落" * 70]
                    vectors = await remote.embed(texts, background=True)
                    self.assertEqual([v[0] for v in vectors], [300, 1, 2, 140])
                    self.assertEqual(await remote.rerank("短", texts), [0.3, 0.001, 0.002, 0.14])
                    response = await remote.client.get(
                        "/health", headers={"Authorization": "Bearer wrong"}
                    )
                    self.assertEqual(response.status_code, 401)
                    response = await remote.client.post("/embed", json={"texts": ["error"]})
                    self.assertEqual(response.status_code, 503)
                    self.assertNotIn("private", response.text)
                    self.assertEqual(
                        (await remote.client.post("/embed", json={"texts": []})).status_code, 422
                    )
                    remote.embedding = "other"
                    with self.assertRaisesRegex(Error, "model_mismatch"):
                        await remote.embed(["x"], background=False)
                    with self.assertRaisesRegex(Error, "model_mismatch"):
                        await remote.health()
                    remote.reranker = "other"
                    with self.assertRaisesRegex(Error, "model_mismatch"):
                        await remote.rerank("q", ["x"])
                finally:
                    await remote.close()

    async def test_invalid_vectors_and_scores(self):
        from .support import Fake

        f = Fake()
        inf = Inference([f], Options(), Stats())
        with self.assertRaisesRegex(Error, "model_mismatch"):
            inf.resolve(f.embedding, 16)
        for bad in ([[]], [[0] * 8], [[float("nan")] * 8]):

            async def embed(texts, background, result=bad):
                return result

            f.embed = embed
            with self.assertRaisesRegex(Error, "invalid_model_output"):
                await inf.call(f, ["test"])

        async def bad_rank(query, texts):
            return [float("inf")]

        f.rerank = bad_rank
        with self.assertRaisesRegex(Error, "invalid_model_output"):
            await inf.call(f, ["test"], "q")


class Downloads(unittest.TestCase):
    def test_resume_only_verified_prefix_published(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "model.safetensors"
            tmp = path.with_suffix(".part")
            data = b"abcdefghijk"
            sha = hashlib.sha256(data).hexdigest()
            tmp.write_bytes(data[:2])

            def fetch(urls, span):
                start, end, total = span
                self.assertGreaterEqual(start, 2)
                return data[start : end + 1]

            with (
                patch.object(weights, "fetch", fetch),
                patch.object(weights, "STEP", 2),
                patch.dict(weights.WEIGHTS, {path.name: len(data)}),
            ):
                weights.download_file(path, ["mock"], sha)
                self.assertEqual(path.read_bytes(), data)
                self.assertFalse(tmp.exists())
                tmp.write_bytes(b"XX")
                with self.assertRaisesRegex(RuntimeError, "checksum_mismatch"):
                    weights.download_file(path, ["mock"], sha)
                self.assertTrue(weights.valid(path, sha))

    def test_missing_artifact_fails_closed(self):
        with tempfile.TemporaryDirectory() as root, patch.object(weights, "HOME", Path(root)):
            with self.assertRaisesRegex(RuntimeError, "model_missing_or_invalid"):
                weights.prepare()
