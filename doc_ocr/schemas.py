"""The one document model every input format is parsed into, plus request / answer / job models.

A document is a list of pages. Each page has numbered lines (the unit of citation: page N, line M)
and blocks (headings, paragraphs, list items, tables, image text) that group consecutive lines and
carry the structure the Markdown / HTML outputs are built from.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

BlockType = Literal["heading", "paragraph", "list_item", "table", "image_text", "notes", "caption"]


class Line(BaseModel):
    n: int  # 1-based line number within the page
    text: str
    bbox: list[float] | None = None  # [x0, y0, x1, y1] in the page's unit; None when the engine gave no position


class Block(BaseModel):
    type: BlockType
    line_start: int
    line_end: int
    level: int = 0  # heading level (1-6) or list indent level
    rows: list[list[str]] | None = None  # tables: one row per line, first row = header when header_row
    header_row: bool = False


class Page(BaseModel):
    number: int  # 1-based
    label: str = ""  # "Slide 3", "Sheet: Sales", "Page 2"
    width: float | None = None
    height: float | None = None
    unit: Literal["pt", "px"] | None = None  # bbox unit: PDF points or image pixels
    source: str = "text"  # text | ocr:<engine> | native
    status: Literal["ok", "ocr", "empty", "failed", "skipped"] = "ok"
    note: str | None = None
    lines: list[Line] = Field(default_factory=list)
    blocks: list[Block] = Field(default_factory=list)

    def text(self) -> str:
        return "\n".join(l.text for l in self.lines)


class ParsedDocument(BaseModel):
    file_name: str
    doc_type: str
    page_count: int
    pages: list[Page]
    warnings: list[str] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------- Q&A


class Citation(BaseModel):
    page: int
    line_start: int
    line_end: int
    quote: str
    bbox: list[list[float]] | None = None  # one box per cited line that has a position


class Answer(BaseModel):
    question: str
    found: bool
    answer: str
    verified: bool = False  # every citation was matched to the document text
    citations: list[Citation] = Field(default_factory=list)
    note: str | None = None


NOT_FOUND = "Not found in the document."


# ---------------------------------------------------------------------- jobs


class JobStatus(str, Enum):
    queued = "queued"
    running = "running"
    completed = "completed"
    completed_with_warnings = "completed_with_warnings"
    failed = "failed"


class JobRecord(BaseModel):
    job_id: str
    status: JobStatus
    stage: str = "queued"
    progress: str = ""
    file_name: str
    doc_type: str
    output_format: str
    prompt: str
    created_at: float
    finished_at: float | None = None
    error: str | None = None
    error_kind: str | None = None  # input (bad file -> HTTP 400) | internal (HTTP 500)


OUTPUT_FORMATS = ("md", "html", "txt", "json")
