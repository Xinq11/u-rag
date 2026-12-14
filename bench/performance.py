"""Real-model SDK measurements. Use a dedicated stack without other workers."""

import argparse
import asyncio
import json
import math
import platform
import resource
import sys
import time
from collections import Counter
from datetime import UTC, datetime

from urag import RAG
from urag.runtime import uid
from urag.types import Config, Identity, Knowledge, Options, Query, Retrieval, Source, Text

from .corpus import CASES, corpus


def percentiles(values):
    ordered = sorted(values)
    return {f"p{p}": round(ordered[math.ceil(len(values) * p / 100) - 1], 2) for p in (50, 95, 99)}


async def run(args):
    out = {
        "args": vars(args),
        "python": platform.python_version(),
        "machine": platform.machine(),
        "runs": [],
    }
    actor = Identity(tenant="bench-" + uid(), user="tester", admin=True)
    opts = Options(
        cache_size=0 if args.cache == "off" else 512,
        vector_reuse=args.cache != "off",
        result_cache=args.cache in ("result", "all"),
        score_cache=args.cache in ("score", "all"),
        pair_cache=not args.no_pairs,
        exact_max_chunks=args.exact_max_chunks,
        scheduler=False,
        search_concurrency=args.search_concurrency,
        adaptive_rerank=args.adaptive,
        ingest_parallel=args.ingest_parallel,
        request_seconds=args.request_seconds,
        model_seconds=args.model_seconds,
        tick=0.05,
    )
    async with RAG(options=opts) as sdk:
        health = await sdk.health()
        assert health["ready"], health
        out["models"] = next(iter(health["models"].values()))
        out["db"] = await sdk.db.get("""SELECT current_setting('server_version') AS postgres, extversion
                                  FROM pg_extension WHERE extname='vector'""")
        for n in args.sizes:
            kb = (
                await sdk.create(
                    actor,
                    Knowledge(
                        name=f"size-{n}",
                        acl=["*"],
                        config=Config(retrieval=Retrieval(rerank=args.rerank)),
                    ),
                )
            )["id"]
            try:
                start = time.perf_counter()
                docs = corpus(n)
                for i in range(0, n, 100):
                    task = await sdk.import_texts(actor, kb, docs[i : i + 100])
                    state = await sdk.wait(actor, task, 900)
                    assert state["status"] == "succeeded", state
                ingest = n / (time.perf_counter() - start)
                queries = [Query(kbs=[kb], query=q) for _, q, _ in CASES[: args.unique]]
                source = await sdk.save_source(actor, kb, Source(name="load"))
                version = 0
                for parallel in args.parallel:
                    for phase in args.phases:
                        if hasattr(sdk, "cache"):
                            sdk.cache.clear()
                        if phase == "hot":
                            for q in queries:
                                await sdk.search(actor, q)

                        delays: list[float] = []

                        async def update(kb=kb, source=source, delays=delays):
                            nonlocal version
                            version += 1
                            changed = datetime.now(UTC)
                            doc = Text(
                                external_id="live",
                                version=version,
                                title="动态通知",
                                text=f"第{version}号动态通知，展厅开放时段为每周二。",
                                changed_at=changed,
                            )
                            spec = Source(
                                name="load", options={"documents": [doc.model_dump(mode="json")]}
                            )
                            await sdk.save_source(actor, kb, spec, source)
                            t = await sdk.sync(actor, kb, source)
                            assert (await sdk.wait(actor, t))["status"] == "succeeded"
                            row = (await sdk.documents(actor, kb, external_id="live"))[0]
                            assert row["searchable_version"] == version
                            delays.append((row["published_at"] - changed).total_seconds() * 1000)

                        stop = asyncio.Event()

                        async def background(stop=stop, update=update):
                            while not stop.is_set():
                                await update()
                                await asyncio.sleep(0.1)

                        bg = asyncio.create_task(background()) if phase == "load" else None
                        if bg:
                            await asyncio.sleep(0.02)
                        gate = asyncio.Semaphore(parallel)
                        ms: list[float] = []
                        matches: list[bool] = []
                        degraded: Counter[str] = Counter()
                        counts = Counter(sdk.stats.counts)
                        stages = Counter(sdk.stats.ms)

                        async def request(
                            i,
                            gate=gate,
                            queries=queries,
                            phase=phase,
                            ms=ms,
                            matches=matches,
                            degraded=degraded,
                        ):
                            async with gate:
                                q = queries[i % len(queries)]
                                if phase == "cold" and hasattr(sdk, "cache"):
                                    sdk.cache.clear()
                                t = time.perf_counter()
                                result = await sdk.search(actor, q)
                                ms.append((time.perf_counter() - t) * 1000)
                                if result["status"] == "degraded":
                                    if not args.record_degraded:
                                        raise AssertionError(result["reasons"])
                                    degraded[",".join(result["reasons"]) or "unknown"] += 1
                                gold = CASES[i % len(queries)][2]
                                evidence = result["evidence"]
                                matches.append(
                                    all(
                                        any(
                                            e["external_id"] == key and quote in e["text"]
                                            for e in evidence
                                        )
                                        for key, quote in gold.items()
                                    )
                                    if gold
                                    else not evidence
                                )

                        start = time.perf_counter()
                        try:
                            await asyncio.gather(*(request(i) for i in range(args.requests)))
                        finally:
                            elapsed = time.perf_counter() - start
                            stop.set()
                            if bg:
                                await bg
                        delta = sdk.stats.counts - counts
                        means = {
                            k: round(v / delta[k], 3)
                            for k, v in (Counter(sdk.stats.ms) - stages).items()
                            if delta[k]
                        }
                        out["runs"].append(
                            dict(
                                size=n,
                                parallel=parallel,
                                phase=phase,
                                ingest_docs_s=round(ingest, 2),
                                latency_ms=percentiles(ms),
                                qps=round(len(ms) / elapsed, 2),
                                gold_matches=sum(matches),
                                degraded_by_reason=degraded,
                                counts=delta,
                                stage_ms=means,
                                cache_hits={
                                    k: round(delta[k + "_hit"] / max(delta[k + "_lookup"], 1), 3)
                                    for k in ("vector", "result", "score", "pair")
                                },
                                visibility_ms=percentiles(delays) if delays else None,
                                updates=len(delays),
                                peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                            )
                        )
                        if args.progress:
                            print(json.dumps(out["runs"][-1]), file=sys.stderr, flush=True)
            finally:
                await sdk.delete_kb(actor, kb)
    print(json.dumps(out))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "--progress", action="store_true", help="Write a JSON line per completed phase to stderr"
    )
    p.add_argument(
        "--record-degraded",
        action="store_true",
        help="Count degraded requests in latency and quality totals instead of aborting",
    )
    p.add_argument("--sizes", type=int, nargs="+", default=[16, 128])
    p.add_argument("--parallel", type=int, nargs="+", default=[1, 4])
    p.add_argument("--request-seconds", type=float, default=Options().request_seconds)
    p.add_argument("--search-concurrency", type=int, default=Options().search_concurrency)
    p.add_argument("--model-seconds", type=float, default=Options().model_seconds)
    p.add_argument("--rerank", type=int, default=Retrieval().rerank)
    p.add_argument("--requests", type=int, default=30)
    p.add_argument("--unique", type=int, default=4)
    p.add_argument("--cache", choices=["off", "vector", "score", "result", "all"], default="off")
    p.add_argument("--ingest-parallel", type=int, default=8)
    p.add_argument("--exact-max-chunks", type=int, help="Opt into size-based HNSW (0 to force ANN)")
    p.add_argument(
        "--adaptive", action=argparse.BooleanOptionalAction, default=Options().adaptive_rerank
    )
    p.add_argument("--no-pairs", action="store_true", help="Disable reuse of individual BGE scores")
    p.add_argument(
        "--phases", nargs="+", choices=["cold", "hot", "load"], default=["cold", "hot", "load"]
    )
    args = p.parse_args()
    if min(*args.sizes, *args.parallel, args.requests, args.unique) < 1 or args.unique > len(CASES):
        p.error("positive counts and an available query subset are required")
    asyncio.run(run(args))
