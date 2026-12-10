"""Images (PNG, JPEG, TIFF incl. multi-page, BMP, GIF, WebP, HEIC/AVIF, JPEG 2000): every page is OCR'd."""
from __future__ import annotations

import io

from PIL import Image, ImageOps

from doc_ocr.config import Settings
from doc_ocr.ingest import InputError
from doc_ocr.ocr.engines import OcrReader
from doc_ocr.ocr.runner import Progress, apply_ocr, run_ocr
from doc_ocr.schemas import Page
from doc_ocr.structure import PageBuilder

try:  # HEIC / AVIF support
    import pillow_heif

    pillow_heif.register_heif_opener()
    if hasattr(pillow_heif, "register_avif_opener"):
        pillow_heif.register_avif_opener()
except Exception:  # noqa: BLE001
    pass

Image.MAX_IMAGE_PIXELS = 300_000_000  # large scans / posters are legitimate input


def open_image(data: bytes) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
        return img
    except Exception as exc:  # noqa: BLE001
        raise InputError(f"cannot open the image: {exc}") from exc


def frame(img: Image.Image, index: int) -> Image.Image:
    """One frame, upright (EXIF orientation applied), RGB."""
    if getattr(img, "n_frames", 1) > 1:
        img.seek(index)
    out = ImageOps.exif_transpose(img.copy())
    if out.mode in ("RGBA", "LA", "P"):
        out = out.convert("RGBA")
        bg = Image.new("RGB", out.size, (255, 255, 255))
        bg.paste(out, mask=out.split()[-1])
        return bg
    return out.convert("RGB")


def frame_count(img: Image.Image, doc_type: str) -> int:
    # Animated GIF / WebP frames are animation, not pages: read the first one only.
    return getattr(img, "n_frames", 1) if doc_type == "tiff" else 1


def parse_image(data: bytes, doc_type: str, settings: Settings, ocr: OcrReader,
                progress: Progress | None = None, stats: dict | None = None) -> tuple[list[Page], list[str]]:
    img = open_image(data)
    n = frame_count(img, doc_type)
    if n > settings.max_pages:
        raise InputError(f"the image has {n} pages; the limit is {settings.max_pages} (MAX_PAGES)")
    if not ocr.available:
        raise InputError("images need OCR but no OCR model is configured (OCR_BASE_URL / OCR_MODEL)")
    warnings: list[str] = []
    sizes: dict[int, tuple[int, int]] = {}

    def factory(i: int):
        def make():
            f = frame(img, i)
            sizes[i + 1] = f.size
            return f
        return make

    results = run_ocr(ocr, ((i + 1, factory(i)) for i in range(n)), n, settings.ocr_concurrency, progress)
    pages: list[Page] = []
    for p in range(1, n + 1):
        w, h = sizes.get(p, (None, None))
        b = PageBuilder(p, label=f"Page {p}" if n > 1 else "Image", width=w, height=h, unit="px")
        res = results.get(p)
        if res and res.ok and not res.no_text:
            b.page.source = f"ocr:{res.engine}"
            apply_ocr(b, res)
            b.page.status = "ocr"
            b.page.note = res.note
        elif res and res.no_text:
            b.page.status = "empty"
            b.page.note = "no readable text in the image"
        else:
            b.page.status = "failed"
            b.page.note = f"OCR failed: {res.error if res else 'not processed'}"
            warnings.append(f"page {p}: could not be read ({b.page.note})")
        pages.append(b.build() if b.page.status != "failed" else b.page)
    if stats is not None:
        stats.update({"ocr_pages_requested": n})
    return pages, warnings
