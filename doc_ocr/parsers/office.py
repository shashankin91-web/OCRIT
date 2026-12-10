"""DOCX, PPTX, XLSX and CSV. Text and tables are read directly from the file (exact, no OCR);
pictures inside DOCX / PPTX are OCR'd and placed where they appear.

Pages: PPTX = one page per slide, XLSX = one page per sheet, CSV = one page.
DOCX has no fixed pages: page breaks saved by Word (rendered breaks) are used, else explicit page
breaks, else DOCX_LINES_PER_PAGE (when set), else the whole document is page 1.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

from doc_ocr.config import Settings
from doc_ocr.ingest import InputError
from doc_ocr.ocr.engines import OcrReader
from doc_ocr.ocr.runner import Progress, apply_ocr, run_ocr
from doc_ocr.parsers.image import frame
from doc_ocr.schemas import Page
from doc_ocr.structure import PageBuilder, clean

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


@dataclass
class PageItems:
    label: str
    items: list[tuple] = field(default_factory=list)  # ("block", type, texts, level) | ("table", rows) | ("image", key)


class _Images:
    """Collects pictures to OCR; returns a key per picture (same picture used twice is read once)."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.blobs: dict[str, bytes] = {}
        self.skipped = 0

    def add(self, blob: bytes, key: str) -> str | None:
        if not self.settings.office_ocr_images or not blob:
            return None
        if key in self.blobs:
            return key
        if len(self.blobs) >= self.settings.office_max_images:
            self.skipped += 1
            return None
        try:
            with Image.open(io.BytesIO(blob)) as im:
                if min(im.size) < self.settings.office_min_image_px:
                    return None
        except Exception:  # noqa: BLE001  (EMF/WMF vector pictures etc. cannot be OCR'd)
            return None
        self.blobs[key] = blob
        return key


# ---------------------------------------------------------------------- DOCX


def _docx_items(data: bytes, settings: Settings, images: _Images) -> list[PageItems]:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        d = docx.Document(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise InputError(f"cannot open the DOCX: {exc}") from exc
    body = d.element.body
    rendered = any(True for _ in body.iter(f"{W}lastRenderedPageBreak"))
    by_lines = settings.docx_lines_per_page > 0
    pages = [PageItems("Page 1")]
    count = [0]

    def new_page():
        pages.append(PageItems(f"Page {len(pages) + 1}"))
        count[0] = 0

    def push(item):
        if by_lines and count[0] >= settings.docx_lines_per_page:
            new_page()
        pages[-1].items.append(item)
        count[0] += len(item[2]) if item[0] == "block" else len(item[1]) if item[0] == "table" else 1

    def break_position(p_el) -> str | None:
        """'before' / 'after' this paragraph when it holds a page break, else None."""
        if by_lines:
            return None
        ppr = p_el.find(f"{W}pPr")
        if not rendered and ppr is not None and ppr.find(f"{W}pageBreakBefore") is not None:
            return "before"
        text_before = []
        for el in p_el.iter():
            if el.tag == f"{W}t":
                text_before.append(el.text or "")
            is_break = (el.tag == f"{W}lastRenderedPageBreak") if rendered else (
                el.tag == f"{W}br" and el.get(f"{W}type") == "page")
            if is_break:
                return "after" if "".join(text_before).strip() else "before"
        return None

    def pictures(el) -> list[str]:
        keys = []
        for blip in el.iter(f"{A}blip"):
            rid = blip.get(f"{R}embed")
            part = d.part.related_parts.get(rid) if rid else None
            if part is not None and hasattr(part, "blob"):
                k = images.add(part.blob, f"docx:{part.partname}")
                if k:
                    keys.append(k)
        return keys

    def paragraph(p: Paragraph):
        pos = break_position(p._p)
        if pos == "before" and pages[-1].items:
            new_page()
        style = (p.style.name if p.style is not None else "").lower()
        text = clean(p.text)
        if text:
            ppr = p._p.pPr
            numbered = ppr is not None and ppr.numPr is not None
            if style.startswith("heading"):
                lvl = "".join(ch for ch in style if ch.isdigit())
                push(("block", "heading", [text], min(int(lvl or 1), 6)))
            elif style == "title":
                push(("block", "heading", [text], 1))
            elif style == "subtitle":
                push(("block", "heading", [text], 2))
            elif numbered or style.startswith("list"):
                ilvl = ppr.numPr.ilvl.val if numbered and ppr.numPr.ilvl is not None else 0
                push(("block", "list_item", [text], int(ilvl or 0)))
            elif style == "caption":
                push(("block", "caption", [text], 0))
            else:
                push(("block", "paragraph", [text], 0))
        for k in pictures(p._p):
            push(("image", k))
        for box in text_boxes(p._p):
            walk(box)
        if pos == "after":
            new_page()

    def text_boxes(p_el) -> list:
        """Text box contents anchored in this paragraph (Word stores each box twice: the modern
        version and a VML fallback - only the modern one is read; nested boxes come from the walk)."""
        out = []
        for box in p_el.iter(f"{W}txbxContent"):
            anc, skip = box.getparent(), False
            while anc is not None and anc is not p_el:
                t = anc.tag
                if t.endswith("}Fallback") or t == f"{W}txbxContent":
                    skip = True
                    break
                anc = anc.getparent()
            if not skip:
                out.append(box)
        return out

    def header_footer(kind: str) -> list[str]:
        """Distinct header / footer text of all sections (first-page and even-page variants included)."""
        seen, out = set(), []
        for sec in d.sections:
            for part in (getattr(sec, kind), getattr(sec, f"first_page_{kind}"), getattr(sec, f"even_page_{kind}")):
                try:
                    if part.is_linked_to_previous and sec is not d.sections[0]:
                        continue
                    el = part._element
                except Exception:  # noqa: BLE001
                    continue
                for t_el in el.iter(f"{W}p"):
                    text = clean("".join(x.text or "" for x in t_el.iter(f"{W}t")))
                    if text and text not in seen:
                        seen.add(text)
                        out.append(text)
        return out

    def table(t: Table):
        rows = []
        for r in t.rows:
            seen, cells = set(), []
            for c in r.cells:
                if id(c._tc) in seen:  # merged cells repeat the same cell object
                    continue
                seen.add(id(c._tc))
                cells.append(clean(c.text))
            rows.append(cells)
        if rows:
            push(("table", rows))
        for k in pictures(t._tbl):
            push(("image", k))

    def walk(parent):
        for el in parent.iterchildren():
            tag = el.tag.split("}")[-1]
            if tag == "p":
                paragraph(Paragraph(el, d))
            elif tag == "tbl":
                table(Table(el, d))
            elif tag == "sdt":  # content controls wrap ordinary paragraphs / tables
                content = el.find(f"{W}sdtContent")
                if content is not None:
                    walk(content)

    try:
        head, foot = header_footer("header"), header_footer("footer")
    except Exception:  # noqa: BLE001  (unusual section layouts must not break the body text)
        head, foot = [], []
    walk(body)
    while len(pages) > 1 and not pages[-1].items:
        pages.pop()
    # Headers / footers repeat on every printed page; they are kept once: header at the start, footer at the end.
    if head:
        pages[0].items[:0] = [("block", "paragraph", [t], 0) for t in head]
    if foot:
        pages[-1].items.extend(("block", "paragraph", [t], 0) for t in foot)
    for i, pg in enumerate(pages):
        pg.label = f"Page {i + 1}"
    return pages


# ---------------------------------------------------------------------- PPTX


def _pptx_items(data: bytes, settings: Settings, images: _Images) -> list[PageItems]:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER

    try:
        prs = Presentation(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise InputError(f"cannot open the PPTX: {exc}") from exc
    slides = list(prs.slides)
    if len(slides) > settings.max_pages:
        raise InputError(f"the presentation has {len(slides)} slides; the limit is {settings.max_pages}")

    def pos(s):
        return (s.top or 0, s.left or 0)

    def shape_items(shape, out: list[tuple]):
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            for s in sorted(shape.shapes, key=pos):
                shape_items(s, out)
            return
        if getattr(shape, "has_table", False) and shape.has_table:
            rows = [[clean(c.text) for c in r.cells] for r in shape.table.rows]
            out.append(("table", rows))
            return
        if getattr(shape, "has_chart", False) and shape.has_chart:
            ch = shape.chart
            title = ""
            try:
                if ch.has_title:
                    title = clean(ch.chart_title.text_frame.text)
            except Exception:  # noqa: BLE001
                pass
            out.append(("block", "caption", [f"Chart: {title}" if title else "Chart"], 0))
            try:
                plot = ch.plots[0]
                cats = [str(c) for c in plot.categories]
                series = list(plot.series)
                rows = [["Category"] + [clean(s.name or "") for s in series]]
                for i, c in enumerate(cats):
                    rows.append([c] + [_fmt(s.values[i]) if i < len(s.values) else "" for s in series])
                out.append(("table", rows))
            except Exception:  # noqa: BLE001
                pass
            return
        if shape.shape_type == MSO_SHAPE_TYPE.PICTURE or hasattr(shape, "image"):
            try:
                k = images.add(shape.image.blob, f"pptx:{shape.image.sha1}")
                if k:
                    out.append(("image", k))
            except Exception:  # noqa: BLE001
                pass
        if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
            ph = None
            if shape.is_placeholder:
                try:
                    ph = shape.placeholder_format.type
                except Exception:  # noqa: BLE001
                    ph = None
            paras = [(clean(p.text), p.level) for p in shape.text_frame.paragraphs]
            paras = [(t, l) for t, l in paras if t]
            if not paras:
                return
            if ph in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE):
                out.append(("block", "heading", [" ".join(t for t, _ in paras)], 1))
            elif ph == PP_PLACEHOLDER.SUBTITLE:
                out.append(("block", "heading", [" ".join(t for t, _ in paras)], 2))
            elif ph in (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT) or any(l > 0 for _, l in paras):
                for t, l in paras:
                    out.append(("block", "list_item", [t], l))
            else:
                out.append(("block", "paragraph", [t for t, _ in paras], 0))

    pages = []
    for i, slide in enumerate(slides, 1):
        pg = PageItems(f"Slide {i}")
        shapes = sorted(slide.shapes, key=pos)
        # title first even when it is not the top-most shape
        shapes.sort(key=lambda s: 0 if s.is_placeholder and _is_title(s) else 1)
        for s in shapes:
            shape_items(s, pg.items)
        if slide.has_notes_slide:
            notes = [clean(p.text) for p in slide.notes_slide.notes_text_frame.paragraphs] \
                if slide.notes_slide.notes_text_frame is not None else []
            notes = [n for n in notes if n]
            if notes:
                pg.items.append(("block", "notes", notes, 0))
        pages.append(pg)
    return pages


def _is_title(shape) -> bool:
    from pptx.enum.shapes import PP_PLACEHOLDER
    try:
        return shape.placeholder_format.type in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE)
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------- XLSX / CSV


def _fmt(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v)
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d") if (v.hour, v.minute, v.second) == (0, 0, 0) else v.isoformat(sep=" ")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    return str(v)


def _trim(rows: list[list[str]]) -> list[list[str]]:
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return rows
    width = max((max((i + 1 for i, c in enumerate(r) if c.strip()), default=0) for r in rows), default=0)
    return [r[:width] for r in rows]


def _has_formulas(data: bytes) -> bool:
    import zipfile
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        return any(n.startswith("xl/worksheets/") and b"<f" in z.read(n) for n in z.namelist() if n.endswith(".xml"))
    except Exception:  # noqa: BLE001
        return False


def _xlsx_items(data: bytes) -> list[PageItems]:
    import openpyxl

    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise InputError(f"cannot open the XLSX: {exc}") from exc
    # Files written by scripts / converters often have formulas with no saved result (data_only gives None).
    # Those cells show the formula text instead of an empty cell.
    fwb = None
    if _has_formulas(data):
        try:
            fwb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False)
        except Exception:  # noqa: BLE001
            fwb = None
    pages = []
    try:
        for si, ws in enumerate(wb.worksheets):
            values = [list(r) for r in ws.iter_rows(values_only=True)]
            if fwb is not None and any(v is None for r in values for v in r):
                for ri, fr in enumerate(fwb.worksheets[si].iter_rows(values_only=True)):
                    if ri >= len(values):
                        break
                    for ci, f in enumerate(fr):
                        if ci < len(values[ri]) and values[ri][ci] is None and isinstance(f, str) and f.startswith("="):
                            values[ri][ci] = f
            rows = _trim([[_fmt(v) for v in r] for r in values])
            pg = PageItems(f"Sheet: {ws.title}")
            if rows:
                pg.items.append(("table", rows))
            pages.append(pg)
    finally:
        wb.close()
        if fwb is not None:
            fwb.close()
    return pages


def _csv_items(data: bytes) -> list[PageItems]:
    import sys
    from doc_ocr.ingest import decode_text
    text = decode_text(data)
    csv.field_size_limit(min(sys.maxsize, 2 ** 31 - 1))
    try:
        dialect = csv.Sniffer().sniff(text[:20000], delimiters=",;\t|")
        delim = dialect.delimiter
    except csv.Error:
        delim = ","
    try:
        rows = _trim([[c for c in r] for r in csv.reader(io.StringIO(text, newline=""), delimiter=delim)])
    except csv.Error as exc:
        raise InputError(f"cannot read the CSV: {exc}") from exc
    pg = PageItems("Sheet 1")
    if rows:
        pg.items.append(("table", rows))
    return [pg]


# ---------------------------------------------------------------------- common


def parse_office(data: bytes, kind: str, settings: Settings, ocr: OcrReader, progress: Progress | None = None,
                 stats: dict | None = None) -> tuple[list[Page], list[str]]:
    images = _Images(settings)
    if kind == "docx":
        page_items = _docx_items(data, settings, images)
    elif kind == "pptx":
        page_items = _pptx_items(data, settings, images)
    elif kind == "xlsx":
        page_items = _xlsx_items(data)
    elif kind == "csv":
        page_items = _csv_items(data)
    else:
        raise InputError(f"unsupported office type {kind}")

    warnings: list[str] = []
    if images.skipped:
        warnings.append(f"{images.skipped} picture(s) not OCR'd (OFFICE_MAX_IMAGES={settings.office_max_images})")
    results = {}
    keys = list(images.blobs)
    if keys and ocr.available:
        idx = {k: i + 1 for i, k in enumerate(keys)}

        def factory(k):
            return lambda: frame(Image.open(io.BytesIO(images.blobs[k])), 0)

        by_num = run_ocr(ocr, ((idx[k], factory(k)) for k in keys), len(keys), settings.ocr_concurrency, progress)
        results = {k: by_num.get(idx[k]) for k in keys}
    elif keys:
        warnings.append(f"{len(keys)} picture(s) not OCR'd: no OCR model configured")
    if stats is not None:
        stats.update({"pictures_ocr": len(keys)})

    pages: list[Page] = []
    for n, pg in enumerate(page_items, 1):
        b = PageBuilder(n, label=pg.label, source="native")
        for it in pg.items:
            if it[0] == "block":
                b.add(it[1], it[2], level=it[3])
            elif it[0] == "table":
                b.add_table(it[1], header_row=True)
            elif it[0] == "image":
                res = results.get(it[1])
                if res is None:
                    continue
                if res.ok and not res.no_text:
                    start = b.next_line
                    apply_ocr(b, res)
                    if b.next_line > start:  # mark picture text so outputs can show it as such
                        for blk in b.page.blocks:
                            if blk.line_start >= start and blk.type == "paragraph":
                                blk.type = "image_text"
                elif res.error:
                    warnings.append(f"{pg.label}: a picture could not be OCR'd ({res.error[:120]})")
        pages.append(b.build())
    return pages, warnings
