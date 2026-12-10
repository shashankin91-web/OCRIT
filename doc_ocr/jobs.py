"""Job records in memory, mirrored to data/jobs/<id>/ (input file, job.json, result.json, document.*)."""
from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

from doc_ocr.schemas import JobRecord, JobStatus


class JobStore:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, JobRecord] = {}
        self._lock = threading.Lock()
        for f in self.root.glob("*/job.json"):
            try:
                rec = JobRecord.model_validate_json(f.read_text(encoding="utf-8"))
                if rec.status in (JobStatus.queued, JobStatus.running):  # service restarted mid-job
                    rec.status, rec.error, rec.finished_at = JobStatus.failed, "service restarted during the job", time.time()
                    rec.error_kind = "internal"
                self._jobs[rec.job_id] = rec
            except Exception:  # noqa: BLE001
                continue

    def dir(self, job_id: str) -> Path:
        return self.root / job_id

    def create(self, rec: JobRecord, data: bytes, ext: str) -> None:
        d = self.dir(rec.job_id)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"input.{ext}").write_bytes(data)
        with self._lock:
            self._jobs[rec.job_id] = rec
        self._save(rec)

    def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            rec = self._jobs.get(job_id)
        if rec is None and job_id.isalnum():
            # Not created by this process (e.g. another uvicorn worker): read its saved record.
            f = self.dir(job_id) / "job.json"
            try:
                rec = JobRecord.model_validate_json(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
        return rec

    def list(self, limit: int = 50) -> list[JobRecord]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda r: -r.created_at)[:limit]

    def update(self, job_id: str, save: bool = True, **fields) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return
            for k, v in fields.items():
                setattr(rec, k, v)
        if save:
            self._save(rec)

    def _save(self, rec: JobRecord) -> None:
        try:
            (self.dir(rec.job_id) / "job.json").write_text(rec.model_dump_json(indent=2), encoding="utf-8")
        except OSError:
            pass

    def save_result(self, job_id: str, result: dict) -> None:
        (self.dir(job_id) / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    def result(self, job_id: str) -> dict | None:
        f = self.dir(job_id) / "result.json"
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None

    def input_file(self, job_id: str) -> Path | None:
        return next(iter(self.dir(job_id).glob("input.*")), None)

    def sweep(self, max_age_hours: int) -> int:
        if max_age_hours <= 0:
            return 0
        cutoff = time.time() - max_age_hours * 3600
        removed = 0
        for rec in self.list(limit=100000):
            if rec.finished_at and rec.finished_at < cutoff:
                shutil.rmtree(self.dir(rec.job_id), ignore_errors=True)
                with self._lock:
                    self._jobs.pop(rec.job_id, None)
                removed += 1
        return removed
