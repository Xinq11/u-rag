"""Estimate the evidence gate from unfiltered rerank outputs (bench.quality --threshold 0)."""

import argparse
import json
from pathlib import Path


def evaluate(reports):
    positive: list[float] = []
    negative: list[float] = []
    for report in reports:
        if report["min_score"] != 0:
            raise ValueError("run bench.quality --threshold 0")
        for _, _, hits, metrics in report["results"]["rerank"]["cases"]:
            group = negative if "false_positive" in metrics else positive
            group.append(hits[0][1] if hits else -1)
    if not positive or not negative:
        raise ValueError("include answerable and unanswerable questions")
    sweep = []
    for step in range(2, 20):
        gate = step / 20
        accepted = sum(v >= gate for v in positive)
        errors = sum(v >= gate for v in negative)
        balance = (accepted / len(positive) + 1 - errors / len(negative)) / 2
        sweep.append(
            dict(
                min_evidence=gate,
                accepted=accepted,
                false_positive=errors,
                balanced_accuracy=round(balance, 5),
            )
        )
    return dict(
        positive=len(positive),
        negative=len(negative),
        sweep=sweep,
        best=max(sweep, key=lambda row: row["balanced_accuracy"]),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    print(json.dumps(evaluate([json.loads(p.read_text()) for p in parser.parse_args().reports])))
