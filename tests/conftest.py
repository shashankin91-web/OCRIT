import os, socket, subprocess, sys, time
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
PORT = 8999

@pytest.fixture(scope="session")
def fake_vllm():
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "tests.fake_vllm:app", "--port", str(PORT), "--log-level", "warning"], cwd=ROOT)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", PORT), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{PORT}/v1"
    proc.terminate()

@pytest.fixture(scope="session")
def client(fake_vllm, tmp_path_factory):
    os.environ.update({"OCR_BASE_URL": fake_vllm, "OCR_MODEL": "fake-ocr",
                       "QA_BASE_URL": fake_vllm, "QA_MODEL": "fake-qwen",
                       "DATA_DIR": str(tmp_path_factory.mktemp("data")), "OCR_TILE_DENSE": "false"})
    from doc_ocr.config import get_settings
    get_settings.cache_clear()
    from fastapi.testclient import TestClient
    from doc_ocr.api import app
    with TestClient(app) as c:
        yield c
