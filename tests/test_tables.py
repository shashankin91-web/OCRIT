"""Table-page detection (digital PDF pages with a table go to the OCR model) and its fallbacks."""
from __future__ import annotations

import pymupdf
import pytest

from doc_ocr.config import Settings
from doc_ocr.ocr.engines import OcrResult
from doc_ocr.parsers.pdf import parse_pdf
from doc_ocr.parsers.tables import table_signal

LOREM = ("The committee reviewed the quarterly results and noted that revenue grew steadily across all "
         "regions, while costs remained within the approved budget for the period under review. ")
ROWS = [("Date", "Narration", "Debit", "Credit", "Balance")] + [
    (f"0{i}-11-2026", f"UPI ref {1000 + i}", f"{i * 111}.00" if i % 2 else "", "" if i % 2 else f"{i * 222}.00",
     f"{50000 + i * 37}.00") for i in range(1, 10)]
XS = [50, 130, 300, 380, 460]


def _page(doc: pymupdf.Document, kind: str) -> None:
    p = doc.new_page()
    if kind == "column_by_column":  # generated statements: one column at a time
        for c, x in enumerate(XS):
            for r, row in enumerate(ROWS):
                if row[c]:
                    p.insert_text((x, 100 + r * 18), row[c], fontsize=10)
    elif kind == "grid":
        for r, row in enumerate([("Code", "Name", "Value"), ("X1", "Alpha", "10"), ("X2", "", "20"), ("X3", "Gamma", "30")]):
            for c, v in enumerate(row):
                rect = pymupdf.Rect(50 + c * 120, 80 + r * 24, 170 + c * 120, 104 + r * 24)
                p.draw_rect(rect, width=0.7)
                if v:
                    p.insert_text((rect.x0 + 4, rect.y0 + 16), v, fontsize=10)
    elif kind == "booktabs":
        for y in (80, 100, 200):
            p.draw_line((50, y), (450, y))
        for i, (m, a, b) in enumerate([("Metric", "FY25", "FY26"), ("Revenue", "1,200", "1,450"),
                                       ("EBITDA", "300", "380"), ("PAT", "150", "210")]):
            y = 95 + i * 22
            for x, t in zip((55, 250, 350), (m, a, b)):
                p.insert_text((x, y), t, fontsize=10)
    elif kind == "prose":
        p.insert_textbox(pymupdf.Rect(50, 50, 545, 800), LOREM * 12, fontsize=11)
    elif kind == "two_columns":
        p.insert_textbox(pymupdf.Rect(50, 50, 290, 800), LOREM * 7, fontsize=10)
        p.insert_textbox(pymupdf.Rect(305, 50, 545, 800), LOREM * 7, fontsize=10)
    elif kind == "form":
        for i, (k, v) in enumerate([("Name", "Rahul Verma"), ("Date of birth", "12-04-1990"),
                                    ("Address", "12 MG Road, Pune"), ("Phone", "98200 00000")]):
            p.insert_text((50, 80 + i * 22), k + ":", fontsize=11)
            p.insert_text((180, 80 + i * 22), v, fontsize=11)
        p.draw_line((120, 302), (300, 302))
    elif kind == "chart":
        for i in range(6):
            y = 400 - i * 50
            p.draw_line((80, y), (500, y))
            p.insert_text((50, y + 3), str(i * 20), fontsize=9)
        for i, h in enumerate([120, 200, 80, 240]):
            p.draw_rect(pymupdf.Rect(110 + i * 95, 400 - h, 160 + i * 95, 400), fill=(0.2, 0.4, 0.8))
            p.insert_text((115 + i * 95, 415), f"Q{i + 1}", fontsize=9)


@pytest.mark.parametrize("kind,is_table", [
    ("column_by_column", True), ("grid", True), ("booktabs", True),
    ("prose", False), ("two_columns", False), ("form", False), ("chart", False),
])
def test_table_signal(kind, is_table):
    doc = pymupdf.open()
    _page(doc, kind)
    assert bool(table_signal(doc[0])) is is_table


class _FakeOcr:
    available = True
    names = ["fake"]

    def __init__(self, text: str | None):
        self.text = text

    def read(self, img, page, hires=None):
        return OcrResult(error="HTTP 500") if self.text is None else OcrResult(text=self.text)


def _statement_pdf() -> bytes:
    doc = pymupdf.open()
    _page(doc, "prose")
    _page(doc, "column_by_column")
    return doc.tobytes()


GOOD = "\n".join("| " + " | ".join(r) + " |" for r in ROWS)


def test_table_page_read_by_model():
    pages, warns = parse_pdf(_statement_pdf(), Settings(), _FakeOcr(GOOD))
    assert pages[0].source == "text"
    assert pages[1].status == "ocr" and "table detected" in pages[1].note
    assert not warns


@pytest.mark.parametrize("text,why", [(None, "OCR failed"), ("| Date | Narration |", "holds only")])
def test_table_page_falls_back_to_pdf_text(text, why):
    pages, warns = parse_pdf(_statement_pdf(), Settings(), _FakeOcr(text))
    assert pages[1].source == "text" and why in pages[1].note
    assert any("page 2" in w for w in warns)
    assert any("50333.00" in l.text for l in pages[1].lines)


def test_table_pages_off():
    pages, _ = parse_pdf(_statement_pdf(), Settings(pdf_table_pages="off"), _FakeOcr(GOOD))
    assert pages[1].source == "text" and pages[1].note is None
