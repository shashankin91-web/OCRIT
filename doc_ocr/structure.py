"""Building pages: numbered lines + blocks. Also turns OCR / vision-model Markdown into blocks."""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser

from doc_ocr.schemas import Block, BlockType, Line, Page

_WS = re.compile(r"[ \t ]+")


def clean(text: str) -> str:
    return _WS.sub(" ", (text or "").replace("\r", "")).strip()


class PageBuilder:
    def __init__(self, number: int, label: str = "", width: float | None = None, height: float | None = None,
                 unit: str | None = None, source: str = "text"):
        self.page = Page(number=number, label=label or f"Page {number}", width=width, height=height,
                         unit=unit, source=source)

    @property
    def next_line(self) -> int:
        return len(self.page.lines) + 1

    def add(self, type_: BlockType, texts: list[str], bboxes: list[list[float] | None] | None = None,
            level: int = 0) -> None:
        items = [(clean(t), bboxes[i] if bboxes else None) for i, t in enumerate(texts)]
        items = [(t, b) for t, b in items if t]
        if not items:
            return
        start = self.next_line
        for t, b in items:
            self.page.lines.append(Line(n=self.next_line, text=t, bbox=b))
        self.page.blocks.append(Block(type=type_, line_start=start, line_end=self.next_line - 1, level=level))

    def add_table(self, rows: list[list[str]], header_row: bool = True,
                  bboxes: list[list[float] | None] | None = None) -> None:
        rows = [[clean(c) for c in r] for r in rows]
        keep = [i for i, r in enumerate(rows) if any(r)]
        rows = [rows[i] for i in keep]
        if not rows:
            return
        width = max(len(r) for r in rows)
        rows = [r + [""] * (width - len(r)) for r in rows]
        start = self.next_line
        for j, r in enumerate(rows):
            b = bboxes[keep[j]] if bboxes else None
            self.page.lines.append(Line(n=self.next_line, text=" | ".join(c or "-" for c in r), bbox=b))
        self.page.blocks.append(Block(type="table", line_start=start, line_end=self.next_line - 1,
                                      rows=rows, header_row=header_row))

    def build(self) -> Page:
        if not self.page.lines and self.page.status == "ok":
            self.page.status = "empty"
        return self.page


# ---------------------------------------------------------------------- Markdown (OCR output) -> blocks

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST = re.compile(r"^(\s*)([-*+•▪●◦]|\(?\d{1,3}[.)]|\(?[a-zA-Z][.)])\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_EMPH = re.compile(r"(\*\*|__)(.+?)\1")
_FENCE = re.compile(r"^```[\w-]*\s*$")


def _plain(s: str) -> str:
    s = _IMAGE.sub("", s)
    s = _EMPH.sub(r"\2", s)
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = re.sub(r"</?(b|i|u|strong|em|sup|sub|span|div|p)\b[^>]*>", "", s, flags=re.I)
    return html.unescape(s)


def _split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [_plain(c.strip()) for c in re.split(r"(?<!\\)\|", s)]


def _is_table_line(line: str) -> bool:
    s = line.strip()
    return (s.startswith("|") and s.count("|") >= 2) or s.count(" | ") >= 2


class _HTMLTables(HTMLParser):
    """Minimal <table> reader for OCR models that emit HTML tables."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._header = False
        self.headers: list[bool] = []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables.append([])
            self.headers.append(False)
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell = []
            if tag == "th" and self.tables and not self.tables[-1]:
                self.headers[-1] = True
            span = dict(attrs).get("colspan")
            self._span = int(span) if span and span.isdigit() else 1
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(clean("".join(self._cell)))
            self._row.extend([""] * (getattr(self, "_span", 1) - 1))
            self._cell = None
        elif tag == "tr" and self._row is not None and self.tables:
            self.tables[-1].append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def markdown_into(builder: PageBuilder, text: str) -> None:
    """Append OCR Markdown (headings, lists, pipe tables, HTML tables, paragraphs) to a page."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    i, para = 0, []

    def flush():
        nonlocal para
        if para:
            builder.add("paragraph", [_plain(p) for p in para])
            para = []

    while i < len(lines):
        raw = lines[i]
        s = raw.strip()
        if not s or _FENCE.match(s):
            flush()
            i += 1
            continue
        if s.lower().startswith("<table"):
            flush()
            chunk = [raw]
            while "</table>" not in lines[i].lower() and i + 1 < len(lines):
                i += 1
                chunk.append(lines[i])
            parser = _HTMLTables()
            parser.feed("\n".join(chunk))
            for t, hdr in zip(parser.tables, parser.headers):
                builder.add_table(t, header_row=hdr or True)
            i += 1
            continue
        if _is_table_line(s):
            flush()
            rows, header = [], False
            while i < len(lines) and lines[i].strip() and (_is_table_line(lines[i]) or _TABLE_SEP.match(lines[i])):
                if _TABLE_SEP.match(lines[i]):
                    header = header or len(rows) == 1
                else:
                    rows.append(_split_row(lines[i]))
                i += 1
            builder.add_table(rows, header_row=header)
            continue
        m = _HEADING.match(s)
        if m:
            flush()
            builder.add("heading", [_plain(m.group(2))], level=len(m.group(1)))
            i += 1
            continue
        m = _LIST.match(raw)
        if m and len(m.group(3).strip()) > 0:
            flush()
            marker = m.group(2)
            item = m.group(3) if marker in "-*+•▪●◦" else f"{marker} {m.group(3)}"
            builder.add("list_item", [_plain(item)], level=min(len(m.group(1).expandtabs(4)) // 2, 6))
            i += 1
            continue
        para.append(s)
        i += 1
    flush()
