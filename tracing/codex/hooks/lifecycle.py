"""Bounded per-session rollout watchers with best-effort terminal delivery.

Attempt cursors advance before transport. Crashes, failed sends and watcher
timeouts can lose telemetry. There is no payload queue or automatic retry.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from core.common import FileLock, apply_harness_env, env, error, harness_env
from core.common import send_span as send_span_to_backend
from tracing.codex.constants import LIFECYCLE_EVENTS, get_codex_home
from tracing.codex.hooks import handlers

_EVENTS = frozenset(LIFECYCLE_EVENTS)
_SESSION_EVENTS = frozenset({"SessionStart", "SessionEnd"})
_STATE_ENV = "ARIZE_CODEX_LIFECYCLE_STATE"
_WORKER_SECONDS = 30.0
_POLL_SECONDS = 0.1
_LOCK_SECONDS = 0.4
_SCAN_BYTES = 4 * 1024 * 1024
_SCAN_LINE_BYTES = 64 * 1024


def _state_root() -> Path:
    from core.constants import STATE_BASE_DIR

    override = os.environ.get(_STATE_ENV)
    return Path(override) if override else STATE_BASE_DIR / "codex" / "lifecycle"


def _identity(value: object) -> str:
    return value if isinstance(value, str) and value.strip() == value and 0 < len(value) <= 512 else ""


def _key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _prepare(root: Path) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("sessions", "locks"):
        (root / name).mkdir(mode=0o700, exist_ok=True)


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Invalid Codex lifecycle state")
    return data


def _write(path: Path, data: dict) -> None:
    """Atomically replace private metadata. Never store prompts or span payloads."""
    descriptor, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, separators=(",", ":"))
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _coordinator(root: Path, namespace: str) -> FileLock:
    return FileLock(root / "locks" / f"{namespace}.state.lock", timeout=_LOCK_SECONDS, break_on_timeout=False)


def _lifetime(root: Path, namespace: str) -> FileLock:
    return FileLock(root / "locks" / f"{namespace}.worker.lock", timeout=0, break_on_timeout=False)


def _transport(root: Path) -> FileLock:
    return FileLock(root / "transport.lock", timeout=15.0, break_on_timeout=False)


def set_installation_enabled(enabled: bool) -> bool:
    """Wait for current transport, then update the installer disable barrier."""
    root = _state_root()
    _prepare(root)
    with _transport(root):
        control = _read(root / "control.json")
        previous = bool(control.get("installation_enabled", True))
        if control.get("installation_enabled") is not enabled:
            _write(root / "control.json", {"installation_enabled": enabled})
        return previous


def set_enabled(enabled: bool) -> bool:
    return set_installation_enabled(enabled)


def _worker_command(namespace: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "hook", "codex", "worker", namespace]
    # Ignore project imports and PYTHONPATH in the installed background process.
    return [sys.executable, "-I", "-m", "tracing.codex.hooks.lifecycle", "--worker", namespace]


def _start_worker(root: Path, namespace: str) -> None:
    """Called under the session state lock, as are worker acquisition and exit."""
    try:
        with _lifetime(root, namespace):
            pass
    except TimeoutError:
        return
    child_env = dict(os.environ)
    child_env[_STATE_ENV] = str(root)
    options: dict = {"start_new_session": True} if os.name != "nt" else {"creationflags": 0x00000008 | 0x00000200}
    subprocess.Popen(
        _worker_command(namespace),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        env=child_env,
        **options,
    )


def _tail_digest(stream, offset: int) -> str:
    stream.seek(max(0, offset - 256))
    return hashlib.sha256(stream.read(min(offset, 256))).hexdigest()


def _adoption_boundary(path: Path | None) -> dict:
    boundary: dict = {"observed_at_ms": time.time() * 1000}
    if path is not None:
        try:
            with path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                boundary.update(
                    identity=[stat.st_dev, stat.st_ino],
                    offset=stat.st_size,
                    tail=_tail_digest(stream, stat.st_size),
                )
        except OSError:
            pass
    return boundary


def handle_lifecycle_event(input_json: dict) -> None:
    """Record one session identity and request its bounded watcher."""
    if not isinstance(input_json, dict) or input_json.get("agent_id"):
        return
    event_name = input_json.get("hook_event_name")
    session_id = _identity(input_json.get("session_id"))
    turn_id = _identity(input_json.get("turn_id"))
    if event_name not in _EVENTS or not session_id or (event_name not in _SESSION_EVENTS and not turn_id):
        return
    transcript = input_json.get("transcript_path")
    if transcript is not None and not isinstance(transcript, str):
        return
    if not _tracing_enabled():
        return
    root = _state_root()
    _prepare(root)
    codex_home = str(get_codex_home().resolve())
    namespace = _key(codex_home + "\0" + session_id)
    path = root / "sessions" / f"{namespace}.watcher.json"
    rollout = transcript if transcript and Path(transcript).is_absolute() else None
    try:
        with _coordinator(root, namespace):
            if not _read(root / "control.json").get("installation_enabled", True):
                return
            entry = _read(path)
            if not entry:
                entry = {
                    "session_id": session_id,
                    "codex_home": codex_home,
                    "adoption": _adoption_boundary(Path(rollout) if rollout else None),
                }
            if rollout:
                entry["rollout_path"] = rollout
            if turn_id:
                entry["turn_id"] = turn_id
            _write(path, entry)
            _start_worker(root, namespace)
    except TimeoutError:
        error("Codex session watcher unavailable")


class _Environment:
    """Refresh settings without retaining removed worker overrides."""

    def __init__(self) -> None:
        self.original = dict(os.environ)
        self.applied: set[str] = set()

    def refresh(self) -> None:
        self.restore()
        block, _, _ = harness_env("codex")
        self.applied = set(block or {})
        apply_harness_env("codex")
        env.invalidate_caches()

    def restore(self) -> None:
        for key in self.applied:
            if key in self.original:
                os.environ[key] = self.original[key]
            else:
                os.environ.pop(key, None)
        env.invalidate_caches()


def _tracing_enabled() -> bool:
    environment = _Environment()
    try:
        environment.refresh()
        return env.trace_enabled("codex")
    finally:
        environment.restore()


def _owned(turn: dict, turn_id: str, entry: dict) -> bool:
    if turn_id == entry.get("turn_id"):
        return True
    adoption = entry["adoption"]
    if turn["ownership_prefix_matches"]:
        return turn["terminal_end_offset"] > adoption["offset"]
    timestamp = turn["terminal_event_ms"]
    return timestamp is not None and timestamp >= adoption["observed_at_ms"]


def _scan(path: Path, entry: dict) -> tuple[dict, tuple[str, dict] | None]:
    """Read a bounded slice and return at most one strictly validated turn.

    Keep only byte offsets and the current turn identity. After the newline,
    inspect an oversized record alone before full-turn extraction. Retain
    partial lines for the next poll, including split UTF-8 sequences.
    """
    cursor = dict(entry.get("cursor", {}))
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        identity = [stat.st_dev, stat.st_ino]
        offset = int(cursor.get("offset", 0))
        if (
            cursor.get("identity") != identity
            or offset > stat.st_size
            or cursor.get("tail") != _tail_digest(stream, offset)
        ):
            cursor = {"offset": 0}
            offset = 0
        same_history = handlers._matches_ownership_prefix(stream, entry["adoption"])
        stream.seek(offset)
        consumed = 0
        while consumed < _SCAN_BYTES:
            start = stream.tell()
            limit = min(_SCAN_LINE_BYTES, _SCAN_BYTES - consumed)
            line = stream.readline(limit)
            if not line:
                break
            consumed += len(line)
            if not line.endswith(b"\n"):
                if not cursor.get("skipping") and (len(line) < limit or limit < _SCAN_LINE_BYTES):
                    break
                if not cursor.get("skipping"):
                    cursor["record_start"] = start
                cursor.update(offset=stream.tell(), skipping=True)
                continue
            if cursor.get("skipping"):
                record_start = cursor.pop("record_start", None)
                cursor.update(offset=stream.tell(), skipping=False)
                if record_start is None:
                    # Older cursors lack the start of this partly consumed record.
                    # Drop it without replaying history or guessing a terminal.
                    continue
                end = stream.tell()
                stream.seek(record_start)
                line = stream.read(end - record_start)
            candidate = ""
            timestamp = None
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                row = {}
            payload = row.get("payload") if isinstance(row, dict) else None
            if isinstance(payload, dict):
                if row.get("type") == "session_meta" and payload.get("id") != entry["session_id"]:
                    return entry.get("cursor", {}), None
                turn_id = _identity(payload.get("turn_id"))
                if row.get("type") == "event_msg" and turn_id:
                    if payload.get("type") == "task_started":
                        cursor["current_turn"] = turn_id
                    elif payload.get("type") == "task_complete":
                        candidate = turn_id
                        timestamp = row.get("timestamp")
            cursor["offset"] = stream.tell()
            if candidate == entry.get("last_attempt"):
                continue
            if candidate != entry.get("turn_id"):
                if same_history and cursor["offset"] <= entry["adoption"]["offset"]:
                    continue
                if not same_history and (
                    not isinstance(timestamp, str)
                    or handlers._iso_to_ms(timestamp) < entry["adoption"]["observed_at_ms"]
                ):
                    continue
            if not candidate:
                continue
            turn = handlers._extract_turn_from_rollout(
                path,
                candidate,
                completed_only=True,
                session_id=entry["session_id"],
                ownership_boundary=entry["adoption"],
            )
            if turn is None:
                # Keep forward progress past a rejected complete record. Partial
                # lines are retained above, before extraction. Return to the
                # watcher deadline check before validating another candidate.
                break
            if turn["terminal_end_offset"] <= start or not _owned(turn, candidate, entry):
                continue
            cursor.update(offset=turn["terminal_end_offset"], skipping=False, current_turn="")
            cursor["identity"] = identity
            cursor["tail"] = _tail_digest(stream, cursor["offset"])
            return cursor, (candidate, turn)
        cursor["identity"] = identity
        cursor["tail"] = _tail_digest(stream, int(cursor.get("offset", 0)))
    return cursor, None


def _watch_pass(root: Path, namespace: str, environment: _Environment) -> bool:
    """Parse outside state locks, then commit the attempt before transport."""
    state_path = root / "sessions" / f"{namespace}.watcher.json"
    with _coordinator(root, namespace):
        entry = _read(state_path)
    if not entry:
        return False
    path_value = entry.get("rollout_path")
    path = (
        Path(path_value)
        if path_value
        else handlers._find_rollout_file(entry["session_id"], sessions_root=Path(entry["codex_home"]) / "sessions")
    )
    if path is None or not path.is_file():
        return False
    if entry.get("cursor"):
        with path.open("rb") as stream:
            intact = handlers._matches_ownership_prefix(stream, entry["cursor"])
        if not intact:
            # Replacement is a new observation, not permission to replay history.
            entry = dict(entry, adoption=_adoption_boundary(path), cursor={}, turn_id="")
            with _coordinator(root, namespace):
                current = _read(state_path)
                current.update(adoption=entry["adoption"], cursor={}, turn_id="")
                _write(state_path, current)
    cursor, selected = _scan(path, entry)
    with _coordinator(root, namespace):
        current = _read(state_path)
        if current.get("rollout_path") != entry.get("rollout_path"):
            return True
        current.setdefault("rollout_path", str(path))
        current["cursor"] = cursor
        if selected:
            current["last_attempt"] = selected[0]
        if current != entry:
            _write(state_path, current)
    if selected:
        turn_id, turn = selected
        with _transport(root):
            environment.refresh()
            if not _read(root / "control.json").get("installation_enabled", True) or not env.trace_enabled("codex"):
                return False
            payload = handlers._build_turn_payload(entry["session_id"], turn_id, turn)
            try:
                if not send_span_to_backend(payload):
                    error("Codex turn delivery failed; attempt will not be retried")
            except (OSError, ValueError, TimeoutError):
                error("Codex turn delivery failed; attempt will not be retried")
    return cursor != entry.get("cursor", {})


def watch_session(namespace: str, *, state_root: Path | None = None, timeout_seconds: float = _WORKER_SECONDS) -> None:
    """Watch only this session until the deadline. Never start a successor."""
    if len(namespace) != 64 or any(character not in "0123456789abcdef" for character in namespace):
        raise ValueError("Invalid Codex session key")
    root = state_root or _state_root()
    _prepare(root)
    lifetime = _lifetime(root, namespace)
    with _coordinator(root, namespace):
        try:
            lifetime.__enter__()
        except TimeoutError:
            return
    environment = _Environment()
    deadline = time.monotonic() + max(0, timeout_seconds)
    released = False
    try:
        while True:
            environment.refresh()
            if not env.trace_enabled("codex") or not _read(root / "control.json").get("installation_enabled", True):
                return
            try:
                progress = _watch_pass(root, namespace, environment)
            except (OSError, ValueError, TimeoutError):
                error("Codex session watcher could not read rollout or state")
                progress = False
            with _coordinator(root, namespace):
                current = _read(root / "sessions" / f"{namespace}.watcher.json")
                cursor = current.get("cursor", {})
                value = current.get("rollout_path")
                quiet = (
                    current.get("last_attempt")
                    and current.get("turn_id", "") in {"", current["last_attempt"]}
                    and not cursor.get("current_turn")
                    and value
                    and Path(value).is_file()
                    and cursor.get("offset", 0) == Path(value).stat().st_size
                )
                if quiet:
                    lifetime.__exit__(None, None, None)
                    released = True
                    return
            if time.monotonic() >= deadline:
                return
            if not progress:
                time.sleep(min(_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    finally:
        environment.restore()
        if not released:
            try:
                with _coordinator(root, namespace):
                    lifetime.__exit__(None, None, None)
            except TimeoutError:
                lifetime.__exit__(None, None, None)


def main() -> None:
    """Installed hook entry point. Never echo hook text or unknown fields."""
    try:
        handle_lifecycle_event(json.load(sys.stdin))
    except (OSError, ValueError, TypeError, TimeoutError):
        error("Codex session watcher could not start")


def worker_main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["--worker"]:
        args = args[1:]
    if len(args) != 1:
        error("Codex worker requires one session key")
        raise SystemExit(2)
    try:
        watch_session(args[0])
    except (OSError, ValueError, TypeError, TimeoutError):
        error("Codex session watcher failed")
        raise SystemExit(1) from None


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker_main()
    else:
        main()
