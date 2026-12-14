"""Two public multi-format regression sets. Neither is an independent blind evaluation."""

import argparse
import asyncio
import io
import json
from collections import defaultdict

from docx import Document as Word
from openpyxl import Workbook
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from urag import RAG, Identity, Knowledge, Options, Query
from urag.runtime import uid
from urag.types import Document

from .quality import evaluate, summarize


def fixtures():
    manual = """# 联合实验室设备借用办法
## 一、适用范围
本办法适用于成员单位共同出资购置的仪器。由学校单独购置的教学设备由各院系自行管理，不得从联合实验室的预约系统申领。
借用人必须是本年度项目成员。访问学者由合作课题的负责人代为办理登记，离岗前须完成实物交接。
出借设备仍计入原单位的资产账。使用期间发生的耗材费用在借方承担的课题预算中列支。
## 二、排期
财产管理员每周三下午公布下周开放的机时和暂停外借的仪器清单。新加入的课题组须录入负责人的紧急联系方式，经实验室秘书线下核验后方可提交申请。
同一仪器的两个申请时间重叠时，优先安排配合样品保质期的实验。遇到评审答辩周，教学演示的优先级仍低于有效期不足两天的生物样品。
使用预约系统的人员必须参加相应设备的培训和现场操作考核。只通过理论测验的成员可在工程师陪同下观摩，不得独立开机。
## 三、领取与交接
凭预约流水号和本人校园卡在二楼资产室领取。设备已经运送至合作单位的，由双方管理员视频验收。照片需包含铭牌、开机画面和随机配件。
周末无人值班，周五下午四点以后不再办理新借用。申请人逾期未领取，预约会自动取消。该自动取消不计入违约次数。
领用时如发现序列号与清单不符，停止办理并由原单位更正台账。更正后无需重新排队，以原预约时段为准。
## 四、期限与续借
便携式仪器一次最多借用十个自然日。完成三次以上跨校联合测试的项目可申请延长，延长期间住宿和交通费用按接收单位现行标准办理。
如排期表中已有他人候补，管理员不得批准续借。没有候补时，借用人最迟在到期前两个工作日提交续借申请，续借只能办理一次。
显微成像设备不适用前款。为保证光学校准稳定，成像设备单次最多借用四十八小时，期满必须送回原机房，不接受续借。
## 五、归还
设备归还前应清除样品和本地临时文件，保留原始测试日志。管理员需核对镜头和电缆，完成通电自检并上传确认单。异地归还需使用原防震包装。
对于在运输过程中发生的外观破损，应先拍照留证，取得承运人的书面签收记录，再向原单位提交维修申请。不得自行拆开送修。
## 六、课题结项
结项日尚未归还的仪器由课题负责人代管，七日内办理交接。确需转给下一课题的设备，原借用人仍须先在系统办理归还。
项目秘书应在最后一笔结算完成后的十五日内提交使用时长和维修成本汇总。系统按设备编号归档，年度审计完成前不得销毁纸质凭证。"""
    yield "rules", "md", "联合实验室", manual.encode()
    yield (
        "cli",
        "md",
        "样本库导出",
        """# 数据命令行
## 一致性导出
```bash
# 仅导出已归档样本
sample-export --state archived --manifest list.tsv
```
清单默认以制表符分隔，文本字段中的换行转义为反斜线加字母 n。全量归档包的校验文件名是 manifest.sha256。
## 预览
预览清单使用逗号分隔，只展示最近的二十行。""".encode(),
    )
    word = Word()
    word.add_heading("值守楼宇", 1)
    for i, rows in enumerate(
        [
            [("西院", "青桐楼", "208"), ("西院", "梧桐楼", "217")],
            [("东院", "明远楼", "402"), ("东院", "明德楼", "509")],
        ]
    ):
        if i:
            word.add_page_break()
        table = word.add_table(rows=4, cols=3)
        for row, vals in zip(
            table.rows, [("院区", "楼宇", "值班室"), rows[0], ("", "", ""), rows[1]], strict=True
        ):
            for cell, value in zip(row.cells, vals, strict=True):
                cell.text = value
        table.cell(1, 0).merge(table.cell(3, 0))
    data = io.BytesIO()
    word.save(data)
    yield "rooms", "docx", "管理员值班地点", data.getvalue()
    book = Workbook()
    for i, price in enumerate([68, 82]):
        sheet = book.create_sheet() if i else book.active
        sheet.title = ("上半年", "下半年")[i]
        sheet.append(["地区", "运输方式", "首箱", "加箱"])
        sheet.append(["沿海", "常温", price, 13])
        sheet.append([])
        sheet.append([None, "冷藏", price + 25, 21])
        sheet.merge_cells("A2:A4")
        sheet.append(["内陆", "常温", price + 10, 16])
    data = io.BytesIO()
    book.save(data)
    yield "fees", "xlsx", "样品运输结算标准", data.getvalue()
    data = io.BytesIO()
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    c = Canvas(data)
    for i, body in enumerate(
        [
            "成像设备周三上午例行校准，暂停借还。",
            "光谱仪的专用转接线由库房随主机一起发放，遗失后按两百元赔偿。",
            "夜间照明故障可联系后勤调度。",
        ]
    ):
        c.setFont("STSong-Light", 12)
        c.drawString(50, 780, "联合实验室通告")
        c.drawString(50, 660, body)
        c.drawString(120, 360, "内部资料")
        c.drawString(280, 40, str(i + 1))
        c.showPage()
    c.save()
    yield "notice", "pdf", "库房通告", data.getvalue()


CASES = [
    ("访问学者通过谁登记仪器借用？", {"rules": "合作课题的负责人"}),
    ("借用仪器只过了笔试能自己操作吗？", {"rules": "不得独立开机"}),
    ("借的是显微成像设备，能用多久，能否延期？", {"rules": "四十八小时"}),
    ("有其他人排队还能延长借期吗？", {"rules": "不得批准续借"}),
    ("课题结束但设备还没还，由谁负责保管？", {"rules": "课题负责人代管"}),
    ("成像设备最多借多久，周三上午能还吗？", {"rules": "四十八小时", "notice": "暂停借还"}),
    ("归档数据清单用什么分隔符？", {"cli": "制表符"}),
    ("导出归档样本清单用什么命令？", {"cli": "--state archived"}),
    ("明德楼和明远楼值班室分别在哪？", {"rooms": ("402", "509")}),
    ("下半年沿海地区冷藏首箱价格？", {"fees": "冷藏 | 107"}),
    ("上半年沿海两种运输方式首箱分别多少钱？", {"fees": ("常温 | 68", "冷藏 | 93")}),
    ("光谱仪专用转接线丢失需要赔多少钱？", {"notice": "两百元"}),
    ("借用需要交多少保证金？", {}),
    ("仪器损坏定损的申诉期限是几天？", {}),
    ("明理楼值班室在哪间？", {}),
    ("导出接口每秒允许多少请求？", {}),
]


# Previously inspected during development. Keep for regression comparisons only.
AUDIT = [
    ("下周仪器停借清单哪天能看到？", {"rules": "每周三下午"}),
    ("两个组抢同一个时段，样本快过期了可以优先吗？", {"rules": "优先安排配合样品保质期的实验"}),
    ("已运到外校的仪器怎么验收，照片要拍什么？", {"rules": ("视频验收", "随机配件")}),
    ("周五快下班了，四点半还给办新借用吗？", {"rules": "周五下午四点以后"}),
    ("续借最晚什么时候提、可以办几次？", {"rules": ("两个工作日", "只能办理一次")}),
    ("物流磕坏了借来的机器，能直接送修吗？", {"rules": "不得自行拆开送修"}),
    ("预览清单的分隔符是什么？", {"cli": "预览清单使用逗号分隔"}),
    ("全量归档包用哪个文件验完整性？", {"cli": "manifest.sha256"}),
    ("青桐楼的值班人员在哪里办公？", {"rooms": "青桐楼 | 208"}),
    ("下半年发往内陆，常温首箱和加箱各收多少？", {"fees": "内陆 | 常温 | 92 | 16"}),
    ("上半年寄冷藏品到沿海，加一个箱子要补多少？", {"fees": "冷藏 | 93 | 21"}),
    (
        "项目结束的设备由谁交接，光谱仪配的线弄丢了怎么赔？",
        {"rules": "课题负责人代管", "notice": "按两百元赔偿"},
    ),
    ("联合实验室哪年挂牌？", {}),
    ("青桐楼值班室的分机号是多少？", {}),
    ("能给出内陆地区冷藏运输的标准吗？", {}),
    ("命令行怎样只导出指定日期的数据？", {}),
]


async def main(cases):
    actor = Identity(tenant=uid(), user="judge", admin=True)
    async with RAG(options=Options(cache_size=0, scheduler=False, model_seconds=60)) as sdk:
        kb = (await sdk.create(actor, Knowledge(name="heldout", acl=["*"])))["id"]
        try:
            for key, fmt, title, data in fixtures():
                job = await sdk.upload(
                    actor, kb, Document(external_id=key, format=fmt, title=title, version=1), data
                )
                state = await sdk.wait(actor, job, 180)
                assert state["status"] == "succeeded", state
            out = {}
            for mode in ("keyword", "vector", "hybrid", "rerank"):
                stats = defaultdict(list)
                missed = []
                leaders = []
                coverage = []
                for i, (question, gold) in enumerate(cases):
                    answer = await sdk.search(
                        actor, Query(kbs=[kb], mode=mode, query=question, top_k=3)
                    )
                    assert answer["status"] != "degraded"
                    evidence = answer["evidence"]
                    leaders.append(evidence[0]["score"] if evidence else None)
                    coverage.append(evidence[0]["lexical_coverage"] if evidence else None)
                    scores = evaluate(evidence, gold, 3)
                    if not scores.get("all_sources", 1) or scores.get("false_positive"):
                        missed.append(i)
                    for k, v in scores.items():
                        stats[k].append(v)
                out[mode] = dict(
                    metrics=summarize(stats), missed=missed, leaders=leaders, lexical_coverage=coverage
                )
            print(json.dumps(out))
        finally:
            await sdk.delete_kb(actor, kb)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--audit", action="store_true", help="Use the second regression set")
    asyncio.run(main(AUDIT if parser.parse_args().audit else CASES))
