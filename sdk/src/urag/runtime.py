import hashlib
import json
import logging
import time
import uuid
from collections import Counter, defaultdict
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .types import Error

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
        logging.getLogger("urag").info(dump(record))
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
