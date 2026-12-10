"""Input checks: Base64 decoding, size limit, and file-type detection from the bytes themselves.

The caller states doc_type (the file format). The bytes decide: when the stated type and the
content disagree, the content wins and a warning is returned (a .jpg that is really a PNG still works).
"""
from __future__ import annotations

import base64
import binascii
import io
import re
import zipfile
from dataclasses import dataclass

IMAGE_TYPES = {"png", "jpg", "jpeg", "tif", "tiff", "bmp", "gif", "webp", "heic", "heif", "avif", "jp2"}
DOC_TYPES = {"pdf", "docx", "pptx", "xlsx", "csv"} | IMAGE_TYPES
LEGACY = {"doc", "ppt", "xls"}
AUTO = {"", "auto", "base64"}

_CANON = {"jpeg": "jpg", "tif": "tiff", "heif": "heic"}


class InputError(ValueError):
    """Bad request input (HTTP 400)."""


@dataclass
class Loaded:
    data: bytes
    doc_type: str  # canonical: pdf | docx | pptx | xlsx | csv | png | jpg | tiff | ...
    kind: str  # pdf | image | docx | pptx | xlsx | csv
    file_name: str
    warnings: list[str]


def kind_of(doc_type: str) -> str:
    return "image" if doc_type in IMAGE_TYPES else doc_type


def decode_base64(value: str) -> bytes:
    """Accepts plain Base64, URL-safe Base64, and data URLs (data:application/pdf;base64,....)."""
    if not isinstance(value, str) or not value.strip():
        raise InputError("the Base64 data (file_base64 / data) is empty")
    s = value.strip()
    if s.startswith("data:"):
        _, _, s = s.partition(",")
    s = re.sub(r"\s+", "", s)
    s += "=" * (-len(s) % 4)
    try:
        if "-" in s or "_" in s:
            return base64.urlsafe_b64decode(s)
        return base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InputError(f"the Base64 data is not valid Base64 ({exc}); send the whole string, unchanged") from exc


def sniff(data: bytes) -> str | None:
    """Detected format, 'legacy' for old binary Office files, or None (plain text / unknown)."""
    head = data[:64]
    if b"%PDF" in data[:1024]:
        return "pdf"
    if head.startswith(b"\x89PNG"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head.startswith(b"BM"):
        return "bmp"
    if head.startswith(b"GIF8"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return "avif"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return "heic"
    if head.startswith(b"\x00\x00\x00\x0cjP") or head.startswith(b"\xff\x4f\xff\x51"):
        return "jp2"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "legacy"
    if head.startswith(b"PK\x03\x04"):
        try:
            names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
        except zipfile.BadZipFile:
            return None
        if "word/document.xml" in names:
            return "docx"
        if "ppt/presentation.xml" in names:
            return "pptx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        return "zip"
    return None


def load(data: bytes, doc_type: str, file_name: str | None, max_mb: int) -> Loaded:
    if not data:
        raise InputError("the attachment is empty")
    if len(data) > max_mb * 1024 * 1024:
        raise InputError(f"file is {len(data) / 1048576:.1f} MB; the limit is {max_mb} MB")

    declared = (doc_type or "").strip().lower().lstrip(".")
    declared = _CANON.get(declared, declared)
    if declared in LEGACY:
        raise InputError(f"'{declared}' (old binary Office format) is not supported; save it as "
                         f"{'docx' if declared == 'doc' else 'pptx' if declared == 'ppt' else 'xlsx'} and resend")
    if declared not in AUTO and declared not in {_CANON.get(t, t) for t in DOC_TYPES}:
        raise InputError(f"unsupported doc_type '{doc_type}'. Supported: {', '.join(sorted(DOC_TYPES))}")

    warnings: list[str] = []
    detected = sniff(data)
    if detected == "legacy":
        raise InputError("old binary Office files (.doc / .ppt / .xls) are not supported; "
                         "save as .docx / .pptx / .xlsx and resend")
    if detected == "zip":
        raise InputError("the file is a ZIP archive, not a DOCX / PPTX / XLSX document")

    if detected is None:
        if declared == "csv" or (declared in AUTO and _looks_like_text(data)):
            final = "csv"
        else:
            raise InputError(f"cannot recognise the file content as '{declared or 'any supported type'}'")
    else:
        final = detected
        if declared not in AUTO and declared != detected:
            warnings.append(f"doc_type '{declared}' does not match the file content; processed as '{detected}'")

    name = (file_name or "").strip() or f"document.{final}"
    return Loaded(data=data, doc_type=final, kind=kind_of(final), file_name=name, warnings=warnings)


def _looks_like_text(data: bytes) -> bool:
    sample = data[:4096]
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


MAX_IMAGE_PIXELS = 300_000_000


def precheck(src: Loaded, max_pages: int) -> None:
    """Cheap checks that make a bad file fail at once (HTTP 400) instead of inside the job."""
    if src.kind == "pdf":
        import pymupdf
        try:
            doc = pymupdf.open(stream=src.data, filetype="pdf")
        except Exception as exc:  # noqa: BLE001
            raise InputError(f"cannot open the PDF (damaged or incomplete file): {exc}") from exc
        try:
            if doc.needs_pass and not doc.authenticate(""):
                raise InputError("the PDF is password protected")
            n = len(doc)
            if n == 0:
                raise InputError("the PDF has no pages")
            if n > max_pages:
                raise InputError(f"the PDF has {n} pages; the limit is {max_pages} (MAX_PAGES)")
        finally:
            doc.close()
    elif src.kind == "image":
        from PIL import Image
        import warnings as _w
        try:
            with _w.catch_warnings():
                _w.simplefilter("error", Image.DecompressionBombWarning)
                img = Image.open(io.BytesIO(src.data))
                w, h = img.size
                if w * h > MAX_IMAGE_PIXELS:
                    raise InputError(f"the image is {w}x{h} pixels; the limit is {MAX_IMAGE_PIXELS // 1_000_000} megapixels")
                frames = getattr(img, "n_frames", 1) if src.doc_type == "tiff" else 1
                if frames > max_pages:
                    raise InputError(f"the image has {frames} pages; the limit is {max_pages} (MAX_PAGES)")
                img.verify()  # integrity check (truncated / corrupt files) without decoding everything
        except InputError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise InputError(f"cannot open the image (damaged or unsupported file): {exc}") from exc
    elif src.kind == "csv":
        decode_text(src.data)  # raises InputError for binary content


def decode_text(data: bytes) -> str:
    """Text file bytes -> str. Honours UTF-8/16/32 byte-order marks; rejects binary content."""
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
                     (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            try:
                return data.decode(enc)
            except UnicodeDecodeError as exc:
                raise InputError(f"the text file is not valid {enc}") from exc
    if b"\x00" in data[:65536]:
        raise InputError("the file is binary, not CSV text")
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:65536]
    ctrl = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\r\n\t")
    if sample and ctrl / len(sample) > 0.02:
        raise InputError("the file is binary, not CSV text")
    return text
