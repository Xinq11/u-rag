import asyncio
import os
import tempfile
import unittest
from collections import Counter

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from evidentrag.runtime import uid
from evidentrag.sdk import RAG
from evidentrag.types import Identity, Knowledge, Options, Query, Text
from evidentrag.weights import GTE

ADMIN = Identity(tenant="test", user="mgr", admin=True, departments=["ops"])
READER = Identity(tenant="test", user="alice", departments=["ops"])
OTHER = Identity(tenant="other", user="alice", admin=True, departments=["ops"])


class Fake:
    def __init__(self, name=GTE, dims=8):
        self.embedding = name
        self.dimension = dims
        self.reranker = "rank-v1"
        self.fail = set()
        self.calls = Counter()
        self.seen = []
        self.delay = 0
        self.block = None
        self.entered = asyncio.Event()

    async def health(self):
        return {"ready": True, "embedding": self.embedding}

    async def embed(self, texts, *, background):
        stage = "ingest" if background else "query"
        self.calls[stage] += 1
        if background:
            self.entered.set()
            if self.block:
                await self.block.wait()
        await asyncio.sleep(self.delay)
        if stage in self.fail:
            raise TimeoutError
        return [[1.0] + [0.01 * (len(t) % 5)] * (self.dimension - 1) for t in texts]

    async def rerank(self, query, texts):
        self.calls["rerank"] += 1
        self.seen.extend(texts)
        await asyncio.sleep(self.delay)
        if "rerank" in self.fail:
            raise TimeoutError
        return [0.95 if query in x else 0.01 for x in texts]


@unittest.skipUnless(os.getenv("DATABASE_URL"), "requires a test PostgreSQL database")
class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.schema = "test_" + uid()
        self.conn = await psycopg.AsyncConnection.connect(os.environ["DATABASE_URL"], autocommit=True)
        self.addAsyncCleanup(self.conn.close)
        await self.conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        await self.conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addAsyncCleanup(
            self.conn.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema))
        )
        self.dsn = make_conninfo(
            os.environ["DATABASE_URL"], options="-c search_path=" + self.schema + ",public"
        )
        self.fake = Fake()
        self.second = Fake("next", 12)
        self.sdk = await self.instance()
        self.kb = (await self.sdk.create(ADMIN, Knowledge(name="test", acl=["d:ops"])))["id"]

    async def instance(self, shared=None, **kwargs):
        options = Options(
            **dict(
                dict(tick=0.05, retries=0, result_cache=True, scheduler=False, lease_seconds=3),
                **kwargs,
            )
        )
        sdk = RAG(
            self.dsn,
            models=[self.fake, self.second],
            options=options,
            root=self.tmp.name,
            shared=shared,
        )
        await sdk.__aenter__()
        self.addAsyncCleanup(sdk.__aexit__, None, None, None)
        return sdk

    async def done(self, task, status="succeeded"):
        result = await self.sdk.wait(ADMIN, task, timeout=15)
        self.assertEqual(result["status"], status, result)
        return result

    def doc(self, key="a", version=1, text="星河差旅标准为八百元。", **kwargs):
        return Text(external_id=key, version=version, title="规则", text=text, **kwargs)

    async def push(self, *documents, status="succeeded", key=None):
        task = await self.sdk.import_texts(ADMIN, self.kb, list(documents or [self.doc()]), key)
        return await self.done(task, status)

    async def search(self, q="星河差旅", actor=READER, **kwargs):
        return await self.sdk.search(actor, Query(kbs=[self.kb], query=q, **kwargs))
