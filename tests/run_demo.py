"""Try OCR IT without the GPU server: demo fake models on port 8997 + the real service on 8100.

    .venv\\Scripts\\python tests\\run_demo.py        then open http://127.0.0.1:8100/

Uploaded files and results go to data_demo/. Images and scanned pages show a fixed sample text
(the fake OCR model cannot read pictures); digital PDFs and Office files show their real text.
"""
from __future__ import annotations

import atexit
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
env = dict(os.environ,
           OCR_BASE_URL="http://127.0.0.1:8997/v1", OCR_MODEL="demo-ocr", OCR_API_KEY="",
           QA_BASE_URL="http://127.0.0.1:8997/v1", QA_MODEL="demo-qa", QA_API_KEY="",
           DATA_DIR=str(ROOT / "data_demo"), LOG_LEVEL="WARNING")
fake = subprocess.Popen([sys.executable, "-m", "uvicorn", "tests.demo_fake_models:app", "--port", "8997",
                         "--log-level", "warning"], cwd=ROOT, env=env)
atexit.register(fake.terminate)
print("OCR IT demo: http://127.0.0.1:8100/  (fake models; Ctrl+C to stop)", flush=True)
sys.exit(subprocess.call([sys.executable, "-m", "uvicorn", "doc_ocr.api:app", "--port", "8100"], cwd=ROOT, env=env))
