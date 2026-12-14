"""Compare whole-batch caching and partial BGE reuse at identical committed versions."""

import argparse
import asyncio
import json
import time

from evidentrag.runtime import uid
from evidentrag.sdk import RAG
from evidentrag.types import Identity, Knowledge, Options, Query, Text

from .corpus import CASES, corpus
from .performance import percentiles
from .quality import evaluate


async def main(updates):
    actor = Identity(tenant="pairs-" + uid(), user="reviewer", admin=True)
    options = Options(
        workers=0, scheduler=False, result_cache=False, model_seconds=60, request_seconds=90
    )
    whole = options.model_copy(update={"pair_cache": False})
    times: dict[str, list[float]] = {"whole": [], "pairs": []}
    max_delta = 0.0
    compared = 0
    async with (
        RAG(options=Options(scheduler=False, tick=0.05)) as writer,
        RAG(options=whole, initialize=False) as control,
        RAG(options=options, initialize=False) as candidate,
    ):
        kb = (await writer.create(actor, Knowledge(name="pairs", acl=["*"])))["id"]

        async def publish(docs):
            task = await writer.import_texts(actor, kb, docs)
            state = await writer.wait(actor, task)
            assert state["status"] == "succeeded", state["error"]

        try:
            await publish(corpus(16))
            runs = [("whole", control), ("pairs", candidate)]
            for v in range(1, updates + 1):
                await publish(
                    [
                        Text(
                            external_id="live",
                            version=v,
                            title="动态通知",
                            text=f"第{v}号动态通知，展厅开放时段为每周二。",
                        )
                    ]
                )
                for _, question, gold in CASES[:4]:
                    q = Query(kbs=[kb], query=question)
                    # Alternate execution order on the same CPU and snapshot.
                    outputs = []
                    for key, sdk in runs:
                        start = time.perf_counter()
                        response = await sdk.search(actor, q)
                        times[key].append((time.perf_counter() - start) * 1000)
                        assert response["status"] == "hit", response["reasons"]
                        evidence = response["evidence"]
                        assert evaluate(evidence, gold, 5)["all_sources"]
                        scores = [entry.pop("score") for entry in evidence]
                        outputs.append((evidence, scores))
                    (left, x), (right, y) = outputs
                    assert left == right, "evidence or ranking changed"
                    max_delta = max(max_delta, *(abs(a - b) for a, b in zip(x, y, strict=True)))
                    compared += 1
                    runs.reverse()
            out = {
                "updates": updates,
                "comparisons": compared,
                "max_score_difference": max_delta,
                "results": {
                    key: {
                        "latency_ms": percentiles(times[key]),
                        "total_seconds": round(sum(times[key]) / 1000, 3),
                        "runtime": sdk.stats.snapshot(),
                    }
                    for key, sdk in runs
                },
            }
        finally:
            await writer.delete_kb(actor, kb)
    print(json.dumps(out))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--updates", type=int, default=16)
    args = parser.parse_args()
    if args.updates < 2:
        parser.error("use two or more revisions")
    asyncio.run(main(args.updates))
