"""Durable queue for Kiro V3 turn spans awaiting session data or delivery."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from core.common import FileLock
from tracing.kiro.hooks import adapter

_JOB_ID_RE = re.compile(r"^[0-9a-f]{16}$")


def outbox_dir() -> Path:
    return adapter.STATE_DIR / "outbox"


def job_path(span_id: str) -> Path:
    if not _JOB_ID_RE.fullmatch(span_id):
        raise ValueError("invalid Kiro outbox span ID")
    return outbox_dir() / f"{span_id}.json"


def enqueue(job: dict) -> Path:
    """Atomically persist a turn job before the Stop hook returns."""
    path = job_path(str(job.get("span_id") or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path.with_suffix(".lock"), timeout=10.0, break_on_timeout=False):
        write_locked(path, job)
    return path


def pending_paths() -> list[Path]:
    try:
        return sorted(outbox_dir().glob("*.json"), key=lambda path: path.name)
    except OSError:
        return []


def has_due_jobs() -> bool:
    now = time.time()
    for path in pending_paths():
        try:
            with FileLock(path.with_suffix(".lock"), timeout=0.01, break_on_timeout=False):
                if not path.exists():
                    continue
                job = read(path)
                if job and float(job.get("next_attempt_at", 0)) <= now:
                    return True
        except TimeoutError:
            continue  # Another worker already owns this job.
        except (OSError, ValueError, TypeError):
            return True  # Let the worker quarantine malformed jobs and log them.
    return False


def read(path: Path) -> dict | None:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("outbox job must be a JSON object")
    return data


def write_locked(path: Path, job: dict) -> None:
    """Atomically replace a job. Caller must hold its lock."""
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with tmp_path.open("x", encoding="utf-8") as stream:
            json.dump(job, stream, separators=(",", ":"), ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
        _fsync_directory(path.parent)
    finally:
        tmp_path.unlink(missing_ok=True)


def _fsync_directory(directory: Path) -> None:
    """Persist the rename where the platform supports directory fsync."""
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass
