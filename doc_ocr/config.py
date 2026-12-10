"""All settings come from environment variables / the .env file (see env_example.txt).

Two model endpoints only (both OpenAI-compatible, e.g. vLLM):
  OCR_*  the model that reads images / scanned pages (a dedicated OCR model, or Qwen vision)
  QA_*   the model that answers questions about the document (Qwen)
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    # ---------------------------------------------------------------- 1. OCR model
    ocr_base_url: str = ""
    ocr_api_key: str = ""
    ocr_model: str = ""
    # Empty = built-in transcription prompt (sent as system prompt; right for Qwen / general vision models).
    # Set it when the OCR model expects its own short prompt (sent as the user text, no system prompt).
    ocr_prompt: str = ""

    # ---------------------------------------------------------------- 2. Q&A model
    qa_base_url: str = ""
    qa_api_key: str = ""
    qa_model: str = ""

    # ---------------------------------------------------------------- optional tuning (defaults are fine)
    ocr_concurrency: int = 8  # pages read in parallel per job
    ocr_max_image_px: int = 1600  # longest side of the image sent to the OCR model
    ocr_max_output_tokens: int = 6144
    ocr_timeout_sec: float = 240.0
    ocr_tile_dense: bool = True  # re-read dense / cut-off pages as two halves at double resolution
    ocr_max_pages: int = 1000  # pages / pictures OCR'd per document at most

    qa_context_window: int = 131072  # served max_model_len
    qa_max_context_tokens: int = 60000  # document text sent with one question
    qa_max_output_tokens: int = 4096
    qa_max_questions: int = 10
    qa_timeout_sec: float = 180.0

    # PDF: when a page is sent to OCR
    pdf_min_text_chars: int = 20  # fewer digital characters = scanned page
    pdf_scan_image_cover: float = 0.6  # picture covering this share of a page with little text = scanned page
    pdf_scan_max_text_chars: int = 200
    pdf_hidden_text_ratio: float = 0.5  # this share of the text is invisible = scan with a scanner's OCR layer
    pdf_reread_low_quality: bool = True  # garbled text layer (old Indic fonts, cid codes) -> OCR
    # PDF: pictures inside pages that have digital text
    pdf_ocr_pictures: bool = True
    pdf_picture_min_area: float = 0.05  # picture must cover at least this share of the page
    pdf_picture_min_px: int = 150  # and be at least this many pixels on its shorter side
    pdf_picture_repeat_pages: int = 3  # same picture on this many pages or more = logo / decoration, skipped
    # PDF: digital pages holding a table are read by the OCR model (rows / columns kept), own text = fallback
    pdf_table_pages: str = "auto"  # auto = pages where a table is detected | all = every digital page | off
    pdf_table_min_coverage: float = 0.8  # model's reading must hold this share of the page's own words
    pdf_detect_tables: bool = False  # PyMuPDF's own table finder for pages that stay digital (slow)
    parse_workers: int = 0  # processes reading PDF text in parallel; 0 = CPU cores - 1 (max 8)
    parse_parallel_min_pages: int = 60  # smaller PDFs are read in one process (starting processes costs time)

    # Office files
    office_ocr_images: bool = True
    office_max_images: int = 200
    office_min_image_px: int = 120
    docx_lines_per_page: int = 0

    # Limits and service
    max_upload_mb: int = 100
    max_pages: int = 900
    data_dir: str = str(BASE_DIR / "data")
    max_parallel_jobs: int = 4
    job_retention_hours: int = 24
    log_level: str = "INFO"

    @property
    def jobs_dir(self) -> Path:
        return Path(self.data_dir) / "jobs"


@lru_cache
def get_settings() -> Settings:
    return Settings()
