#!/usr/bin/env python3
"""Record bounded lifecycle metadata, never hook content. Linux container only."""

import fcntl
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

COUNTERS = {
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "reasoning_output_tokens",
}
FIELDS = (
    "hook_event_name",
    "session_id",
    "thread_id",
    "turn_id",
    "tool_use_id",
    "tool_name",
    "request_id",
    "response_id",
    "status",
)
MAX_SNAPSHOT_BYTES = 1024 * 1024
SAFE = re.compile(r"[A-Za-z0-9_.:/-]{1,160}\Z")
DEFAULT_LOG = Path.home() / "lab-events.jsonl"


def snapshot(candidate: Path, turn_id: str | None) -> dict:
    """Read at most one MiB. Larger rollouts get stat metadata only."""
    fd = os.open(candidate, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        return {"exists": True, "regular": False, "partial": True}
    with os.fdopen(fd, "rb") as source:
        result = {
            "exists": True,
            "regular": True,
            "bytes": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "records": 0,
            "task_complete": 0,
            "token_count": 0,
            "turn_scoped": turn_id is not None,
            "partial": info.st_size > MAX_SNAPSHOT_BYTES,
        }
        if result["partial"]:
            return result
        data = source.read(MAX_SNAPSHOT_BYTES + 1)
    if len(data) > MAX_SNAPSHOT_BYTES:
        result["partial"] = True
        return result
    in_turn = turn_id is None
    for line in data.splitlines():
        try:
            item = json.loads(line)
            item_payload = item.get("payload")
            if not isinstance(item_payload, dict):
                continue
            kind = item_payload.get("type")
            if kind == "task_started":
                in_turn = turn_id is None or item_payload.get("turn_id") == turn_id
            if in_turn:
                result["records"] += 1
                if kind in ("task_complete", "token_count"):
                    if turn_id is None or item_payload.get("turn_id", turn_id) == turn_id:
                        result[kind] += 1
        except (ValueError, AttributeError):
            result["partial"] = True
    return result


def record(payload: dict, path: Path = DEFAULT_LOG) -> None:
    """Serialize one safe summary under a cross-process advisory lock."""
    event = {"time_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns()}
    event["payload_keys"] = sorted(k for k in payload if isinstance(k, str) and SAFE.fullmatch(k))[:100]
    for key in FIELDS:
        value = payload.get(key)
        if isinstance(value, str) and SAFE.fullmatch(value):
            event[key] = value
    attempt = payload.get("attempt_number")
    if type(attempt) is int and attempt >= 0:
        event["attempt_number"] = attempt
    for field in ("usage", "token_usage"):
        usage = payload.get(field)
        if isinstance(usage, dict):
            event[field] = {k: v for k, v in usage.items() if k in COUNTERS and type(v) is int and v >= 0}
    transcript = payload.get("transcript_path")
    sessions = Path.home() / ".codex" / "sessions"
    thread_id = event.get("thread_id") or event.get("session_id")
    if not isinstance(transcript, str) and thread_id:
        transcript = next(sessions.rglob(f"rollout-*-{thread_id}.jsonl"), None)
    if isinstance(transcript, (str, Path)):
        candidate = Path(transcript)
        try:
            if candidate.suffix == ".jsonl" and candidate.resolve().is_relative_to(sessions.resolve()):
                event["transcript"] = snapshot(candidate, event.get("turn_id"))
        except OSError:
            event["transcript"] = {"exists": False}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as output:
        fcntl.flock(output, fcntl.LOCK_EX)
        output.write(json.dumps(event, separators=(",", ":")) + "\n")
        output.flush()


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read(8 * 1024 * 1024))
        if not isinstance(payload, dict):
            raise ValueError
        record(payload)
        return 0
    except (ValueError, OSError):
        print("lab recorder: invalid event or unavailable log", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
