"""Black-box harness: the real API and the hostile model server run as separate processes; tests talk HTTP."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
LLM_PORT, API_PORT = 8997, 8197
LLM = f"http://127.0.0.1:{LLM_PORT}"
API = f"http://127.0.0.1:{API_PORT}"


def _wait(port, proc, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc.poll() is not None:
            raise RuntimeError(f"process on port {port} exited")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"port {port} never opened")


@pytest.fixture(scope="session")
def servers(tmp_path_factory):
    env = dict(os.environ)
    env.update({
        "OCR_BASE_URL": f"{LLM}/v1", "OCR_MODEL": "hostile-ocr", "OCR_API_KEY": "k",
        "QA_BASE_URL": f"{LLM}/v1", "QA_MODEL": "hostile-qa", "QA_API_KEY": "k",
        "OCR_TIMEOUT_SEC": "4", "QA_TIMEOUT_SEC": "4", "OCR_CONCURRENCY": "8",
        "DATA_DIR": str(tmp_path_factory.mktemp("adv-data")), "LOG_LEVEL": "WARNING",
    })
    llm = subprocess.Popen([sys.executable, "-m", "uvicorn", "tests.adversarial.hostile_llm:app", "--port",
                            str(LLM_PORT), "--log-level", "warning"], cwd=ROOT, env=env)
    api = subprocess.Popen([sys.executable, "-m", "uvicorn", "doc_ocr.api:app", "--port", str(API_PORT),
                            "--log-level", "warning"], cwd=ROOT, env=env)
    try:
        _wait(LLM_PORT, llm)
        _wait(API_PORT, api)
        yield
    finally:
        api.terminate()
        llm.terminate()


@pytest.fixture
def scenario(servers):
    def set_(**kw):
        httpx.post(f"{LLM}/_scenario", json=kw, timeout=10).raise_for_status()
    set_()
    return set_


def llm_stats():
    return httpx.get(f"{LLM}/_stats", timeout=10).json()


def run(data: bytes, name: str, doc_type: str, prompt: str = "ocr", fmt: str = "json", timeout=300):
    t0 = time.perf_counter()
    r = httpx.post(f"{API}/process/sync", files={"file": (name, data)},
                   data={"doc_type": doc_type, "output_format": fmt, "prompt": prompt}, timeout=timeout)
    return r, time.perf_counter() - t0
