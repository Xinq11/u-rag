"""Exercise all six inputs through the installed SDK, API worker and real models."""

import asyncio
import io
import json
import os
import secrets

import httpx
from docx import Document as Word
from openpyxl import Workbook
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from evidentrag.sdk import RAG
from evidentrag.types import Document, Identity, Knowledge, Options, Query, Section, Text


def pdf(blank=False):
    data = io.BytesIO()
    canvas = Canvas(data)
    canvas.showPage()
    if not blank:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        canvas.setFont("STSong-Light", 16)
        canvas.drawString(90, 660, "蓝鲸工单系统的服务窗口在东楼三层北侧。")
    canvas.showPage()
    canvas.save()
    return data.getvalue()


def samples():
    word = Word()
    word.add_heading("住宿标准", level=1)
    table = word.add_table(2, 2)
    table.cell(0, 0).text = "出差城市"
    table.cell(0, 1).text = "住宿费上限"
    table.cell(1, 0).text = "广州"
    table.cell(1, 1).text = "每晚六百元"
    docx = io.BytesIO()
    word.save(docx)
    book = Workbook()
    sheet = book.active
    sheet.title = "国内运价"
    sheet.append(["快递线路", "首重", "续重"])
    sheet.append(["西北", "十八元", "六元"])
    xlsx = io.BytesIO()
    book.save(xlsx)
    return [
        (
            "txt",
            "异地交通",
            "异地公务出行可报销高铁二等座。".encode(),
            "公务高铁能报销几等座？",
            "二等座",
            {"offset": 0},
        ),
        (
            "md",
            "园区停车",
            "# 来访指南\n## 车辆\n园区访客停车首小时免费。".encode(),
            "园区访客停车优惠是什么？",
            "首小时免费",
            {"row": 3, "heading": ["来访指南", "车辆"]},
        ),
        ("pdf", "信息化服务", pdf(), "蓝鲸工单系统服务窗口在哪里？", "东楼三层北侧", {"page": 2}),
        (
            "docx",
            "差旅住宿",
            docx.getvalue(),
            "广州出差住宿费每晚上限是多少？",
            "广州 | 每晚六百元",
            {"row": 2, "heading": ["住宿标准"], "table_header": "出差城市 | 住宿费上限"},
        ),
        (
            "xlsx",
            "快递运价",
            xlsx.getvalue(),
            "西北线路的快递续重费是多少？",
            "西北 | 十八元 | 六元",
            {"sheet": "国内运价", "row": 2, "table_header": "快递线路 | 首重 | 续重"},
        ),
        (
            "structured",
            "会议室容量",
            [Section(text="霁月会议室可容纳二十八人。", heading=["接待"], row=6)],
            "霁月会议室能容纳多少人？",
            "二十八人",
            {"heading": ["接待"], "row": 6},
        ),
    ]


async def main():
    users = json.loads(os.environ["RAG_IDENTITIES"])
    admin = Identity(**next(value for value in users.values() if value.get("admin")))
    key = next(token for token, value in users.items() if not value.get("admin"))
    reader = Identity(**users[key])
    output = {}
    cases = await asyncio.to_thread(samples)
    async with (
        httpx.AsyncClient(
            base_url=os.getenv("API_URL", "http://api:8000"),
            trust_env=False,
            timeout=60,
            headers={"Authorization": "Bearer " + key},
        ) as api,
        RAG(options=Options(workers=0, scheduler=False, cache_size=0), initialize=False) as sdk,
    ):
        assert (await api.get("/health")).raise_for_status().json()["ready"]
        name = "格式验证-" + secrets.token_hex(6)
        kb = (await sdk.create(admin, Knowledge(name=name, acl=["d:ops"])))["id"]
        try:
            tasks = []
            for fmt, title, data, *_ in cases:
                meta = dict(external_id=fmt, title=title, version=1, format=fmt)
                if fmt == "structured":
                    tasks.append(await sdk.import_texts(admin, kb, [Text(**meta, text=data)]))
                else:
                    tasks.append(await sdk.upload(admin, kb, Document(**meta), data))
            for task in tasks:
                status = await sdk.wait(admin, task)
                assert status["status"] == "succeeded", status["error"]
            for fmt, _, _, question, quote, expected in cases:
                q = Query(kbs=[kb], query=question, top_k=3)
                result = (await api.post("/search", json=q.model_dump())).raise_for_status().json()
                assert result["status"] == "hit", fmt
                assert result == await sdk.search(reader, q), fmt
                hit = result["evidence"][0]
                assert hit["external_id"] == fmt and hit["version"] == 1 and quote in hit["text"], fmt
                assert expected.items() <= hit["location"].items(), fmt
                assert hit["scoring"] == "sigmoid"
                output[fmt] = {
                    "location": hit["location"],
                    "score": hit["score"],
                    "sdk_http_equal": True,
                }
            blank = Document(external_id="scan", version=1, title="无文本扫描件", format="pdf")
            task = await sdk.upload(admin, kb, blank, pdf(blank=True))
            status = await sdk.wait(admin, task)
            assert status["status"] == "failed" and status["error"] == "ocr_required"
            assert not (await sdk.documents(admin, kb, external_id="scan"))[0]["searchable"]
            output["scan"] = status["error"]
        finally:
            await sdk.delete_kb(admin, kb)
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
