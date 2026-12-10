"""One request: parse (always) -> render all formats -> answer questions (only if the prompt asks any)."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from doc_ocr.config import Settings
from doc_ocr.ingest import Loaded
from doc_ocr.llm import ChatClient
from doc_ocr.ocr.engines import OcrReader
from doc_ocr.parse import parse_document
from doc_ocr.qa import answer_questions, split_questions
from doc_ocr.render import render_all

ProgressFn = Callable[[str, str], None]


async def run(src: Loaded, output_format: str, prompt: str, settings: Settings, ocr: OcrReader,
              qa_client: ChatClient, job_dir: Path, progress: ProgressFn) -> dict[str, Any]:
    t0 = time.perf_counter()
    loop = asyncio.get_running_loop()

    def parse_progress(done: int, total: int) -> None:
        loop.call_soon_threadsafe(progress, "parse", f"{done}/{total}")

    # The prompt is split into questions while the document is being parsed.
    intent_task = asyncio.create_task(split_questions(qa_client, prompt, settings.qa_max_questions))
    progress("parse", "reading the document")
    doc = await asyncio.to_thread(parse_document, src, settings, ocr, parse_progress)

    progress("render", "writing md / html / txt / json")
    outputs = render_all(doc)
    for fmt, content in outputs.items():
        (job_dir / f"document.{fmt}").write_text(content, encoding="utf-8")

    questions, intent_warning = await intent_task
    warnings = list(doc.warnings)
    if intent_warning:
        warnings.append(intent_warning)
    answers = []
    if questions:
        progress("answer", f"answering {len(questions)} question(s)")
        answers = await answer_questions(doc, questions, qa_client, settings)

    stats = dict(doc.stats)
    stats["total_seconds"] = round(time.perf_counter() - t0, 2)
    return {
        "file_name": doc.file_name,
        "doc_type": doc.doc_type,
        "page_count": doc.page_count,
        "output_format": output_format,
        "prompt": prompt,
        "mode": "ocr_and_answer" if questions else "ocr_only",
        "answers": [a.model_dump() for a in answers],
        "document": {"format": output_format, "content": outputs[output_format]},
        "pages": [{"page": p.number, "label": p.label, "status": p.status, "source": p.source,
                   "lines": len(p.lines), "note": p.note} for p in doc.pages],
        "warnings": warnings,
        "stats": stats,
    }

