"""Check real model outputs over several orders, padding lengths and batch sizes."""

import asyncio
import json

from urag.inference import Remote


async def main():
    remote = Remote()
    try:
        query = "如何申请客户驻场补贴？"
        texts = [
            "申请驻场补贴需由项目负责人审批。",
            "驻场期间的费用提交项目经理，按月结算。",
            "客户补贴何时发放？",
            "宿舍由客户提供。",
            "申请表见附录。",
            "其他地区按省会标准执行。",
            "无需申请补贴",
            "正文很长的对照资料。" * 37,
        ]
        singles = [(await remote.rerank(query, [t]))[0] for t in texts]
        drift: list[float] = []
        for shift in (0, 1, 4):
            order = list(range(shift, len(texts))) + list(range(shift))
            batch = await remote.rerank(query, [texts[i] for i in order])
            drift.extend(abs(singles[i] - v) for i, v in zip(order, batch, strict=True))
        print(
            json.dumps(
                dict(
                    model=remote.reranker, scores=singles, max_drift=max(drift), comparisons=len(drift)
                )
            )
        )
        assert max(drift) < 1e-4
    finally:
        await remote.close()


if __name__ == "__main__":
    asyncio.run(main())
