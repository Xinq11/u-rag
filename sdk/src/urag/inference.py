"""Client-side model protocol, HTTP transport and inference safeguards."""

import asyncio
import math
import os
import time
from collections import Counter
from typing import Protocol

import httpx

from .runtime import RequestExpired, deadline, time_budget
from .types import BGE, GTE, Error


class Model(Protocol):
    embedding: str
    reranker: str
    dimension: int

    async def embed(self, texts: list[str], *, background: bool) -> list[list[float]]: ...
    async def rerank(self, query: str, texts: list[str]) -> list[float]: ...
    async def health(self) -> dict: ...


class Remote:
    def __init__(self, url=None, token=None, embedding=GTE, reranker=None, dimension=768):
        self.embedding, self.dimension = embedding, dimension
        self.reranker = reranker or os.getenv("MODEL_RERANKER") or BGE
        token = token or os.getenv("MODEL_TOKEN")
        self.client = httpx.AsyncClient(
            base_url=url or os.getenv("MODEL_URL", "http://localhost:8001"),
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=None,
            trust_env=False,
        )

    async def health(self):
        result = (await self.client.get("/health")).raise_for_status().json()
        if not result["ready"] or any(
            result[k] != getattr(self, k) for k in ("embedding", "reranker", "dimension")
        ):
            raise Error("model_mismatch", 503)
        return {
            k: result[k]
            for k in ("embedding", "reranker", "dimension", "ready", "queued", "device")
            if k in result
        }

    async def _post(self, path, payload):
        request = self.client.build_request("POST", path, json=payload)
        end = deadline.get()
        if end is not None:
            remaining = int((end - asyncio.get_running_loop().time()) * 1000)
            if remaining <= 0:
                raise TimeoutError
            request.headers["X-URAG-Timeout-Ms"] = str(remaining)
        response = await self.client.send(request)
        if response.status_code == 504:
            raise TimeoutError
        return response.raise_for_status().json()

    async def embed(self, texts, *, background):
        data = await self._post("/embed", {"texts": texts, "background": background})
        if data["model"] != self.embedding:
            raise Error("model_mismatch", 503)
        return data["vectors"]

    async def rerank(self, query, texts):
        data = await self._post("/rerank", {"query": query, "texts": texts})
        if data["model"] != self.reranker:
            raise Error("model_mismatch", 503)
        return data["scores"]

    async def close(self):
        await self.client.aclose()


class Inference:
    def __init__(self, models, options, stats):
        self.models = {m.embedding: m for m in models}
        self.options, self.stats = options, stats
        self.errors: Counter[tuple[str, str]] = Counter()
        self.open_until = {}
        self.probing = set()

    def resolve(self, name, dims=None):
        m = self.models.get(name)
        if m is None or (dims and dims != m.dimension):
            raise Error("model_mismatch", 503)
        return m

    async def call(self, m, texts, query=None, background=False):
        name = "rerank" if query else ("ingest_embed" if background else "query_embed")
        key = (m.embedding, name)
        if key in self.probing or time.monotonic() < self.open_until.get(key, 0):
            raise Error(name + "_circuit_open", 503)
        probe = key in self.open_until
        if probe:
            self.probing.add(key)
        caller_limited = False
        try:
            with self.stats.stage(name), self.stats.stage("model_calls"):
                async with time_budget(self.options.model_seconds) as caller_limited:
                    if query:
                        output = await m.rerank(query, texts)
                        valid = all(0 <= v <= 1 and math.isfinite(v) for v in output)
                    else:
                        output = await m.embed(texts, background=background)
                        valid = all(len(v) == m.dimension and 0 < math.hypot(*v) < 1e18 for v in output)
                    if not valid or len(output) != len(texts):
                        raise Error("invalid_model_output", 503)
            if probe or key not in self.open_until:
                self.errors[key] = 0
                self.open_until.pop(key, None)
            return output
        except Exception as exc:
            if isinstance(exc, RequestExpired) or (caller_limited and isinstance(exc, TimeoutError)):
                self.stats.counts[name + "_request_timeout"] += 1
                raise RequestExpired from None
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                self.stats.counts[name + "_busy"] += 1
                raise Error(name + "_busy", 429) from None
            self.errors[key] += 1
            self.stats.counts[name + "_errors"] += 1
            if self.errors[key] >= 4:
                self.open_until[key] = time.monotonic() + 10
            if isinstance(exc, Error):
                raise
            raise Error(
                name + ("_timeout" if isinstance(exc, TimeoutError) else "_failed"), 503
            ) from None
        finally:
            if probe:
                self.probing.discard(key)
