import io
import unittest
import zipfile

from urag.parser import parse, split, tokens
from urag.types import Document, Error, Options, Split

from .support import ADMIN, Case


class FileParsers(unittest.IsolatedAsyncioTestCase):
    async def test_pdf_location_and_scan(self):
        from reportlab.pdfgen.canvas import Canvas

        for blank in [False, True]:
            target = io.BytesIO()
            c = Canvas(target)
            c.showPage()
            if not blank:
                c.drawString(120, 620, "XYZ-TICKET-704")
            c.showPage()
            c.save()
            if blank:
                with self.assertRaisesRegex(Error, "ocr_required"):
                    await parse(target.getvalue(), "pdf", Options())
            else:
                blocks = await parse(target.getvalue(), "pdf", Options())
                self.assertEqual(blocks[0].page, 2)
                self.assertIn("XYZ-TICKET-704", blocks[0].text)

    async def test_docx_structure_and_header(self):
        from docx import Document as Word

        buf = io.BytesIO()
        doc = Word()
        doc.add_heading("星河", level=1)
        doc.add_heading("价格", level=2)
        doc.add_paragraph("段落甲")
        table = doc.add_table(2, 2)
        table.cell(0, 0).text = "地区"
        table.cell(0, 1).text = "价格"
        table.cell(1, 0).text = "上海"
        table.cell(1, 1).text = "800"
        doc.save(buf)
        blocks = await parse(buf.getvalue(), "docx", Options())
        self.assertEqual(blocks[0].heading, ["星河", "价格"])
        self.assertEqual(blocks[1].header, "地区 | 价格")
        self.assertEqual(blocks[1].text, "上海 | 800")

    async def test_invalid_bomb_and_timeout(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("content.xml", b"z" * (17 * 1024**2))
        with self.assertRaisesRegex(Error, "parse_limit"):
            await parse(data.getvalue(), "xlsx", Options(parse_mb=128))
        with self.assertRaisesRegex(Error, "invalid_file"):
            await parse(b"abc", "docx", Options())
        with self.assertRaisesRegex(Error, "parse_timeout"):
            await parse(b"abc", "pdf", Options(parse_seconds=0.001))

    async def test_chinese_heading_overlap_and_table(self):
        md = "# 根\n## 章节\n" + ("甲乙丙丁" * 100) + "\n|名称|金额|\n|---|---|\n|项目|十元|"
        blocks = await parse(md.encode(), "md", Options())
        parents = split(blocks, Split(parent=160, child=40, overlap=10), Options())
        self.assertEqual(len(parents), 4)
        self.assertEqual(parents[0].children[1][0], 30)
        self.assertIn("名称", parents[-1].children[0][1])
        self.assertEqual(parents[1].location["heading"], ["根", "章节"])
        self.assertEqual(tokens("云杉馆 VPN XQ-704"), ["云杉", "杉馆", "vpn", "idxq704", "xq", "704"])

    async def test_structured_and_limits(self):
        blocks = await parse(
            '[{"text":"正文","page":3,"heading":["制度"]}]'.encode(), "structured", Options()
        )
        self.assertEqual(blocks[0].heading, ["制度"])
        for data, code in [
            (b"  ", "empty_document"),
            (b"abc", "parse_limit"),
            (b"\xff", "invalid_text"),
        ]:
            with self.assertRaisesRegex(Error, code):
                await parse(data, "txt", Options(max_chars=2))


class Spreadsheet(Case):
    async def test_sheet_end_to_end_and_location(self):
        from openpyxl import Workbook

        target = io.BytesIO()
        book = Workbook()
        sheet = book.active
        sheet.title = "运价"
        sheet.append(["线路", "价格"])
        sheet.append(["沪杭线", "三元"])
        sheet.append(["西北线", "十八元"])
        book.save(target)
        task = await self.sdk.upload(
            ADMIN,
            self.kb,
            Document(external_id="price", version=1, title="运费", format="xlsx"),
            target.getvalue(),
        )
        await self.done(task)
        item = (await self.search("西北线"))["evidence"][0]
        self.assertEqual(item["location"]["sheet"], "运价")
        self.assertEqual(item["location"]["row"], 3)
        self.assertIn("线路", item["text"])
        self.assertIn("十八元", item["text"])

    async def test_vertical_merge_stops_at_declared_boundary_and_skips_blank_rows(self):
        from openpyxl import Workbook

        buf = io.BytesIO()
        book = Workbook()
        sheet = book.active
        for row in [["类别", "单位"], ["饮料", "杯"], [], [None, "瓶"], [None, "袋"]]:
            sheet.append(row)
        sheet.merge_cells("A2:A4")
        book.save(buf)
        rows = await parse(buf.getvalue(), "xlsx", Options())
        self.assertEqual(
            [(r.row, r.text) for r in rows], [(2, "饮料 | 杯"), (4, "饮料 | 瓶"), (5, " | 袋")]
        )

        parent = split(rows, Split(), Options())[0]
        self.assertIn("饮料 | 瓶", parent.body)
        self.assertIn("单位：瓶", parent.children[1][1])

    async def test_single_nonempty_row_is_not_lost(self):
        from openpyxl import Workbook

        buf = io.BytesIO()
        book = Workbook()
        book.active.append([None])
        book.active.append(["独立单元格"])
        book.save(buf)
        contents = await parse(buf.getvalue(), "xlsx", Options())
        self.assertEqual([(s.row, s.text) for s in contents], [(2, "独立单元格")])

    async def test_structured_nul_is_rejected_before_storage(self):
        import json

        with self.assertRaisesRegex(Error, "invalid_text"):
            await parse(json.dumps([{"text": "abc\x00def"}]).encode(), "structured", Options())
