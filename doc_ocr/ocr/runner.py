"""Runs OCR for many page images in parallel and turns results into page lines / blocks."""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

from doc_ocr.ocr.engines import OcrReader, OcrResult
from doc_ocr.structure import PageBuilder, markdown_into

Progress = Callable[[int, int], None]


def run_ocr(ocr: OcrReader, items: Iterable[tuple[int, Callable[[], Image.Image]]], total: int,
            concurrency: int, progress: Progress | None = None) -> dict[int, OcrResult]:
    """items: (id, image factory). Factories run in the calling thread; at most 2 x concurrency
    images are held in memory at once."""
    out: dict[int, OcrResult] = {}
    slots = threading.BoundedSemaphore(max(2, concurrency * 2))
    done = [0]
    lock = threading.Lock()

    def work(page: int, img: Image.Image, hires) -> None:
        try:
            res = ocr.read(img, page, hires)
        except Exception as exc:  # noqa: BLE001
            res = OcrResult(error=f"{type(exc).__name__}: {exc}"[:300])
        finally:
            slots.release()
        with lock:
            out[page] = res
            done[0] += 1
            n = done[0]
        if progress:
            progress(n, total)

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futures = []
        for page, factory in items:
            slots.acquire()
            try:
                made = factory()
            except Exception as exc:  # noqa: BLE001
                slots.release()
                with lock:
                    out[page] = OcrResult(error=f"could not render page image: {exc}"[:300])
                continue
            # a factory returns the image, or (image, callable giving a higher-resolution image)
            img, hires = made if isinstance(made, tuple) else (made, None)
            futures.append(pool.submit(work, page, img, hires))
        for f in futures:
            f.result()
    return out


def apply_ocr(builder: PageBuilder, res: OcrResult, bbox: list[float] | None = None) -> None:
    """Put an OCR result (Markdown) on a page. bbox: area the text came from (a picture), given to every line."""
    if not res.text.strip():
        return
    start = builder.next_line
    markdown_into(builder, res.text)
    if bbox:
        for line in builder.page.lines[start - 1:]:
            line.bbox = list(bbox)
