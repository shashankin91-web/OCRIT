"""Page image with cited lines highlighted (PDF and image inputs; lines need a position)."""
from __future__ import annotations

import io

from PIL import Image, ImageDraw

from doc_ocr.schemas import ParsedDocument

MAX_PX = 2000


def parse_line_spec(spec: str) -> set[int]:
    """'3-5,12' -> {3, 4, 5, 12}"""
    out: set[int] = set()
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            if a.strip().isdigit() and b.strip().isdigit():
                lo, hi = sorted((int(a), int(b)))
                out.update(range(lo, min(hi, lo + 2000) + 1))
        elif part.isdigit():
            out.add(int(part))
    return out


def page_image(data: bytes, kind: str, doc_type: str, doc: ParsedDocument, page_no: int,
               lines: set[int]) -> tuple[bytes, int, int]:
    """(PNG bytes, highlighted line count, cited line count). Raises ValueError for unsupported input."""
    if page_no < 1 or page_no > doc.page_count:
        raise ValueError("page out of range")
    page = doc.pages[page_no - 1]
    if kind == "pdf":
        import pymupdf
        pdf = pymupdf.open(stream=data, filetype="pdf")
        try:
            pg = pdf[page_no - 1]
            zoom = min(3.0, MAX_PX / max(pg.rect.width, pg.rect.height, 1))
            pix = pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        finally:
            pdf.close()
        sx = sy = zoom
    elif kind == "image":
        from doc_ocr.parsers.image import frame, open_image
        img = frame(open_image(data), page_no - 1)
        scale = min(1.0, MAX_PX / max(img.size))
        if scale < 1.0:
            img = img.resize((int(img.width * scale), int(img.height * scale)))
        sx = sy = scale
    else:
        raise ValueError("page images are available for PDF and image inputs only")

    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    hit = 0
    for line in page.lines:
        if line.n in lines and line.bbox:
            x0, y0, x1, y1 = line.bbox
            box = [x0 * sx - 2, y0 * sy - 2, x1 * sx + 2, y1 * sy + 2]
            draw.rectangle(box, fill=(255, 214, 0, 90), outline=(230, 120, 0, 255), width=3)
            hit += 1
    out = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue(), hit, len(lines)
