"""Any supported input -> ParsedDocument."""
from __future__ import annotations

import time

from doc_ocr.config import Settings
from doc_ocr.ingest import Loaded
from doc_ocr.ocr.engines import OcrReader
from doc_ocr.ocr.runner import Progress
from doc_ocr.parsers.image import parse_image
from doc_ocr.parsers.office import parse_office
from doc_ocr.parsers.pdf import parse_pdf
from doc_ocr.schemas import ParsedDocument


def parse_document(src: Loaded, settings: Settings, ocr: OcrReader,
                   progress: Progress | None = None) -> ParsedDocument:
    t0 = time.perf_counter()
    stats: dict = {"ocr_engines": ocr.names}
    if src.kind == "pdf":
        pages, warnings = parse_pdf(src.data, settings, ocr, progress, stats)
    elif src.kind == "image":
        pages, warnings = parse_image(src.data, src.doc_type, settings, ocr, progress, stats)
    else:
        pages, warnings = parse_office(src.data, src.kind, settings, ocr, progress, stats)
    stats.update({
        "parse_seconds": round(time.perf_counter() - t0, 2),
        "pages_ocr": sum(1 for p in pages if p.status == "ocr"),
        "pages_failed": sum(1 for p in pages if p.status == "failed"),
        "pages_empty": sum(1 for p in pages if p.status == "empty"),
        "lines": sum(len(p.lines) for p in pages),
        "characters": sum(len(l.text) for p in pages for l in p.lines),
    })
    return ParsedDocument(file_name=src.file_name, doc_type=src.doc_type, page_count=len(pages), pages=pages,
                          warnings=list(src.warnings) + warnings, stats=stats)
