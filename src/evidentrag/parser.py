"""File adapters run in a separate process with a memory and wall-time budget."""

import asyncio
import io
import json
import re
import sys
import zipfile
from dataclasses import dataclass

from pydantic import TypeAdapter

from .types import Error, Options, Section

SECTIONS = TypeAdapter(list[Section])
HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*\|[| :\-]+$")
TERM = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]+|[a-z0-9]+(?:[._/\-][a-z0-9]+)*")


def identifiers(text):
    """Explicit alphanumeric codes like XQ-704 have stricter semantics than prose."""
    return [
        "id" + "".join(re.split(r"[._/\-]", word))[:128]
        for word in TERM.findall(text.lower())
        if re.fullmatch(r"[a-z][a-z0-9]*(?:[-_][a-z0-9]+)+", word) and any(c.isdigit() for c in word)
    ]


def tokens(text):
    # Pass the same alphanumeric lexemes to PostgreSQL's simple dictionary on both paths.
    out = []
    for token in TERM.findall(text.lower()):
        if ord(token[0]) > 127:
            if len(token) == 1:
                out.append(token)
            out.extend(token[i : i + 2] for i in range(len(token) - 1))
        else:
            parts = re.split(r"[._/\-]", token)
            if len(parts) > 1:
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
    while i < len(lines):
        line = lines[i]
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
                i += 2
                while i < len(lines) and "|" in lines[i]:
                    yield Section(
                        text=lines[i], heading=list(filter(None, stack)), header=line, row=i + 1
                    )
                    i += 1
            start = i + 1
        else:
            body.append(line)
            i += 1
    if body:
        yield Section(text="\n".join(body), heading=list(filter(None, stack)), row=start)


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


def binary(data, fmt, opts):
    stream = io.BytesIO(data)
    if fmt == "pdf":
        from pypdf import PdfReader

        reader = PdfReader(stream)
        if reader.is_encrypted:
            raise Error("encrypted_file")
        if len(reader.pages) > opts.max_pages:
            raise Error("parse_limit")
        for i, page in enumerate(reader.pages, 1):
            yield Section(text=page.extract_text() or "", page=i)
        return
    with zipfile.ZipFile(stream) as archive:
        if (
            len(archive.infolist()) > 10000
            or sum(f.file_size for f in archive.infolist()) > opts.parse_mb * 131072
        ):
            raise Error("parse_limit")
    stream.seek(0)
    if fmt == "docx":
        from docx import Document
        from docx.table import Table

        stack: list[str] = []
        for i, block in enumerate(Document(stream).iter_inner_content(), 1):
            if isinstance(block, Table):
                yield from tabular(
                    ([c.text for c in r.cells] for r in block.rows), heading=list(filter(None, stack))
                )
            elif h := re.fullmatch(r"Heading ([1-9])", getattr(block.style, "name", "") or ""):
                update_heading(stack, int(h[1]), block.text)
            else:
                yield Section(text=block.text, heading=list(filter(None, stack)), row=i)
    elif fmt == "xlsx":
        from openpyxl import load_workbook

        book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
        try:
            if len(book.worksheets) > opts.max_pages:
                raise Error("parse_limit")
            for sheet in book.worksheets:
                if sheet.sheet_state == "visible":
                    yield from tabular(sheet.values, sheet=sheet.title)
        finally:
            book.close()
    else:
        raise Error("unsupported_format")


def bounded(sections, opts, fmt):
    result: list[Section] = []
    total = 0
    for s in sections:
        if not s.text.strip():
            continue
        if "\x00" in s.text or "\x00" in (s.header or ""):
            raise Error("invalid_text")
        total += len(s.text) + len(s.header or "") + sum(map(len, s.heading))
        if total > opts.max_chars or len(result) >= opts.max_chunks:
            raise Error("parse_limit")
        result.append(s)
    if not result:
        raise Error("ocr_required" if fmt == "pdf" else "empty_document")
    return result


def plain(data, fmt, opts):
    try:
        if fmt == "structured":
            sections = SECTIONS.validate_json(data)
        else:
            text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            if len(text) > opts.max_chars:
                raise Error("parse_limit")
            if "\x00" in text:
                raise Error("invalid_text")
            sections = markdown(text) if fmt == "md" else [Section(text=text)]
        return bounded(sections, opts, fmt)
    except ValueError:
        raise Error("invalid_text") from None


async def parse(data, fmt, opts):
    if fmt in ("txt", "md", "structured"):
        return await asyncio.to_thread(plain, data, fmt, opts)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "evidentrag.parser",
        fmt,
        opts.model_dump_json(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), opts.parse_seconds)
    except TimeoutError:
        raise Error("parse_timeout") from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise Error("parse_limit" if proc.returncode < 0 else "invalid_file")
    if out.startswith(b"{"):
        raise Error(json.loads(out)["error"])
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


def split(sections, rule, opts):
    parents, count = [], 0
    for n, s in enumerate(sections):
        header = s.header + "\n" if s.header else ""
        line = previous = 0
        for start, body in windows(s.text, rule.parent):
            context = s.model_dump(exclude={"text", "header"}, exclude_none=True)
            context.update(section=n, offset=start, end=start + len(body))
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
            count += len(children)
            if count > opts.max_chunks or len(header) > opts.max_chars // max(1, count):
                raise Error("parse_limit")
            if children:
                parents.append(Parent(header + body, context, children))
    if not parents:
        raise Error("empty_document")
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
        print(json.dumps({"error": error}))
