import asyncio
import hashlib
import json
import logging
import math
import os
import time
import uuid
from collections import Counter, defaultdict
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Protocol

import httpx
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .types import Error
from .weights import BGE, GTE

request_id = ContextVar("request_id", default=None)


def uid():
    return uuid.uuid4().hex


def dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else dump(value).encode()).hexdigest()


def code(exc):
    if isinstance(exc, Error):
        return exc.code
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "storage_failure"
    return "internal_error"


class Stats:
    def __init__(self, observer=None):
        self.counts: Counter[str] = Counter()
        self.ms: dict[str, float] = defaultdict(float)
        self.observer = observer

    def event(self, name, **values):
        record = {"event": name, **values}
        if request_id.get():
            record["request_id"] = request_id.get()
        logging.getLogger("evidentrag").info(dump(record))
        if self.observer:
            try:
                self.observer(record)
            except Exception:
                self.counts["observer_error"] += 1

    def timing(self, name, milliseconds):
        self.ms[name] += milliseconds
        self.counts[name] += 1

    @contextmanager
    def stage(self, name):
        start = time.perf_counter()
        try:
            yield
        finally:
            elapsed = (time.perf_counter() - start) * 1000
            self.timing(name, elapsed)
            if self.observer:
                self.event("stage", stage=name, ms=round(elapsed, 3))

    def snapshot(self):
        return {
            "counts": dict(self.counts),
            "mean_ms": {k: round(v / self.counts[k], 3) for k, v in self.ms.items()},
            "cache_hit_rate": {
                n: self.counts[n + "_hit"] / max(self.counts[n + "_lookup"], 1)
                for n in ("vector", "result", "score", "pair", "reuse")
            },
        }


async def one(conn, sql, params=(), *, required=False):
    row = await (await conn.execute(sql, params)).fetchone()
    if required and row is None:
        raise Error("not_found", 404)
    return row


async def rows(conn, sql, params=()):
    return await (await conn.execute(sql, params)).fetchall()


class Database:
    def __init__(self, dsn, options):
        async def configure(conn):
            await conn.execute(
                "SELECT set_config('statement_timeout',%s,false)",
                (str(max(1, int(options.request_seconds * 1000))),),
            )
            await conn.commit()

        self.pool = AsyncConnectionPool(
            dsn,
            open=False,
            min_size=1,
            max_size=options.pool_size,
            kwargs={"row_factory": dict_row},
            configure=configure,
            timeout=options.request_seconds,
        )

    async def start(self, initialize):
        await self.pool.open(wait=True)
        if initialize:
            async with self.write("schema") as c:
                await c.execute(Path(__file__).with_name("schema.sql").read_text())

    @asynccontextmanager
    async def write(self, key):
        # Serialize short mutations of a single knowledge base across processes.
        async with self.pool.connection() as c:
            await c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
            yield c

    async def read(self, sql, params=()):
        async with self.pool.connection() as c:
            return await rows(c, sql, params)

    async def get(self, sql, params=()):
        async with self.pool.connection() as c:
            return await one(c, sql, params, required=True)


class Model(Protocol):
    embedding: str
    reranker: str
    dimension: int

    async def embed(self, texts: list[str], *, background: bool) -> list[list[float]]: ...
    async def rerank(self, query: str, texts: list[str]) -> list[float]: ...
    async def health(self) -> dict: ...


class Remote:
    def __init__(self, url=None, token=None, embedding=GTE, reranker=BGE, dimension=768):
        self.embedding, self.reranker, self.dimension = embedding, reranker, dimension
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

    async def embed(self, texts, *, background):
        data = (
            (await self.client.post("/embed", json={"texts": texts, "background": background}))
            .raise_for_status()
            .json()
        )
        if data["model"] != self.embedding:
            raise Error("model_mismatch", 503)
        return data["vectors"]

    async def rerank(self, query, texts):
        data = (
            (await self.client.post("/rerank", json={"query": query, "texts": texts}))
            .raise_for_status()
            .json()
        )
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

    def resolve(self, name, dims=None):
        m = self.models.get(name)
        if m is None or (dims and dims != m.dimension):
            raise Error("model_mismatch", 503)
        return m

    async def call(self, m, texts, query=None, background=False):
        name = "rerank" if query else ("ingest_embed" if background else "query_embed")
        key = (m.embedding, name)
        if time.monotonic() < self.open_until.get(key, 0):
            raise Error(name + "_circuit_open", 503)
        try:
            with self.stats.stage(name), self.stats.stage("model_calls"):
                async with asyncio.timeout(self.options.model_seconds):
                    if query:
                        output = await m.rerank(query, texts)
                        valid = all(0 <= v <= 1 and math.isfinite(v) for v in output)
                    else:
                        output = await m.embed(texts, background=background)
                        valid = all(len(v) == m.dimension and 0 < math.hypot(*v) < 1e18 for v in output)
                    if not valid or len(output) != len(texts):
                        raise Error("invalid_model_output", 503)
            self.errors[key] = 0
            return output
        except Exception as exc:
            self.errors[key] += 1
            self.stats.counts[name + "_errors"] += 1
            if self.errors[key] >= 4:
                self.open_until[key] = time.monotonic() + 10
            if isinstance(exc, Error):
                raise
            raise Error(
                name + ("_timeout" if isinstance(exc, TimeoutError) else "_failed"), 503
            ) from None
