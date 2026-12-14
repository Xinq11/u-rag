import json
import statistics
import time

from urag_models.local import Engine
from urag_models.weights import BGE_INT8


def main():
    m = Engine(BGE_INT8)
    q = "访客申请权限的流程是什么？"
    texts = [
        (v * 20)[:n]
        for n, v in zip(
            [24, 40, 67, 83, 106, 132, 155, 183],
            [
                "访客通行需要岗位负责人批准后向前台提交有效证件。",
                "正式员工入职当天提交资料。",
                "离职申请须在系统办理。",
                "预约办公位需要接待人员签字确认。",
            ]
            * 2,
            strict=True,
        )
    ]
    scores = [m.infer([x], q)[0] for x in texts]
    data = {}
    for name, group in [
        ("short", texts[:2] * 3),
        ("varied", texts[:6]),
        ("long", texts[2:]),
        ("short2", texts[:2] * 3),
    ]:
        vals = m.infer(group, q)
        times = []
        for _ in range(7):
            t = time.perf_counter()
            m.infer(group, q)
            times.append(round((time.perf_counter() - t) * 1000, 1))
        data[name] = dict(
            median=statistics.median(times),
            times=times,
            max_drift=max(abs(scores[texts.index(x)] - v) for x, v in zip(group, vals, strict=True)),
        )
    print(json.dumps(dict(scores=scores, data=data)))


if __name__ == "__main__":
    main()
