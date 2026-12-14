"""Paired cold SDK queries on the same documents, model and permissions."""

import argparse
import asyncio
import json
import statistics
import time
from collections import defaultdict

from urag import RAG, Identity, Knowledge, Options, Query
from urag.runtime import uid
from urag.types import Config, Retrieval

from .corpus import CASES, CHALLENGE, corpus
from .performance import percentiles
from .quality import evaluate, summarize

# Additional probes for ambiguous wording, multiple required passages and missing facts.
PROBES = [
    ("改写", "公司图书馆允许我把书带回家几天？", {"library": "三十天"}),
    ("改写", "未拆封的东西签收后第几天之前可以无理由退回？", {"return": "七天内"}),
    ("改写", "访客的车停在园区南门，免费多久？", {"parking": "首小时免费"}),
    ("表格", "想预订霁月开会，房间最多能坐几人？", {"rooms": "霁月 | 28"}),
    ("多文档", "出差如何报销上海酒店和出租车？", {"stay": "八百元", "city": "行程单"}),
    ("多文档", "早餐何时结束，图书馆最多借几本书？", {"dining": "九点", "library": "五本"}),
    ("编号", "XQ-740 需要换什么线？", {"device2": "显示器数据线"}),
    ("长文档", "请问蓝鲸工单系统的窗口在东楼几层？", {"train": "三层北侧"}),
    ("无答案", "到杭州出差的住宿上限是多少？", {}),
    ("无答案", "年假每年最多能请几天？", {}),
    ("无答案", "图书馆的开放时间是几点到几点？", {}),
    ("无答案", "XQ-707 设备故障怎么修复？", {}),
]


def report(samples):
    metrics = defaultdict(list)
    for row in samples:
        for key, value in row["metrics"].items():
            metrics[key].append(value)
    times = [row["ms"] for row in samples]
    return {
        "queries": len(times),
        "latency_ms": {**percentiles(times), "mean": round(statistics.mean(times), 2)},
        "pairs": sum(x["pairs"] for x in samples),
        "pruned": sum(x["pruned"] for x in samples),
        "expanded": sum(x["expanded"] for x in samples),
        "metrics": summarize(metrics),
    }


async def run(size, k, rerank):
    actor = Identity(tenant=uid(), user="judge", admin=True)
    opts = Options(cache_size=0, vector_reuse=False, scheduler=False, tick=0.05)
    async with RAG(options=opts) as sdk:
        health = await sdk.health()
        assert health["ready"], health
        models = next(iter(health["models"].values()))
        kb = (
            await sdk.create(
                actor,
                Knowledge(
                    name="rerank-benchmark",
                    acl=["*"],
                    config=Config(retrieval=Retrieval(rerank=rerank)),
                ),
            )
        )["id"]
        try:
            docs = corpus(size)
            for i in range(0, size, 100):
                task = await sdk.import_texts(actor, kb, docs[i : i + 100])
                state = await sdk.wait(actor, task, 600)
                assert state["status"] == "succeeded", state
            await sdk.search(actor, Query(kbs=[kb], query="模型预热"))
            sets: dict[str, dict] = {}
            for name, cases in [("standard", CASES), ("challenge", CHALLENGE), ("probes", PROBES)]:
                samples: dict[str, list[dict]] = {"full": [], "adaptive": []}
                for i, (_, question, gold) in enumerate(cases):
                    q = Query(kbs=[kb], query=question, top_k=k)
                    for adaptive in (bool(i % 2), not bool(i % 2)):
                        sdk.options.adaptive_rerank = adaptive
                        before = sdk.stats.counts.copy()
                        start = time.perf_counter()
                        answer = await sdk.search(actor, q)
                        elapsed = time.perf_counter() - start
                        assert answer["status"] != "degraded", answer["reasons"]
                        delta = sdk.stats.counts - before
                        hits = answer["evidence"]
                        samples["adaptive" if adaptive else "full"].append(
                            {
                                "ms": round(elapsed * 1000, 2),
                                "pairs": delta["rerank_pairs"],
                                "pruned": delta["rerank_pruned"],
                                "expanded": delta["rerank_expanded"],
                                "metrics": evaluate(hits, gold, k),
                                "hits": [[h["external_id"], h["score"]] for h in hits],
                            }
                        )
                sets[name] = {mode: {**report(rows), "samples": rows} for mode, rows in samples.items()}
            summary = {
                mode: report([row for group in sets.values() for row in group[mode]["samples"]])
                for mode in ("full", "adaptive")
            }
            return {
                "models": models,
                "size": size,
                "rerank": rerank,
                "k": k,
                "summary": summary,
                "sets": sets,
            }
        finally:
            await sdk.delete_kb(actor, kb)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--size", type=int, default=16)
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--rerank", type=int, default=Retrieval().rerank)
    args = parser.parse_args()
    if args.size < 16 or not 1 <= args.k <= 100:
        parser.error("require at least 16 documents and 1 <= k <= 100")
    print(json.dumps(asyncio.run(run(args.size, args.k, args.rerank)), ensure_ascii=False))
