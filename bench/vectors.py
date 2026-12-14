"""Compare pgvector ANN and exact distances on the same GTE inputs and KB versions.

This measures agreement between vector index plans. It is separate from the
gold-evidence evaluation, which also checks the returned source text.
"""

import argparse
import asyncio
import json
import os
import statistics
import time
from collections import defaultdict

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from urag import RAG
from urag.runtime import uid
from urag.types import Identity, Knowledge, Options, Query, Text

from .corpus import CASES, corpus
from .performance import percentiles
from .quality import evaluate, summarize


async def evidence(sdk, actor, kb):
    """Check if fusion and reranking can recover from missing vector candidates."""
    stats: defaultdict[str, list[float]] = defaultdict(list)
    incomplete = []
    false_positives = []
    for i, (_, question, gold) in enumerate(CASES):
        result = await sdk.search(actor, Query(kbs=[kb], query=question, top_k=3))
        assert result["status"] != "degraded", result["reasons"]
        scores = evaluate(result["evidence"], gold, 3)
        for key, value in scores.items():
            stats[key].append(value)
        if gold and not scores["all_sources"]:
            incomplete.append(i)
        if not gold and scores["false_positive"]:
            false_positives.append(i)
    return dict(k=3, metrics=summarize(stats), incomplete=incomplete, false_positives=false_positives)


async def main(args):
    # Never change a customer's index or storage parameters.
    schema = "vector_probe_" + uid()
    dsn = os.environ["DATABASE_URL"]
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as db:
        await db.execute("CREATE EXTENSION IF NOT EXISTS vector")
        await db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            await measure(
                args, make_conninfo(dsn, options="-c search_path=" + schema + ",public"), schema
            )
        finally:
            await db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


async def measure(args, dsn, schema):
    actor = Identity(tenant="probe-" + uid(), user="tester", admin=True)
    opts = Options(
        partition_on_create=False,
        scheduler=False,
        tick=0.05,
        model_seconds=60,
        request_seconds=90,
        result_cache=False,
    )
    data = corpus(max(args.sizes))
    results = []
    async with RAG(dsn, options=opts) as sdk:
        async with sdk.db.pool.connection() as db:
            from pathlib import Path

            from urag import runtime

            await db.execute("CREATE TABLE er_chunk_shared PARTITION OF er_chunk DEFAULT")
            await db.execute(
                Path(runtime.__file__)
                .with_name("hnsw.sql")
                .read_text()
                .replace("ON er_chunk ", "ON er_chunk_shared ")
            )
            index = sql.Identifier(schema, "er_dense")
            table = sql.Identifier(schema, "er_chunk_shared")
            if args.expanded:
                await db.execute(sql.SQL("ALTER INDEX {} SET (m=32,ef_construction=160)").format(index))
            else:
                await db.execute(sql.SQL("ALTER INDEX {} SET (m=16,ef_construction=64)").format(index))
            if args.expanded or args.inline:
                await db.execute(
                    sql.SQL("ALTER TABLE {} ALTER COLUMN embedding SET STORAGE MAIN").format(table)
                )
            else:
                await db.execute(
                    sql.SQL("ALTER TABLE {} ALTER COLUMN embedding SET STORAGE EXTERNAL").format(table)
                )
            await db.execute(sql.SQL("REINDEX INDEX {}").format(index))
        kb = await sdk.create(actor, Knowledge(name="vectors", acl=["*"]))
        key = kb["id"]
        model = sdk.inference.resolve(kb["model"])
        params = dict(
            tenant=actor.tenant,
            kb=key,
            model=kb["model"],
            dims=kb["dims"],
            grants=actor.principals(),
            filters="{}",
            recall=40,
            codes="",
        )
        queries = [Query(kbs=[key], query=q, mode="vector") for _, q, _ in CASES]

        async def add(docs):
            task = await sdk.import_texts(actor, key, docs)
            state = await sdk.wait(actor, task, 600)
            assert state["status"] == "succeeded", state

        async def candidates(q):
            return [r["id"] for r in await sdk.searcher.dense(params, model, q)]

        try:
            added = 0
            for size in sorted(args.sizes):
                started = time.perf_counter()
                for offset in range(added, size, 100):
                    await add(data[offset : min(size, offset + 100)])
                rate = (size - added) / (time.perf_counter() - started)
                if not added:
                    for v in range(1, args.updates + 1):
                        await add(
                            [
                                Text(
                                    external_id="live",
                                    version=v,
                                    title="动态通知",
                                    text=f"第{v}号动态通知，展厅开放时段为每周二。",
                                )
                            ]
                        )
                added = size
                async with sdk.db.pool.connection() as conn:
                    await conn.execute("ANALYZE er_chunk")
                    await conn.execute("ANALYZE er_doc")
                active = await sdk.db.get(
                    """SELECT count(*) AS n FROM er_chunk x
                            JOIN er_doc d ON x.edition=d.active WHERE d.kb=%s""",
                    (key,),
                )
                usage = await sdk.db.get("""SELECT pg_relation_size('er_dense') AS index_bytes,
                             pg_table_size('er_chunk_shared') AS table_bytes""")
                opts.exact_max_chunks = None
                truth = [await candidates(q) for q in queries]
                for ef in [None, *args.ef]:
                    opts.exact_max_chunks = None if ef is None else 0
                    if ef is not None:
                        opts.hnsw_ef_search = ef
                    elapsed: list[float] = []
                    overlaps: list[float] = []
                    first: list[bool] = []
                    misses: set[int] = set()
                    fallback = sdk.stats.counts["exact_fallback"]
                    for _ in range(args.repeats):
                        for i, q in enumerate(queries):
                            start = time.perf_counter()
                            ids = await candidates(q)
                            elapsed.append((time.perf_counter() - start) * 1000)
                            overlaps.append(len(set(ids) & set(truth[i])) / len(truth[i]))
                            first.append(ids[0] == truth[i][0])
                            if truth[i][0] not in ids:
                                misses.add(i)
                    record = dict(
                        documents=size,
                        ingest_docs_s=round(rate, 2),
                        storage=usage,
                        active_chunks=active["n"],
                        ef=ef,
                        latency_ms=percentiles(elapsed),
                        overlap_at_40=round(statistics.mean(overlaps), 5),
                        first_rank_agreement=round(statistics.mean(first), 5),
                        missing_exact_leader=sorted(misses),
                        fallback=sdk.stats.counts["exact_fallback"] - fallback,
                    )
                    if args.evidence:
                        record["reranked"] = await evidence(sdk, actor, key)
                    results.append(record)
            print(
                json.dumps(
                    {
                        "args": vars(args),
                        "model": model.embedding,
                        "questions": len(queries),
                        "runs": results,
                    }
                )
            )
        finally:
            await sdk.delete_kb(actor, key)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--expanded",
        action="store_true",
        help="Compare the wider graph and inline vectors in an isolated schema",
    )
    parser.add_argument(
        "--inline", action="store_true", help="Use MAIN storage without changing graph parameters"
    )
    parser.add_argument("--sizes", type=int, nargs="+", default=[128, 1024, 2048, 4096])
    parser.add_argument("--ef", type=int, nargs="+", default=[40, 128, 256])
    parser.add_argument("--updates", type=int, default=78)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument(
        "--evidence", action="store_true", help="Also check gold evidence after reranking"
    )
    args = parser.parse_args()
    if (
        min(args.sizes) < 40
        or min(args.ef) < 40
        or max(args.ef) > 1000
        or args.repeats < 1
        or args.updates < 0
    ):
        parser.error("use at least 40 documents, positive repeats and ef within 40..1000")
    asyncio.run(main(args))
