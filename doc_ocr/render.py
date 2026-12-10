"""ParsedDocument -> .md / .html / .txt / .json"""
from __future__ import annotations

import html

from doc_ocr.schemas import Block, Page, ParsedDocument


def _lines(page: Page, b: Block) -> list[str]:
    return [l.text for l in page.lines[b.line_start - 1:b.line_end]]


def _page_gap_note(p: Page) -> str | None:
    if p.status == "failed":
        return f"[{p.label}: could not be read - {p.note or 'unknown error'}]"
    if p.status in ("empty", "skipped") and not p.lines:
        return f"[{p.label}: no readable text]"
    return None


# ---------------------------------------------------------------------- Markdown


def _md_cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def _md_table(rows: list[list[str]]) -> str:
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(_md_cell(c) for c in rows[0]) + " |", "|" + "---|" * width]
    out += ["| " + " | ".join(_md_cell(c) for c in r) + " |" for r in rows[1:]]
    return "\n".join(out)


def _md_page(p: Page) -> str:
    parts: list[str] = []
    for b in p.blocks:
        lines = _lines(p, b)
        if b.type == "heading":
            parts.append("#" * min(max(b.level, 1), 6) + " " + " ".join(lines))
        elif b.type == "list_item":
            parts.append("\n".join("  " * b.level + "- " + t for t in lines))
        elif b.type == "table" and b.rows:
            parts.append(_md_table(b.rows))
        elif b.type == "image_text":
            parts.append("> *[text in picture]*  \n" + "  \n".join("> " + t for t in lines))
        elif b.type == "notes":
            parts.append("**Notes:**  \n" + "  \n".join(lines))
        elif b.type == "caption":
            parts.append("*" + " ".join(lines) + "*")
        else:
            parts.append("  \n".join(lines))
    gap = _page_gap_note(p)
    if gap:
        parts.append(f"*{gap}*")
    # consecutive list items belong to one list: no blank line between them
    out = []
    for i, part in enumerate(parts):
        if i and p.blocks[i - 1].type == "list_item" and i < len(p.blocks) and p.blocks[i].type == "list_item":
            out[-1] += "\n" + part
        else:
            out.append(part)
    return "\n\n".join(out)


def to_markdown(doc: ParsedDocument) -> str:
    multi = len(doc.pages) > 1
    chunks = []
    for p in doc.pages:
        body = _md_page(p)
        chunks.append((f"**{p.label}**\n\n" if multi else "") + body)
    return ("\n\n---\n\n".join(chunks)).strip() + "\n"


# ---------------------------------------------------------------------- plain text


def to_text(doc: ParsedDocument) -> str:
    multi = len(doc.pages) > 1
    chunks = []
    for p in doc.pages:
        body = "\n".join(l.text for l in p.lines)
        gap = _page_gap_note(p)
        if gap:
            body = (body + "\n" if body else "") + gap
        chunks.append((f"===== {p.label} =====\n" if multi else "") + body)
    return "\n\n".join(chunks).strip() + "\n"


# ---------------------------------------------------------------------- HTML

_CSS = """
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,'Noto Sans',sans-serif;line-height:1.5;color:#1f2328;
max-width:960px;margin:24px auto;padding:0 16px;background:#fff}
.page{border:1px solid #d0d7de;border-radius:8px;padding:16px 20px;margin:0 0 20px}
.page-label{font-size:12px;color:#57606a;text-transform:uppercase;letter-spacing:.05em;margin:0 0 8px}
table{border-collapse:collapse;margin:8px 0;font-size:14px}
td,th{border:1px solid #d0d7de;padding:4px 8px;vertical-align:top;text-align:left}
th{background:#f6f8fa}
.image-text{border-left:3px solid #8c959f;padding-left:10px;color:#24292f}
.image-text::before{content:"text in picture";display:block;font-size:11px;color:#57606a}
.notes{background:#f6f8fa;padding:8px;border-radius:6px}
.gap{color:#9a6700;font-style:italic}
.show-ln .ln::before,.show-ln tr.ln td:first-child::before{content:attr(data-line) "  ";color:#8c959f;
font-size:11px;font-family:monospace}
.hl{background:#fff3b0}
#toggle{position:fixed;top:8px;right:8px;font-size:12px}
"""


def _esc(s: str) -> str:
    return html.escape(s, quote=False)


def _html_page(p: Page) -> str:
    out = []
    for b in p.blocks:
        ids = range(b.line_start, b.line_end + 1)
        lines = _lines(p, b)

        def span(n, t):
            return f'<span class="ln" id="p{p.number}-l{n}" data-line="{n}">{_esc(t)}</span>'

        if b.type == "heading":
            lvl = min(max(b.level, 1), 6)
            out.append(f"<h{lvl}>" + " ".join(span(n, t) for n, t in zip(ids, lines)) + f"</h{lvl}>")
        elif b.type == "list_item":
            out.append(f'<ul style="margin-left:{b.level * 20}px">' +
                       "".join(f"<li>{span(n, t)}</li>" for n, t in zip(ids, lines)) + "</ul>")
        elif b.type == "table" and b.rows:
            rows = []
            for i, (n, r) in enumerate(zip(ids, b.rows)):
                tag = "th" if (i == 0 and b.header_row) else "td"
                rows.append(f'<tr class="ln" id="p{p.number}-l{n}" data-line="{n}">' +
                            "".join(f"<{tag}>{_esc(c)}</{tag}>" for c in r) + "</tr>")
            out.append("<table>" + "".join(rows) + "</table>")
        else:
            cls = {"image_text": "image-text", "notes": "notes", "caption": "caption"}.get(b.type, "")
            inner = "<br>".join(span(n, t) for n, t in zip(ids, lines))
            out.append(f'<p class="{cls}">{inner}</p>' if cls else f"<p>{inner}</p>")
    gap = _page_gap_note(p)
    if gap:
        out.append(f'<p class="gap">{_esc(gap)}</p>')
    return "\n".join(out)


def to_html(doc: ParsedDocument) -> str:
    sections = "\n".join(
        f'<section class="page" id="page-{p.number}"><div class="page-label">{_esc(p.label)}</div>\n'
        f"{_html_page(p)}\n</section>" for p in doc.pages)
    return (
        "<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\">"
        f"<title>{_esc(doc.file_name)}</title><style>{_CSS}</style></head><body>\n"
        '<label id="toggle"><input type="checkbox" onchange="document.body.classList.toggle(\'show-ln\',this.checked)">'
        " line numbers</label>\n"
        f"{sections}\n</body></html>\n"
    )


def to_json(doc: ParsedDocument) -> str:
    return doc.model_dump_json(indent=2)


RENDERERS = {"md": to_markdown, "html": to_html, "txt": to_text, "json": to_json}
MEDIA = {"md": "text/markdown; charset=utf-8", "html": "text/html; charset=utf-8",
         "txt": "text/plain; charset=utf-8", "json": "application/json"}


def render_all(doc: ParsedDocument) -> dict[str, str]:
    return {fmt: fn(doc) for fmt, fn in RENDERERS.items()}
