"""PDF: digital text with line positions (PyMuPDF); scanned / image / garbled pages go to OCR."""
from __future__ import annotations

import math
import os
import re
import tempfile
import threading
import unicodedata
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field

import pymupdf
from PIL import Image

from doc_ocr.config import Settings
from doc_ocr.ingest import InputError
from doc_ocr.ocr.engines import OcrReader, OcrResult
from doc_ocr.ocr.runner import Progress, apply_ocr, run_ocr
from doc_ocr.schemas import Page
from doc_ocr.parsers.tables import table_signal
from doc_ocr.structure import PageBuilder, clean

# ---------------------------------------------------------------------- text-layer quality
# Taken from the PDF summarizer (calibrated there on 1,829 real pages).
# garbled: Hindi/Marathi in old non-Unicode fonts extracts as Latin gibberish; broken fonts give "(cid:12)".
_GIB_TOKEN = re.compile(r"[{}\[\]~§¶©ÊËÝñ’`|>^@]|[a-z][A-Z]")
_GIB_MIN_RATIO = 0.25
_GIB_MIN_TOKENS = 40
_CID_MIN = 10
# damaged_ocr: a scan with its own (bad) OCR layer whose numbers are broken ("{5.12)", "4.066.80").
_HARM = re.compile(r"[{}]\s?\d|\d\s?[{}]|\b\d{1,3}(?:[.,]\d{2,3})*\.\d{3}\.\d{2}\b|\b\d+\.\d{2,3}\.\d{2}\b")
_LOST_OPEN = re.compile(r"^\s*\d[\d,]*\.\d{1,2}\)\s*$", re.M)
_HARM_MIN = 2
# Indian filings often draw the rupee sign with a glyph that extracts as "J", "H" or "`".
_RUPEE_GLYPH = re.compile(
    r"(?<![A-Za-z0-9])[JH`](?=\s?\d[\d,]*(?:\.\d+)?\s*(?i:lakh|lacs?|crores?|cr\b|mn\b|bn\b|million|billion|trillion))"
)
_DICT_FLAGS = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES  # text only: images are read separately
_VISIBLE = 16 | 32  # span char_flags: glyphs filled or stroked (0 = invisible, e.g. a scanner's OCR layer)
_BULLET = re.compile(r"^([•▪●◦‣∙·\-–*■□➢➤✓✔])\s+")


def _is_hidden(span: dict) -> bool:
    if span.get("alpha", 255) == 0:
        return True
    flags = span.get("char_flags")
    return flags is not None and not flags & _VISIBLE


def text_quality(text: str, cover: float) -> str:
    if text.count("(cid:") >= _CID_MIN:
        return "garbled"
    words = [t for t in text.split() if any(c.isalpha() for c in t)]
    if words:
        odd = sum(1 for t in words if _GIB_TOKEN.search(t.strip("\"'.,;:()")))
        if odd >= _GIB_MIN_TOKENS and odd / len(words) >= _GIB_MIN_RATIO:
            return "garbled"
    if len(_HARM.findall(text)) + len(_LOST_OPEN.findall(text)) >= _HARM_MIN and cover >= 0.8:
        return "damaged_ocr"
    return "ok"


def _body_size(doc: pymupdf.Document, sample: int = 40) -> float:
    sizes: Counter = Counter()
    n = len(doc)
    step = max(1, n // sample)
    for i in range(0, n, step):
        try:
            for b in doc[i].get_text("dict", flags=_DICT_FLAGS)["blocks"]:
                for l in b.get("lines", []):
                    for s in l.get("spans", []):
                        sizes[round(s.get("size", 0), 1)] += len(s.get("text", "").strip())
        except Exception:  # noqa: BLE001
            continue
    return sizes.most_common(1)[0][0] if sizes else 10.0


def _line_kind(size: float, text: str, body: float, bold_block: bool) -> tuple[str, int]:
    if _BULLET.match(text):
        return "list_item", 0
    words = len(text.split())
    # page numbers, chapter numbers, figures in large type are not headings
    if not re.search(r"[^\W\d_]", text) or words > 20 or len(text) > 160:
        return "paragraph", 0
    if body and size >= body * 1.25:
        return "heading", 1 if size >= body * 1.8 else 2 if size >= body * 1.45 else 3
    # a short block set entirely in bold at body size = sub-heading ("Account No:" style labels excluded)
    if bold_block and size >= body * 0.95 and words <= 15 and not text.rstrip().endswith((":", ".", ",", ";")):
        return "heading", 4
    return "paragraph", 0


def _is_bold(span: dict) -> bool:
    return bool(span.get("flags", 0) & 16) or "bold" in str(span.get("font", "")).lower()


def _tables(page: pymupdf.Page, page_text: str) -> list[tuple[pymupdf.Rect, list[list[str]], list[list[float]]]]:
    """PyMuPDF tables whose every cell is found in the page text (drops tables with corrupted cells)."""
    out = []
    try:
        found = page.find_tables()
    except Exception:  # noqa: BLE001
        return out
    flat = re.sub(r"\s+", "", page_text)
    for t in found.tables:
        try:
            rows = [[clean(c or "") for c in r] for r in t.extract()]
        except Exception:  # noqa: BLE001
            continue
        cells = [c for r in rows for c in r if c]
        if len(rows) < 2 or not cells:
            continue
        if sum(re.sub(r"\s+", "", c) in flat for c in cells) / len(cells) < 0.97:
            continue
        boxes = []
        for r in t.rows:
            bb = getattr(r, "bbox", None)
            boxes.append(list(bb) if bb else None)
        if len(boxes) != len(rows):
            boxes = [None] * len(rows)
        out.append((pymupdf.Rect(t.bbox), rows, boxes))
    return out


def _digital_page(d: dict, page: pymupdf.Page, number: int, body: float, detect_tables: bool, page_text: str,
                  keep_hidden: bool) -> PageBuilder:
    """Page from the PDF's own text (the dict PyMuPDF already extracted). Invisible text is left out,
    unless keep_hidden (a scan whose hidden OCR layer is kept only as a fallback)."""
    b = PageBuilder(number, width=page.rect.width, height=page.rect.height, unit="pt", source="text")
    tables = _tables(page, page_text) if detect_tables else []
    emitted: set[int] = set()

    def table_at(bbox) -> int | None:
        r = pymupdf.Rect(bbox)
        for i, (tr, _, _) in enumerate(tables):
            if abs(r & tr) >= 0.6 * max(abs(r), 1e-6):
                return i
        return None

    for blk in d["blocks"]:
        if blk.get("type") != 0:
            continue
        group: list[tuple[str, list[float]]] = []
        gkind, glevel = None, 0
        blk_spans = [s for l in blk.get("lines", []) for s in l.get("spans", []) if s.get("text", "").strip()]
        bold_block = bool(blk_spans) and len(blk.get("lines", [])) <= 2 and all(_is_bold(s) for s in blk_spans)

        def flush():
            nonlocal group
            if group:
                b.add(gkind, [t for t, _ in group], [bb for _, bb in group], level=glevel)
                group = []

        for ln in blk.get("lines", []):
            spans = [sp for sp in ln.get("spans", []) if keep_hidden or not _is_hidden(sp)]
            text = clean("".join(sp.get("text", "") for sp in spans))
            if not text:
                continue
            ti = table_at(ln["bbox"]) if tables else None
            if ti is not None:
                flush()
                if ti not in emitted:
                    emitted.add(ti)
                    _, rows, boxes = tables[ti]
                    b.add_table(rows, header_row=True, bboxes=boxes)
                continue
            text = _RUPEE_GLYPH.sub("₹", text)
            size = max((sp.get("size", 0) for sp in spans if sp.get("text", "").strip()), default=0)
            kind, level = _line_kind(size, text, body, bold_block)
            if kind == "list_item":
                text = _BULLET.sub("", text)
            if kind != gkind or kind == "list_item":
                flush()
                gkind, glevel = kind, level
            group.append((text, list(ln["bbox"])))
        flush()
    for i, (_, rows, boxes) in enumerate(tables):
        if i not in emitted:
            b.add_table(rows, header_row=True, bboxes=boxes)
    return b


# ---------------------------------------------------------------------- pass 1: digital text (per page)


@dataclass
class PageScan:
    """Result of reading one page's own text. Plain data: it crosses process boundaries."""
    number: int
    width: float
    height: float
    page: Page | None = None  # the page built from the PDF's own text (None when it has none)
    ocr_reason: str | None = None  # set = OCR the whole page
    pictures: list[dict] = field(default_factory=list)  # {"pos", "bbox", "xref", "key", "w", "h"}
    error: str | None = None
    table: bool = False  # digital page sent to OCR because it holds a table (its own text is the fallback)


def _scan_page(page: pymupdf.Page, num: int, body: float, s: Settings) -> PageScan:
    scan = PageScan(num, page.rect.width, page.rect.height)
    try:
        d = page.get_text("dict", flags=_DICT_FLAGS)
    except Exception as exc:  # noqa: BLE001
        scan.ocr_reason, scan.error = "text extraction failed", f"page {num}: text extraction failed ({exc})"
        return scan
    # One pass over the spans: the page text, and how much of it is invisible.
    lines, total, hidden = [], 0, 0
    for blk in d["blocks"]:
        for ln in blk.get("lines", []):
            lines.append("".join(sp.get("text", "") for sp in ln.get("spans", [])))
            for sp in ln.get("spans", []):
                n = len(sp.get("text", "").replace(" ", ""))
                total += n
                if _is_hidden(sp):
                    hidden += n
    text = "\n".join(lines)
    chars = len(text.strip())
    try:
        images = page.get_image_info()
    except Exception:  # noqa: BLE001
        images = []
    area = abs(page.rect) or 1.0
    cover = max((abs(pymupdf.Rect(i["bbox"]) & page.rect) / area for i in images), default=0.0)

    # Which pages the PDF's own text cannot be trusted for -> OCR the whole page (first rule that matches).
    if chars < s.pdf_min_text_chars:
        scan.ocr_reason = "no digital text"
    elif total and hidden / total >= s.pdf_hidden_text_ratio:
        scan.ocr_reason = "scanned page with a hidden OCR text layer"
    elif chars < s.pdf_scan_max_text_chars and cover >= s.pdf_scan_image_cover:
        scan.ocr_reason = "scanned page (picture with little text)"
    elif s.pdf_reread_low_quality and (q := text_quality(text, cover)) != "ok":
        scan.ocr_reason = f"unusable text layer ({q})"

    if chars >= s.pdf_min_text_chars:
        try:
            scan.page = _digital_page(d, page, num, body, s.pdf_detect_tables, text,
                                      keep_hidden=scan.ocr_reason is not None).build()
        except Exception as exc:  # noqa: BLE001
            scan.ocr_reason = scan.ocr_reason or f"text layout failed ({exc})"

    # A digital page with a table is read by the OCR model: it keeps rows and columns, the PDF's text
    # order often does not. The PDF's own text (built above) is the fallback.
    mode = (s.pdf_table_pages or "auto").strip().lower()
    if scan.page is not None and scan.ocr_reason is None and mode != "off":
        if mode == "all":
            scan.ocr_reason = "digital page read by the OCR model (PDF_TABLE_PAGES=all)"
        elif sig := table_signal(page):
            scan.ocr_reason = f"table detected ({sig})"
        scan.table = scan.ocr_reason is not None

    # Pictures on a page that keeps its digital text: candidates for OCR of the text inside them.
    if scan.page is not None and scan.ocr_reason is None and s.pdf_ocr_pictures and images:
        cands = [i for i in images if _picture_worth_reading(page.rect, i, chars, s)]
        if cands:
            try:  # ids / digests only for pages that have a candidate (costly call)
                detail = {tuple(round(v, 1) for v in i["bbox"]): i for i in page.get_image_info(hashes=True, xrefs=True)}
            except Exception:  # noqa: BLE001
                detail = {}
            for i in cands:
                full = detail.get(tuple(round(v, 1) for v in i["bbox"]), i)
                bbox = [float(v) for v in i["bbox"]]
                key = (full.get("digest") or b"").hex() or f"{num}:{bbox}"
                scan.pictures.append({"pos": _position(scan.page, bbox), "bbox": bbox, "xref": int(full.get("xref") or 0),
                                      "key": key, "w": i.get("width"), "h": i.get("height")})
    return scan


def _position(page: Page, bbox: list[float]) -> int:
    """Number of lines (reading order) that come before a picture: the last line ending above its top."""
    top = bbox[1]
    pos = 0
    for line in page.lines:
        if line.bbox and line.bbox[3] <= top + 2:
            pos = line.n
    return pos


def _picture_worth_reading(rect: pymupdf.Rect, info: dict, page_chars: int, s: Settings) -> bool:
    """Big enough to hold readable text, and not a page background behind the digital text."""
    r = pymupdf.Rect(info["bbox"]) & rect
    share = abs(r) / (abs(rect) or 1.0)
    if share < s.pdf_picture_min_area:
        return False
    if min(int(info.get("width") or 0), int(info.get("height") or 0)) < s.pdf_picture_min_px:
        return False
    if share >= 0.8 and page_chars >= s.pdf_scan_max_text_chars:
        return False  # full-page background picture behind a normal digital page
    return True


def _scan_range(path: str, start: int, end: int, body: float, s: Settings) -> list[PageScan]:
    """Worker process: pages [start, end) of the PDF at path."""
    doc = pymupdf.open(path)
    try:
        return [_scan_page(doc[i], i + 1, body, s) for i in range(start, end)]
    finally:
        doc.close()


_POOL: ProcessPoolExecutor | None = None
_POOL_LOCK = threading.Lock()


def _watch_parent(parent: int) -> None:
    """Runs in each worker: exit when the service process is gone (killed services must not leave
    orphaned workers behind)."""
    import time

    def alive() -> bool:
        if os.name == "nt":
            return _alive_nt(parent)  # (os.kill(pid, 0) would TERMINATE the process on Windows)
        try:
            os.kill(parent, 0)
            return True
        except OSError:
            return False

    def loop():
        while True:
            time.sleep(2.0)
            if not alive():
                os._exit(0)

    threading.Thread(target=loop, daemon=True).start()


def _alive_nt(pid: int) -> bool:
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000 | 0x00100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    if not h:
        return False
    try:
        return k.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT = still running
    finally:
        k.CloseHandle(h)


def _pool(workers: int) -> ProcessPoolExecutor:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = ProcessPoolExecutor(max_workers=workers, initializer=_watch_parent, initargs=(os.getpid(),))
        return _POOL


def _noop() -> int:
    return os.getpid()


def warm_pool(settings: Settings) -> None:
    """Start the worker processes at service start-up: on Windows spawning them (and importing
    PyMuPDF in each) costs seconds, which would otherwise land on the first large PDF."""
    n = _workers(settings)
    if n > 1:
        pool = _pool(n)
        for f in [pool.submit(_noop) for _ in range(n * 2)]:
            f.result()


def shutdown_pool() -> None:
    _reset_pool()


def _reset_pool() -> None:
    global _POOL
    with _POOL_LOCK:
        if _POOL is not None:
            _POOL.shutdown(wait=False, cancel_futures=True)
        _POOL = None


def _workers(s: Settings) -> int:
    return s.parse_workers if s.parse_workers > 0 else max(1, min(8, (os.cpu_count() or 2) - 1))


def _scan_all(doc: pymupdf.Document, data: bytes, body: float, s: Settings,
              progress: Progress | None) -> list[PageScan]:
    n = len(doc)
    workers = _workers(s)
    if workers > 1 and n >= s.parse_parallel_min_pages:
        fd, path = tempfile.mkstemp(suffix=".pdf")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            size = max(8, math.ceil(n / (workers * 3)))
            ranges = [(a, min(n, a + size)) for a in range(0, n, size)]
            out: list[PageScan] = []
            try:
                pool = _pool(workers)
                futs = [pool.submit(_scan_range, path, a, b, body, s) for a, b in ranges]
                for f in as_completed(futs):
                    out.extend(f.result())
                    if progress:
                        progress(len(out), n)
                return sorted(out, key=lambda x: x.number)
            except Exception:  # noqa: BLE001  (broken pool: fall back to one process)
                _reset_pool()
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
    out = []
    for i in range(n):
        out.append(_scan_page(doc[i], i + 1, body, s))
        if progress:
            progress(i + 1, n)
    return out


# ---------------------------------------------------------------------- pass 2: OCR


def _rgb(pix: pymupdf.Pixmap) -> Image.Image:
    if pix.colorspace is None or pix.colorspace.n != 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    if pix.alpha:
        pix = pymupdf.Pixmap(pix, 0)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def _with_pictures(old: Page, inserts: list[tuple[int, OcrResult, list[float]]]) -> Page:
    """Rebuild a digital page with picture text placed after the line it followed (line numbers renumbered)."""
    nb = PageBuilder(old.number, label=old.label, width=old.width, height=old.height, unit=old.unit,
                     source=old.source)
    inserts = sorted(inserts, key=lambda x: x[0])
    k = 0

    def put_pictures(upto: int):
        nonlocal k
        while k < len(inserts) and inserts[k][0] <= upto:
            _, res, bbox = inserts[k]
            first = nb.next_line
            apply_ocr(nb, res, bbox)
            for blk in nb.page.blocks:
                if blk.line_start >= first and blk.type == "paragraph":
                    blk.type = "image_text"
            k += 1

    for blk in old.blocks:
        put_pictures(blk.line_start - 1)
        lines = old.lines[blk.line_start - 1:blk.line_end]
        if blk.type == "table" and blk.rows:
            nb.add_table(blk.rows, header_row=blk.header_row, bboxes=[l.bbox for l in lines])
        else:
            nb.add(blk.type, [l.text for l in lines], [l.bbox for l in lines], level=blk.level)
    put_pictures(10 ** 9)
    page = nb.build()
    page.note = "; ".join(filter(None, [old.note, f"text read from {len(inserts)} picture(s)"]))
    return page


_WORD = re.compile(r"\w+")


def _coverage(digital: Page, ocr_text: str) -> float:
    """Share of the PDF's own words (counted with repeats) that are also in the OCR model's reading."""
    def words(t: str) -> Counter:
        return Counter(_WORD.findall(unicodedata.normalize("NFKC", t).lower()))
    want = words("\n".join(l.text for l in digital.lines))
    total = sum(want.values())
    if not total:
        return 1.0
    got = words(ocr_text)
    return sum(min(c, got[w]) for w, c in want.items()) / total


def parse_pdf(data: bytes, settings: Settings, ocr: OcrReader, progress: Progress | None = None,
              stats: dict | None = None) -> tuple[list[Page], list[str]]:
    warnings: list[str] = []
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:  # noqa: BLE001
        raise InputError(f"cannot open the PDF: {exc}") from exc
    try:
        if doc.needs_pass and not doc.authenticate(""):
            raise InputError("the PDF is password protected")
        n = len(doc)
        if n == 0:
            raise InputError("the PDF has no pages")
        if n > settings.max_pages:
            raise InputError(f"the PDF has {n} pages; the limit is {settings.max_pages} (MAX_PAGES)")
        body = _body_size(doc)
        scans = _scan_all(doc, data, body, settings, progress)
        for sc in scans:
            if sc.error:
                warnings.append(sc.error)

        pages: dict[int, Page] = {sc.number: sc.page for sc in scans if sc.page is not None}
        to_ocr = {sc.number: sc.ocr_reason for sc in scans if sc.ocr_reason}
        # Pictures repeated on many pages are logos / page decoration: skipped.
        seen_on: dict[str, set[int]] = {}
        for sc in scans:
            for pic in sc.pictures:
                seen_on.setdefault(pic["key"], set()).add(sc.number)
        page_pictures = {sc.number: [p for p in sc.pictures if len(seen_on[p["key"]]) < settings.pdf_picture_repeat_pages]
                         for sc in scans if sc.pictures}
        page_pictures = {k: v for k, v in page_pictures.items() if v}
        picture_jobs: dict[str, tuple[int, dict]] = {}
        for num, pics in page_pictures.items():
            for pic in pics:
                picture_jobs.setdefault(pic["key"], (num, pic))

        ocr_pages = sorted(to_ocr)
        if stats is not None:
            stats.update({"digital_pages": n - len(ocr_pages), "ocr_pages_requested": len(ocr_pages),
                          "pictures_ocr_requested": len(picture_jobs)})
        results: dict = {}
        pic_keys: list[str] = []
        pic_id: dict[str, int] = {}
        if (ocr_pages or picture_jobs) and not ocr.available:
            if ocr_pages:
                warnings.append(f"{len(ocr_pages)} page(s) need OCR but no OCR model is configured")
            if picture_jobs:
                warnings.append(f"{len(picture_jobs)} picture(s) on digital pages not read: no OCR model is configured")
        elif ocr_pages or picture_jobs:
            limit = settings.ocr_max_pages
            for p in ocr_pages[limit:]:
                warnings.append(f"page {p}: not OCR'd (OCR_MAX_PAGES={limit})")
            ocr_pages = ocr_pages[:limit]
            pic_keys = list(picture_jobs)[:max(0, limit - len(ocr_pages))]
            if len(pic_keys) < len(picture_jobs):
                warnings.append(f"{len(picture_jobs) - len(pic_keys)} picture(s) not OCR'd (OCR_MAX_PAGES={limit})")
            lock = threading.Lock()  # PyMuPDF is not thread-safe: every access to doc goes through this lock
            base_px = settings.ocr_max_image_px

            def render(num: int, px: int) -> Image.Image:
                with lock:
                    pg = doc[num - 1]
                    zoom = min(4.0, px / max(pg.rect.width, pg.rect.height, 1))
                    return _rgb(pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False))

            def page_factory(num: int):
                # rendered at the size the model gets; the double-resolution render only for dense pages
                return lambda: (render(num, base_px), lambda: render(num, base_px * 2))

            def picture_factory(key: str):
                num, pic = picture_jobs[key]

                def make():
                    with lock:
                        if pic["xref"]:
                            try:
                                return _rgb(pymupdf.Pixmap(doc, pic["xref"]))
                            except Exception:  # noqa: BLE001
                                pass
                        pg = doc[num - 1]
                        clip = pymupdf.Rect(pic["bbox"]) & pg.rect
                        zoom = min(4.0, 2000 / max(clip.width, clip.height, 1))
                        return _rgb(pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False))
                return make

            # Pages and pictures go through one parallel pass. Ids: pages 1..n, pictures n+1...
            pic_id = {k: n + 1 + i for i, k in enumerate(pic_keys)}
            items = [(p, page_factory(p)) for p in ocr_pages] + [(pic_id[k], picture_factory(k)) for k in pic_keys]
            results = run_ocr(ocr, iter(items), len(items), settings.ocr_concurrency,
                              (lambda d, t: progress(n + d, n + t)) if progress else None)

        for p in ocr_pages:
            sc = scans[p - 1]
            res = results.get(p)
            digital = pages.get(p)
            cover = None
            if res and res.ok and not res.no_text and sc.table and digital is not None and digital.lines:
                # Table page: the PDF's own text is exact, so it checks the model's reading.
                cover = _coverage(digital, res.text)
                if cover < settings.pdf_table_min_coverage:
                    digital.note = (f"the OCR model's reading holds only {cover:.0%} of the PDF's own text; "
                                    f"kept the PDF's own text ({to_ocr[p]})")
                    warnings.append(f"page {p}: table page kept the PDF's own text (the OCR model's reading "
                                    f"missed part of it: {cover:.0%} of the text)")
                    continue
            if res and res.ok and not res.no_text:
                nb = PageBuilder(p, width=sc.width, height=sc.height, unit="pt", source=f"ocr:{res.engine}")
                apply_ocr(nb, res)
                nb.page.status = "ocr"
                check = f"holds {cover:.0%} of the PDF's own text" if cover is not None and cover < 0.98 else None
                nb.page.note = "; ".join(filter(None, [to_ocr[p], res.note, check]))
                pages[p] = nb.build()
            elif res and res.no_text and (digital is None or not digital.lines):
                pg = Page(number=p, label=f"Page {p}", width=sc.width, height=sc.height, unit="pt",
                          source=f"ocr:{res.engine}", status="empty", note="no readable text on the page")
                pages[p] = pg
            elif res and res.no_text:
                pass  # model saw no text; the PDF's own text is kept
            else:
                err = (res.error if res else None) or ("no OCR model configured" if not ocr.available else "not processed")
                if digital is not None and digital.lines:
                    digital.note = f"OCR failed ({err}); kept the PDF's own text ({to_ocr[p]})"
                    warnings.append(f"page {p}: OCR failed, kept the PDF's own text layer")
                else:
                    pages[p] = Page(number=p, label=f"Page {p}", width=sc.width, height=sc.height, unit="pt",
                                    status="failed", note=f"OCR failed: {err}")
                    if ocr.available:
                        warnings.append(f"page {p}: could not be read ({err})")

        # Text found in pictures goes into the digital page where the picture is.
        done = set(pic_keys)
        for num, pics in page_pictures.items():
            inserts, failed = [], 0
            for pic in pics:
                if pic["key"] not in done:
                    continue
                res = results.get(pic_id[pic["key"]])
                if res and res.ok and not res.no_text and res.text.strip():
                    inserts.append((pic["pos"], res, pic["bbox"]))
                elif res and res.error:
                    failed += 1
            if failed:
                warnings.append(f"page {num}: {failed} picture(s) could not be OCR'd")
            if inserts:
                pages[num] = _with_pictures(pages[num], inserts)

        out = []
        for i in range(1, n + 1):
            out.append(pages.get(i) or Page(number=i, label=f"Page {i}", width=scans[i - 1].width,
                                            height=scans[i - 1].height, unit="pt", status="empty"))
        return out, warnings
    finally:
        doc.close()
