import argparse
import asyncio
import json
import math
from collections import defaultdict

from urag import RAG
from urag.runtime import uid
from urag.types import Config, Identity, Knowledge, Options, Query, Retrieval, Split

from . import scenarios
from .corpus import CASES, CHALLENGE, corpus


def evaluate(hits, gold, k):
    hits = hits[:k]
    ranks = []
    found = set()
    for i, x in enumerate(hits, 1):
        key = x["external_id"]
        terms = gold.get(key, ())
        if isinstance(terms, str):
            terms = (terms,)
        if key not in found and terms and all(term in x["text"] for term in terms):
            found.add(key)
            ranks.append(i)

    def dcg(rs):
        return sum(1 / math.log2(i + 1) for i in rs)

    if not gold:
        return {"false_positive": int(bool(hits))}
    return {
        "recall": len(found) / len(gold),
        "precision": len(found) / max(1, len(hits)),
        "all_sources": int(len(found) == len(gold)),
        "mrr": 1 / ranks[0] if ranks else 0,
        "ndcg": dcg(ranks) / dcg(range(1, min(k, len(gold)) + 1)),
    }


def summarize(stats):
    return {name: round(sum(values) / len(values), 5) for name, values in stats.items()}


async def main(args):
    a = Identity(tenant="benchmark-" + uid(), user="judge", admin=True)
    # During calibration reuse only model outputs. Run thresholding, restoration and
    # budget selection anew for every cutoff, instead of filtering a truncated top K.
    cutoffs = sorted({args.threshold, *args.sweep})
    opts = Options(
        cache_size=512 if args.sweep else 0,
        result_cache=False,
        scheduler=False,
        vector_reuse=False,
    )
    async with RAG(options=opts) as sdk:
        kb = (
            await sdk.create(
                a,
                Knowledge(
                    name="quality",
                    acl=["*"],
                    config=Config(
                        split=Split(segmenter=args.segmenter),
                        retrieval=Retrieval(neighbors=args.neighbors, rerank=args.rerank),
                    ),
                ),
            )
        )["id"]
        try:
            task = await sdk.import_texts(
                a, kb, scenarios.documents() if args.scenarios else corpus(16)
            )
            state = await sdk.wait(a, task, 600)
            assert state["status"] == "succeeded", state
            cases = scenarios.QUESTIONS if args.scenarios else CHALLENGE if args.challenge else CASES
            out = {
                "set": "scenarios" if args.scenarios else "challenge" if args.challenge else "standard",
                "neighbors": args.neighbors,
                "segmenter": args.segmenter,
                "rerank": args.rerank,
                "models": (await sdk.health())["models"],
                "k": args.k,
                "min_score": args.threshold,
                "results": {},
            }
            for mode in ("keyword", "vector", "hybrid", "rerank"):
                stats: dict[float, defaultdict[str, list[float]]] = {
                    t: defaultdict(list) for t in cutoffs
                }
                detail = []
                for idx, (kind, q, gold) in enumerate(cases):
                    for cutoff in cutoffs:
                        question = Query(kbs=[kb], query=q, mode=mode, top_k=args.k, min_score=cutoff)
                        response = await sdk.search(a, question)
                        assert response["status"] != "degraded", response["reasons"]
                        hits = response["evidence"]
                        scores = evaluate(hits, gold, args.k)
                        for name, v in scores.items():
                            stats[cutoff][name].append(v)
                        if cutoff == args.threshold:
                            ranked = [(h["external_id"], round(h["score"], 4)) for h in hits]
                            detail.append([idx, kind, ranked, scores])
                out["results"][mode] = {
                    "metrics": summarize(stats[args.threshold]),
                    "cases": detail,
                }
                if args.sweep:
                    out["results"][mode]["sweep"] = {str(t): summarize(stats[t]) for t in cutoffs}
            out["runtime"] = sdk.stats.snapshot()
            print(json.dumps(out, ensure_ascii=False))
        finally:
            await sdk.delete_kb(a, kb)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    selection = p.add_mutually_exclusive_group()
    selection.add_argument("--challenge", action="store_true")
    selection.add_argument("--scenarios", action="store_true")
    p.add_argument("--segmenter", choices=["jieba", "bigram"], default="bigram")
    p.add_argument("--neighbors", type=int, default=0)
    p.add_argument("--rerank", type=int, default=Retrieval().rerank)
    p.add_argument("--k", type=int, default=3)
    p.add_argument("--threshold", type=float, default=0.35)
    p.add_argument("--sweep", type=float, nargs="+", default=[], help="Additional cutoffs to compare")
    args = p.parse_args()
    if not 1 <= args.k <= 100 or not all(0 <= t <= 1 for t in [args.threshold, *args.sweep]):
        p.error("use K in 1..100 and thresholds in 0..1")
    asyncio.run(main(args))
