import hashlib
import os
import secrets
import tempfile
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
