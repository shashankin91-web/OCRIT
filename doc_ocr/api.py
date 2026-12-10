"""FastAPI service.

POST /process                 multipart (file + doc_type + output_format + prompt)
                              or JSON {"file_base64" (or "data"), "file_name"?, "doc_type", "output_format", "prompt"}
                              ?wait=true -> waits and returns the result; default -> returns job_id at once
POST /process/sync            same as /process?wait=true
GET  /jobs/{id}               status / stage / progress
GET  /jobs/{id}/result        result JSON (answers with citations + parsed document in the requested format)
GET  /jobs/{id}/document.{fmt}   download md | html | txt | json
GET  /jobs/{id}/pages/{n}/image?lines=3-5,12   page image with those lines highlighted (PDF / images)
GET  /health
GET  /                        web dashboard (static/index.html); the API above works the same with curl
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from typing import Any

from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from doc_ocr import pipeline
from doc_ocr.config import get_settings
from doc_ocr.highlight import page_image, parse_line_spec
from doc_ocr.ingest import InputError, Loaded, decode_base64, kind_of, load, precheck
from doc_ocr.llm import ChatClient
from doc_ocr.ocr.engines import OcrReader
from doc_ocr.render import MEDIA
from doc_ocr.schemas import OUTPUT_FORMATS, JobRecord, JobStatus, ParsedDocument
from doc_ocr.jobs import JobStore

settings = get_settings()
logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("doc_ocr")

state: dict[str, Any] = {}


async def _sweeper():
    while True:
        try:
            n = state["store"].sweep(settings.job_retention_hours)
            if n:
                log.info("retention: removed %d old job(s)", n)
        except Exception:  # noqa: BLE001
            log.exception("retention sweep failed")
        await asyncio.sleep(1800)


@asynccontextmanager
async def lifespan(app: FastAPI):
    state["store"] = JobStore(settings.jobs_dir)
    state["ocr"] = OcrReader(settings)
    if not (settings.qa_base_url and settings.qa_model):
        log.warning("Q&A model not configured (QA_BASE_URL / QA_MODEL): questions cannot be answered")
    state["qa"] = ChatClient(settings.qa_base_url or "http://unset", settings.qa_api_key, settings.qa_model,
                             timeout=settings.qa_timeout_sec)
    state["slots"] = asyncio.Semaphore(max(1, settings.max_parallel_jobs))
    state["tasks"] = set()
    sweeper = asyncio.create_task(_sweeper())
    from doc_ocr.parsers.pdf import warm_pool
    warm = asyncio.create_task(asyncio.to_thread(warm_pool, settings))  # in the background; requests are not held
    state["tasks"].add(warm)
    warm.add_done_callback(state["tasks"].discard)
    log.info("OCR model: %s | Q&A model: %s", settings.ocr_model or "not set", settings.qa_model or "not set")
    yield
    sweeper.cancel()
    await state["qa"].aclose()
    state["ocr"].close()
    from doc_ocr.parsers.pdf import shutdown_pool
    shutdown_pool()


app = FastAPI(title="OCR IT", version="1.0.0", lifespan=lifespan)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def _no_stale_dashboard(request: Request, call_next):
    """Browsers must re-check the dashboard files (cheap: ETag -> 304), so an update is never hidden
    behind an old cached app.js."""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/", include_in_schema=False)
async def dashboard():
    index = STATIC_DIR / "index.html"
    if not index.exists():
        raise HTTPException(404, "dashboard not installed (static/index.html missing); the API works without it")
    html = index.read_text(encoding="utf-8")
    # Versioned links (file modification time): a changed app.js / app.css gets a new URL, so even a
    # browser holding an old copy in its cache loads the new one.
    for name in ("app.js", "app.css"):
        f = STATIC_DIR / name
        if f.exists():
            html = html.replace(f"/static/{name}\"", f"/static/{name}?v={int(f.stat().st_mtime)}\"")
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------------- request parsing


async def _read_request(request: Request) -> tuple[bytes, str | None, str, str, str]:
    """(data, file_name, doc_type, output_format, prompt) from multipart or JSON."""
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("multipart/form-data") or ctype.startswith("application/x-www-form-urlencoded"):
        form = await request.form()
        f = form.get("file")
        data, name = b"", None
        if f is not None and hasattr(f, "read"):
            data = await f.read()
            name = getattr(f, "filename", None)
        elif form.get("file_base64") or form.get("data"):
            data = decode_base64(str(form.get("file_base64") or form.get("data")))
            name = str(form.get("file_name") or "") or None
        fields = {k: str(form.get(k) or "") for k in ("doc_type", "output_format", "prompt")}
    elif ctype.startswith("application/json"):
        try:
            body = await request.json()
        except ValueError as exc:
            raise InputError("request body is not valid JSON") from exc
        if not isinstance(body, dict):
            raise InputError("JSON body must be an object")
        b64 = (body.get("file_base64") or body.get("data") or body.get("file") or body.get("base64")
               or body.get("content"))
        data = decode_base64(b64) if b64 else b""
        name = str(body.get("file_name") or "") or None
        fields = {k: str(body.get(k) or "") for k in ("doc_type", "output_format", "prompt")}
    else:
        raise InputError("send multipart/form-data (file upload) or application/json (file_base64)")
    if not data:
        raise InputError("an attachment is required: 'file' (multipart) or 'file_base64' / 'data' (JSON, Base64)")
    missing = [k for k, v in fields.items() if not v.strip()]
    if missing:
        raise InputError(f"missing required field(s): {', '.join(missing)}")
    fmt = fields["output_format"].strip().lower().lstrip(".")
    fmt = {"markdown": "md", "text": "txt", "htm": "html"}.get(fmt, fmt)
    if fmt not in OUTPUT_FORMATS:
        raise InputError(f"output_format must be one of: {', '.join(OUTPUT_FORMATS)}")
    return data, name, fields["doc_type"], fmt, fields["prompt"].strip()


# ---------------------------------------------------------------------- job execution


async def _execute(job_id: str, src: Loaded, fmt: str, prompt: str) -> None:
    store: JobStore = state["store"]
    last_save = [0.0]

    def progress(stage: str, message: str) -> None:
        now = time.monotonic()
        save = now - last_save[0] > 2.0  # in-memory always; disk at most every 2 s
        if save:
            last_save[0] = now
        store.update(job_id, save=save, stage=stage, progress=message)

    async with state["slots"]:
        store.update(job_id, status=JobStatus.running, stage="parse", progress="starting")
        try:
            result = await pipeline.run(src, fmt, prompt, settings, state["ocr"], state["qa"],
                                        store.dir(job_id), progress)
            status = JobStatus.completed_with_warnings if result["warnings"] else JobStatus.completed
            result = {"job_id": job_id, "status": status.value, **result,
                      "downloads": {f: f"/jobs/{job_id}/document.{f}" for f in OUTPUT_FORMATS}}
            store.save_result(job_id, result)
            store.update(job_id, status=status, stage="done", progress="", finished_at=time.time())
        except InputError as exc:
            store.update(job_id, status=JobStatus.failed, stage="failed", error=str(exc), error_kind="input",
                         finished_at=time.time())
        except Exception as exc:  # noqa: BLE001
            log.error("job %s failed: %s\n%s", job_id, exc, traceback.format_exc())
            store.update(job_id, status=JobStatus.failed, stage="failed", error=f"{type(exc).__name__}: {exc}",
                         error_kind="internal", finished_at=time.time())


def _bad(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@app.post("/process")
async def process(request: Request, wait: bool = Query(False, description="wait for the result")):
    try:
        data, name, doc_type, fmt, prompt = await _read_request(request)
        src = load(data, doc_type, name, settings.max_upload_mb)
        await asyncio.to_thread(precheck, src, settings.max_pages)
    except InputError as exc:
        raise _bad(exc) from exc
    job_id = uuid.uuid4().hex[:16]
    rec = JobRecord(job_id=job_id, status=JobStatus.queued, file_name=src.file_name, doc_type=src.doc_type,
                    output_format=fmt, prompt=prompt, created_at=time.time())
    store: JobStore = state["store"]
    store.create(rec, data, src.doc_type)
    task = asyncio.create_task(_execute(job_id, src, fmt, prompt))
    state["tasks"].add(task)
    task.add_done_callback(state["tasks"].discard)
    if not wait:
        return JSONResponse({"job_id": job_id, "status": "queued",
                             "status_url": f"/jobs/{job_id}", "result_url": f"/jobs/{job_id}/result"},
                            status_code=202)
    await asyncio.shield(task)
    return await job_result(job_id)


@app.post("/process/sync")
async def process_sync(request: Request):
    return await process(request, wait=True)


def _job(job_id: str) -> JobRecord:
    rec = state["store"].get(job_id)
    if rec is None:
        raise HTTPException(404, f"job {job_id} not found (it may have expired)")
    return rec


@app.get("/jobs/{job_id}")
async def job_status(job_id: str):
    return _job(job_id)


@app.get("/jobs/{job_id}/result")
async def job_result(job_id: str):
    rec = _job(job_id)
    if rec.status == JobStatus.failed:
        raise HTTPException(400 if rec.error_kind == "input" else 500,
                            {"job_id": job_id, "status": "failed", "error": rec.error})
    if rec.status in (JobStatus.queued, JobStatus.running):
        return JSONResponse({"job_id": job_id, "status": rec.status.value, "stage": rec.stage,
                             "progress": rec.progress}, status_code=202)
    return JSONResponse(state["store"].result(job_id))


@app.get("/jobs/{job_id}/document.{fmt}")
async def job_document(job_id: str, fmt: str, download: bool = True):
    rec = _job(job_id)
    fmt = {"markdown": "md", "text": "txt"}.get(fmt, fmt)
    f = state["store"].dir(job_id) / f"document.{fmt}"
    if fmt not in OUTPUT_FORMATS or not f.exists():
        raise HTTPException(404, "document not available (job not finished, or unknown format)")
    stem = re.sub(r'[^\w.\- ]+', "_", rec.file_name.rsplit(".", 1)[0])[:120] or "document"
    headers = {"Content-Disposition": f'attachment; filename="{stem}.{fmt}"'} if download else {}
    return Response(f.read_bytes(), media_type=MEDIA[fmt], headers=headers)


@app.get("/jobs/{job_id}/pages/{page}/image")
async def job_page_image(job_id: str, page: int, lines: str = ""):
    rec = _job(job_id)
    store: JobStore = state["store"]
    doc_file = store.dir(job_id) / "document.json"
    src = store.input_file(job_id)
    if not doc_file.exists() or src is None:
        raise HTTPException(404, "job not finished")
    doc = ParsedDocument.model_validate_json(doc_file.read_text(encoding="utf-8"))
    try:
        png, hit, asked = await asyncio.to_thread(page_image, src.read_bytes(), kind_of(rec.doc_type), rec.doc_type,
                                                  doc, page, parse_line_spec(lines))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return Response(png, media_type="image/png", headers={"X-Highlighted-Lines": str(hit), "X-Cited-Lines": str(asked)})


@app.get("/jobs")
async def jobs(limit: int = Query(20, ge=1, le=200)):
    return state["store"].list(limit)


@app.get("/health")
async def health():
    out: dict[str, Any] = {"status": "ok", "ocr_model": settings.ocr_model or None,
                           "qa_model": settings.qa_model or None,
                           "limits": {"max_upload_mb": settings.max_upload_mb, "max_pages": settings.max_pages}}
    for label, base, key in (("ocr", settings.ocr_base_url, settings.ocr_api_key),
                             ("qa", settings.qa_base_url, settings.qa_api_key)):
        if not base:
            out[f"{label}_reachable"] = False
            continue
        try:
            async with httpx.AsyncClient(timeout=5.0) as c:
                r = await c.get(base.rstrip("/") + "/models",
                                headers={"Authorization": f"Bearer {key}"} if key else {})
            out[f"{label}_reachable"] = r.status_code < 500
        except httpx.HTTPError:
            out[f"{label}_reachable"] = False
    # Thinking: what the servers did with "thinking off", and whether replies still held reasoning.
    for label in ("ocr", "qa"):
        client = state.get(label)
        if client is not None and hasattr(client, "thinking"):
            out[f"{label}_thinking"] = client.thinking.as_dict()
    return out
