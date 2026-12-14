"""Measure the full polling delay against a commit-ordered PostgreSQL feed."""

import argparse
import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from evidentrag.runtime import uid
from evidentrag.sdk import RAG
from evidentrag.types import Identity, Knowledge, Options, Query, Schedule, Source
from examples.pg_feed import PostgresFeed

from .corpus import CASES, corpus
from .performance import percentiles


async def measure(args, db, feed):
    actor = Identity(tenant=uid(), user="tester", admin=True)
    out = {"args": vars(args), "updates": []}
    opts = Options(tick=0.1, model_seconds=60, request_seconds=90)
    async with RAG(options=opts, connectors={(actor.tenant, "database"): feed}) as sdk:
        health = await sdk.health()
        assert health["ready"], health
        out["models"] = next(iter(health["models"].values()))
        kb = (await sdk.create(actor, Knowledge(name="poll", acl=["*"])))["id"]
        try:
            docs = corpus(116)
            initial = await sdk.import_texts(actor, kb, docs[:16])
            assert (await sdk.wait(actor, initial, 600))["status"] == "succeeded"
            source = await sdk.save_source(
                actor,
                kb,
                Source(
                    name="database",
                    connector="database",
                    scope="live-",
                    schedule=Schedule(mode="interval", seconds=args.interval),
                ),
            )
            task = await sdk.sync(actor, kb, source)
            assert (await sdk.wait(actor, task))["status"] == "succeeded"
            query = Query(kbs=[kb], query="星港班车 BB-801 从哪里出发？")
            assert (await sdk.search(actor, query))["status"] == "no_evidence"

            async def concurrent_reads():
                start = time.perf_counter()
                bulk = await sdk.import_texts(actor, kb, docs[16:])
                latencies = []
                i = 0
                while True:
                    state = await sdk.task(actor, bulk)
                    if state["status"] not in ("pending", "running"):
                        break
                    if state["status"] == "pending":
                        await asyncio.sleep(0.01)
                        continue
                    _, q, gold = CASES[i % 5]
                    t = time.perf_counter()
                    found = await sdk.search(actor, Query(kbs=[kb], query=q))
                    latencies.append((time.perf_counter() - t) * 1000)
                    assert found["status"] == "hit" and found["evidence"][0]["external_id"] in gold
                    i += 1
                assert state["status"] == "succeeded" and latencies, state
                out["bulk"] = {
                    "documents": 100,
                    "observed_elapsed_s": round(time.perf_counter() - start, 3),
                    "ingest_seconds": round(
                        (state["finished_at"] - state["created_at"]).total_seconds(), 3
                    ),
                    "overlapping_requests": len(latencies),
                    "search_ms": percentiles(latencies),
                }

            async def changes():
                for number in range(args.updates):
                    text = f"星港班车 BB-801 每周三从东门出发，公告批次为第{number + 1}次。"
                    async with db.transaction():
                        await db.execute("LOCK TABLE kb_feed IN SHARE ROW EXCLUSIVE MODE")
                        version, changed = await (
                            await db.execute(
                                """INSERT INTO kb_feed
                            (external_id,title,body,grants) VALUES('live-1','交通公告',%s,'{*}')
                            RETURNING revision,changed_at""",
                                (text,),
                            )
                        ).fetchone()
                    async with asyncio.timeout(120 + args.interval):
                        while True:
                            rows = await sdk.documents(actor, kb, external_id="live-1")
                            if rows and rows[0]["searchable_version"] == version:
                                break
                            await asyncio.sleep(0.05)
                    doc = rows[0]
                    found = await sdk.search(actor, query)
                    returned = datetime.now(UTC)
                    assert found["status"] == "hit" and found["evidence"][0]["version"] == version
                    assert found["evidence"][0]["text"] == text
                    out["updates"].append(
                        {
                            "version": version,
                            "discovery_ms": round(
                                (doc["discovered_at"] - changed).total_seconds() * 1000, 2
                            ),
                            "index_ms": round(
                                (doc["published_at"] - doc["discovered_at"]).total_seconds() * 1000, 2
                            ),
                            "visibility_ms": round(
                                (doc["published_at"] - changed).total_seconds() * 1000, 2
                            ),
                            "observed_ms": round((returned - changed).total_seconds() * 1000, 2),
                        }
                    )

            async with asyncio.TaskGroup() as group:
                group.create_task(concurrent_reads())
                group.create_task(changes())
            for metric in ("discovery_ms", "index_ms", "visibility_ms", "observed_ms"):
                out[metric] = percentiles([r[metric] for r in out["updates"]])
            out["runtime"] = sdk.stats.snapshot()
        finally:
            await sdk.delete_kb(actor, kb)
    print(json.dumps(out))


async def main(args):
    dsn = os.environ["DATABASE_URL"]
    schema = "feed_" + uid()
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as db:
        await db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            await db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            await db.execute((Path(__file__).resolve().parents[1] / "examples/feed.sql").read_text())
            feed = PostgresFeed(make_conninfo(dsn, options="-c search_path=" + schema))
            await measure(args, db, feed)
        finally:
            await db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--interval", type=int, default=2)
    parser.add_argument("--updates", type=int, default=12)
    asyncio.run(main(parser.parse_args()))
