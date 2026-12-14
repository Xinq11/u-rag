"""File adapters run in a separate process with a memory and wall-time budget."""

import asyncio
import io
import json
import os
import re
import sys
import unicodedata
import zipfile
from dataclasses import dataclass
from itertools import zip_longest

from pydantic import TypeAdapter

from .types import DocumentError, Error, Options, Section

SECTIONS = TypeAdapter(list[Section])
HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*\|[| :\-]+$")
CJK = r"\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af\u3040-\u30ff\uac00-\ud7af"
WORD = rf"[^\W_{CJK}]+"
TERM = re.compile(rf"[{CJK}]+|{WORD}(?:[._/\-]{WORD})*")
CODE = re.compile(r"[a-z][a-z0-9]*(?:[-_][a-z0-9]+)+")


def normalize(text):
    return unicodedata.normalize("NFKC", text).casefold().strip()


def identifiers(text):
    return [
        "id" + word.replace("-", "").replace("_", "")[:128]
        for word in TERM.findall(normalize(text))
        if CODE.fullmatch(word) and any(c.isdigit() for c in word)
    ]


def tokens(text, segmenter="bigram"):
    if segmenter == "jieba":
        try:
            import jieba
        except ImportError:
            raise Error("segmenter_unavailable", 503) from None

    out: list[str] = []
    for token in TERM.findall(normalize(text)):
        if re.match(f"[{CJK}]", token):
            if segmenter == "jieba":
                out.extend(piece[:128] for piece in jieba.cut_for_search(token, HMM=False))
                continue
            if len(token) == 1:
                out.append(token)
            out.extend(token[i : i + 2] for i in range(len(token) - 1))
        else:
            parts = re.split(r"[._/\-]", token)
            if len(parts) > 1 or (
                token.isascii() and token[0].isalpha() and any(c.isdigit() for c in token)
            ):
                out.append("id" + "".join(parts)[:128])
            out.extend(p[:128] for p in parts)
    return out


def update_heading(stack, level, title):
    del stack[level - 1 :]
    stack.extend([""] * (level - 1 - len(stack)))
    stack.append(title.strip()[:256])


def markdown(text):
    stack: list[str] = []
    body: list[str] = []
    lines = text.splitlines()
    start = 1
    i = 0
    fence = None
    while i < len(lines):
        line = lines[i]
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence or marker:
            if fence and marker and marker[1].startswith(fence) and not line[marker.end() :].strip():
                fence = None
            elif not fence and marker:
                fence = marker[1]
            body.append(line)
            i += 1
            continue
        h = HEADING.match(line)
        table = "|" in line and i + 1 < len(lines) and TABLE_RULE.match(lines[i + 1])
        if h or table:
            if body:
                yield Section(text="\n".join(body), heading=list(filter(None, stack)), row=start)
                body.clear()
            if h:
                update_heading(stack, len(h[1]), h[2])
                i += 1
            else:
                table_id = str(i + 1)
                i += 2
                while i < len(lines) and "|" in lines[i]:
                    yield Section(
                        text=lines[i],
                        heading=list(filter(None, stack)),
                        header=line,
                        row=i + 1,
                        table=table_id,
                    )
                    i += 1
            start = i + 1
        else:
            body.append(line)
            i += 1
    if body:
        yield Section(text="\n".join(body), heading=list(filter(None, stack)), row=start)


def sheet_rows(sheet, opts):
    # The read-only worksheet iterator omits merge metadata. Read ranges once,
    # without materializing the grid or expanding a range into individual cells.
    from defusedxml.ElementTree import iterparse
    from openpyxl.utils.cell import range_boundaries

    starts: dict[int, list[tuple[int, int, int]]] = {}
    count = 0
    with sheet.parent._archive.open(sheet._worksheet_path) as xml:
        for _, element in iterparse(xml, events=("end",)):
            if element.tag.endswith("}mergeCell"):
                count += 1
                if count > opts.max_chunks:
                    raise DocumentError("parse_limit")
                left, top, right, bottom = range_boundaries(element.attrib["ref"])
                starts.setdefault(top, []).append((left - 1, right, bottom))
            element.clear()
    active: list[tuple[int, int, int, object]] = []
    for number, row in enumerate(sheet.values, 1):
        if not any(x is not None for x in row):
            yield (), False, False
            continue
        active = [area for area in active if area[2] >= number]
        horizontal = False
        for left, right, bottom in starts.get(number, ()):
            if left < len(row) and row[left] is not None:
                active.append((left, right, bottom, row[left]))
                horizontal |= right - left > 1
        cells = list(row)
        for left, right, _, value in active:
            for col in range(left, min(right, len(cells))):
                if cells[col] is None:
                    cells[col] = value
        while cells and cells[-1] is None:
            cells.pop()
        yield cells, horizontal, bool(active)


def spreadsheet(sheet, opts):
    """Start a new table on a structural break, not every blank line."""
    columns: list[str] = []
    nested = False
    gap = False
    data = False
    numeric = False
    start = 0
    for number, (cells, merge, in_merge) in enumerate(sheet_rows(sheet, opts), 1):
        if not cells:
            gap = True
            continue
        values = [str(x) if x is not None else "" for x in cells]
        labels = all(isinstance(x, str) and x.strip() for x in cells)
        if not columns or (
            gap
            and (
                merge
                or (
                    not in_merge
                    and labels
                    and (len(values) != len(columns) or numeric or values == columns)
                )
            )
        ):
            if columns and not data:
                yield Section(text=" | ".join(columns), sheet=sheet.title, row=start)
            columns = values
            nested = merge
            start = number
            data = numeric = False
        elif nested and all(x is None or isinstance(x, str) for x in cells):
            columns = [
                " / ".join(dict.fromkeys(x for x in pair if x))
                for pair in zip_longest(columns, values, fillvalue="")
            ]
            nested = merge
        else:
            nested = False
            data = True
            numeric |= any(isinstance(x, (int, float)) for x in cells)
            yield Section(
                text=" | ".join(values + [""] * max(0, len(columns) - len(values))),
                header=" | ".join(columns),
                sheet=sheet.title,
                row=number,
                table=str(start),
            )
        gap = False
    if columns and not data:
        yield Section(text=" | ".join(columns), sheet=sheet.title, row=start)


def tabular(rows, **location):
    header = None
    first_row = 0
    has_data = False
    for number, record in enumerate(rows, 1):
        values = [str(x) if x is not None else "" for x in record]
        if not any(v.strip() for v in values):
            continue
        line = " | ".join(values)
        if header is None:
            header = line
            first_row = number
        else:
            has_data = True
            yield Section(text=line, header=header, row=number, **location)
    if header and not has_data:
        yield Section(text=header, row=first_row, **location)


def heading_level(block):
    style = block.style
    if m := re.fullmatch(r"(?:Heading|标题)\s*([1-9])", getattr(style, "name", "") or "", re.I):
        return int(m[1])
    for node in (block._p, getattr(style, "element", None)):
        if node is not None:
            values = node.xpath("./w:pPr/w:outlineLvl/@w:val")
            if values:
                level = int(values[0])
                return level + 1 if 0 <= level < 9 else None
    return None


def binary(data, fmt, opts):
    stream = io.BytesIO(data)
    if fmt == "pdf":
        from pypdf import PdfReader

        reader = PdfReader(stream)
        if reader.is_encrypted:
            raise DocumentError("encrypted_file")
        if len(reader.pages) > opts.max_pages:
            raise DocumentError("parse_limit")
        for i, page in enumerate(reader.pages, 1):
            yield Section(text=page.extract_text() or "", page=i)
        return
    with zipfile.ZipFile(stream) as archive:
        if (
            len(archive.infolist()) > 10000
            or sum(f.file_size for f in archive.infolist()) > opts.parse_mb * 131072
        ):
            raise DocumentError("parse_limit")
    stream.seek(0)
    if fmt == "docx":
        from docx import Document
        from docx.table import Table

        stack: list[str] = []
        for i, block in enumerate(Document(stream).iter_inner_content(), 1):
            if isinstance(block, Table):
                yield from tabular(
                    ([c.text for c in r.cells] for r in block.rows),
                    heading=list(filter(None, stack)),
                    table=str(i),
                )
            elif level := heading_level(block):
                update_heading(stack, level, block.text)
            else:
                yield Section(text=block.text, heading=list(filter(None, stack)), row=i)
    elif fmt == "xlsx":
        from openpyxl import load_workbook

        book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
        try:
            if len(book.worksheets) > opts.max_pages:
                raise DocumentError("parse_limit")
            for sheet in book.worksheets:
                if sheet.sheet_state == "visible":
                    yield from spreadsheet(sheet, opts)
        finally:
            book.close()
    else:
        raise DocumentError("unsupported_format")


def bounded(sections, opts, fmt):
    result: list[Section] = []
    total = 0
    for s in sections:
        if fmt == "pdf" and re.fullmatch(
            r"(?i)\s*[-–—]?\s*(?:page|第)?\s*\d+\s*(?:页)?(?:\s*(?:/|of)\s*\d+)?\s*[-–—]?\s*", s.text
        ):
            continue
        if not s.text.strip():
            continue
        if "\x00" in s.text or "\x00" in (s.header or ""):
            raise DocumentError("invalid_text")
        total += len(s.text) + len(s.header or "") + sum(map(len, s.heading))
        if total > opts.max_chars or len(result) >= opts.max_chunks:
            raise DocumentError("parse_limit")
        result.append(s)
    if not result:
        raise DocumentError("ocr_required" if fmt == "pdf" else "empty_document")
    return result


def plain(data, fmt, opts):
    try:
        if fmt == "structured":
            sections = SECTIONS.validate_json(data)
        else:
            text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            if len(text) > opts.max_chars:
                raise DocumentError("parse_limit")
            if "\x00" in text:
                raise DocumentError("invalid_text")
            sections = markdown(text) if fmt == "md" else [Section(text=text)]
        return bounded(sections, opts, fmt)
    except ValueError:
        raise DocumentError("invalid_text") from None


async def parse(data, fmt, opts):
    if fmt in ("txt", "md", "structured"):
        return await asyncio.to_thread(plain, data, fmt, opts)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "urag.parser",
        fmt,
        opts.model_dump_json(),
        # Avoid per-core allocator arenas and numerical thread pools in this
        # single-file worker. Keep the address-space ceiling for untrusted files.
        env=dict(os.environ, MALLOC_ARENA_MAX="2", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), opts.parse_seconds)
    except TimeoutError:
        raise Error("parse_timeout", 503) from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise Error("parser_failed", 503)
    if out.startswith(b"{"):
        fault = json.loads(out)
        if fault.get("transient"):
            raise Error(fault["error"], 503)
        raise DocumentError(fault["error"])
    return SECTIONS.validate_json(out)


@dataclass(slots=True)
class Parent:
    body: str
    location: dict
    children: list[tuple[int, str]]


def windows(text, size, overlap=0):
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            lower = start + max(overlap + 1, size // 2)
            sep = max(text.rfind(ch, lower, end) for ch in "\n。！？；.!? ")
            if sep >= lower:
                end = sep + 1
        if text[start:end].strip():
            yield start, text[start:end]
        if end == len(text):
            break
        start = end - overlap


def label_row(header, body):
    def fields(line):
        if header.startswith("|") and header.endswith("|"):
            line = line.strip().removeprefix("|").removesuffix("|")
        return line.split("|")

    columns, cells = fields(header), fields(body)
    if len(columns) != len(cells) or len(cells) < 2 or not all(n.strip() for n in columns):
        return None
    text = "，".join(f"{n.strip()}：{v.strip()}" for n, v in zip(columns, cells, strict=True))
    return text if len(text) <= 448 else None


def split(sections, rule, opts):
    parents: list[Parent] = []
    count = 0
    section = 0
    previous_row = None
    for n, s in enumerate(sections):
        # Retain exact row coordinates while allowing contiguous rows in the same table.
        if not (
            s.header
            and previous_row
            and previous_row.header == s.header
            and previous_row.heading == s.heading
            and previous_row.sheet == s.sheet
            and previous_row.page == s.page
            and previous_row.row
            and s.row
            and s.row > previous_row.row
            and s.table == previous_row.table
        ):
            section = n
        previous_row = s
        header = s.header + "\n" if s.header else ""
        line = previous = 0
        for start, body in windows(s.text, rule.parent):
            context = s.model_dump(exclude={"text", "header"}, exclude_none=True)
            context.update(section=section, offset=start, end=start + len(body))
            if s.row and not header and not s.sheet:
                line += s.text.count("\n", previous, start)
                previous = start
                context["line_delta"] = line
            if header:
                context["table_header"] = s.header
            # Preserve the full header in evidence, reserve space for cells in the model input.
            prefix = header if len(header) <= 128 else header[:127] + "\n"
            size = min(rule.child, 448 - len(prefix))
            children = [
                (len(header) + pos, prefix + part)
                for pos, part in windows(body, size, min(rule.overlap, size // 2))
            ]
            # Preserve the original table in the parent. A complete row can be
            # scored in isolation if each value travels with its column name.
            if header and len(children) == 1 and start == 0 and len(body) == len(s.text):
                labelled = label_row(s.header, body)
                if labelled:
                    children = [(len(header), labelled)]
            count += len(children)
            if count > opts.max_chunks or len(header) > opts.max_chars // max(1, count):
                raise DocumentError("parse_limit")
            if children:
                if header and s.row:
                    context["rows"] = [[len(header), s.row]]
                    if (
                        parents
                        and parents[-1].location["section"] == section
                        and len(parents[-1].body) + 1 + len(body) <= rule.parent
                    ):
                        target = parents[-1]
                        base = len(target.body) + 1
                        target.body += "\n" + body
                        target.children.extend(
                            (base + pos - len(header), part) for pos, part in children
                        )
                        target.location["rows"].append([base, s.row])
                        target.location["end"] = start + len(body)
                        continue
                parents.append(Parent(header + body, context, children))
    if not parents:
        raise DocumentError("empty_document")
    return parents


if __name__ == "__main__":
    fmt, opts = sys.argv[1], Options.model_validate_json(sys.argv[2])
    try:
        if sys.platform.startswith("linux"):
            import resource

            cap = opts.parse_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        data = sys.stdin.buffer.read(opts.max_bytes + 1)
        sys.stdout.buffer.write(SECTIONS.dump_json(bounded(binary(data, fmt, opts), opts, fmt)))
    except Exception as exc:
        error = (
            exc.code
            if isinstance(exc, Error)
            else "parse_limit"
            if isinstance(exc, MemoryError)
            else "invalid_file"
        )
        transient = isinstance(exc, (MemoryError, ImportError, OSError)) and not isinstance(
            exc, zipfile.BadZipFile
        )
        print(json.dumps({"error": "parser_failed" if transient else error, "transient": transient}))
