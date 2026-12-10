"""Demo stand-in for the two vLLM models, for trying the dashboard without a GPU server.

- OCR model: cannot really read pictures. It returns a fixed sample (an invoice) headed
  "DEMO OCR" so nobody mistakes it for the real text. Digital PDFs, DOCX, PPTX, XLSX and CSV
  do not use OCR, so their text is the real text of the uploaded file.
- Q&A model: answers from the document it is given with a simple keyword match, and cites the
  best matching line. Questions with no matching line (or general-knowledge questions) get
  "not found". It is far weaker than Qwen; it is only for checking the flow and the UI.

Run: tests/run_demo.py (starts this on port 8997 and the service on 8100).
"""
from __future__ import annotations

import asyncio
import json
import re

from fastapi import FastAPI, Request

app = FastAPI()

OCR_SAMPLE = """# DEMO OCR - fake model, not the text of your image
## TAX INVOICE
Northwind Office Supplies Pvt Ltd
Invoice No: INV-2026-0412
Invoice Date: 14-11-2026
Due Date: 14-12-2026
Bill To: Contoso Traders, Pune

| Item | Qty | Rate | Amount |
|---|---|---|---|
| A4 paper (500 sheets) | 20 | 310.00 | 6,200.00 |
| Toner cartridge | 2 | 2,450.00 | 4,900.00 |

Subtotal: 11,100.00
GST 18%: 1,998.00
Total Amount: 13,098.00
Payment terms: 30 days"""

_STOP = set("""a an the of to in on for and or is are was were be been what which who whom whose when where why how
does do did this that these those it its from by with as at please tell me give find show list document
file page pdf image ocr there any all much many value number""".split())


def reply(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


def words(text: str) -> list[str]:
    return [w for w in re.findall(r"\w+", text.lower()) if w not in _STOP and len(w) > 1]


@app.get("/v1/models")
def models():
    return {"data": [{"id": "demo-ocr"}, {"id": "demo-qa"}]}


@app.post("/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    msgs = body["messages"]
    system = msgs[0]["content"] if msgs[0]["role"] == "system" else ""
    user = msgs[-1]["content"]
    if isinstance(user, list):  # a picture: the OCR model
        await asyncio.sleep(0.6)
        return reply(OCR_SAMPLE)

    if system.startswith("You read a user's request"):  # split the prompt into questions
        await asyncio.sleep(0.2)
        text = user.split("Request:", 1)[-1].strip()
        parts = [p.strip(" ,.") for p in re.split(r"\?|;|\band\b|\n", text) if p.strip(" ,.")]
        qs = []
        for p in parts:
            w = words(p)
            if w and not re.fullmatch(r"(?i)\s*(please\s+)?(ocr|parse|extract|read|convert)\b.*", p) or \
                    re.search(r"(?i)summar", p):
                qs.append({"question": p[0].upper() + p[1:] + ("" if p.endswith("?") else "?"), "search_terms": w[:8]})
        return reply(json.dumps({"questions": qs}))

    if system.startswith("You answer a question"):  # answer from the given document lines
        await asyncio.sleep(0.5)
        q = user.rsplit("Question:", 1)[-1]
        lines = [(int(p), int(n), t) for p, n, t in re.findall(r"\[p(\d+) L(\d+)\] (.*)", user)]
        if re.search(r"(?i)summar", q) and lines:
            top = [x for x in lines if len(x[2]) > 20][:3] or lines[:3]
            return reply(json.dumps({"found": True, "answer": " ".join(t for _, _, t in top),
                                     "citations": [{"page": p, "line_start": n, "line_end": n, "quote": t}
                                                   for p, n, t in top]}))
        want = set(words(q))
        best, score = None, 0
        for p, n, t in lines:
            s = len(want & set(words(t)))
            if s > score:
                best, score = (p, n, t), s
        if not best:
            return reply(json.dumps({"found": False, "answer": "Not found in the document.", "citations": []}))
        p, n, t = best
        answer = t.split(":", 1)[1].strip() if ":" in t and t.split(":", 1)[1].strip() else t.strip("|# ").strip()
        return reply(json.dumps({"found": True, "answer": answer,
                                 "citations": [{"page": p, "line_start": n, "line_end": n, "quote": t}]}))

    return reply("")
