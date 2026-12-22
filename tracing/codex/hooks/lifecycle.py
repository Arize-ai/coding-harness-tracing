"""Durable lifecycle hints and bounded, terminal-gated Codex reconciliation.

Hooks store identities and a rollout path before returning. Only a complete,
matching task_complete record authorizes export. The durable outbox preserves
retry identities, not exactly-once remote delivery after acknowledgement loss.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from core.common import FileLock, apply_harness_env, env, error, harness_env, redact_content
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
_MAX_EXPORTS_PER_PASS = 8
_MAX_SESSIONS_PER_PASS = 32
_MAX_INTAKE_PER_PASS = 32


def _state_root() -> Path:
    from core.constants import STATE_BASE_DIR

    override = os.environ.get(_STATE_ENV)
    return Path(override) if override else STATE_BASE_DIR / "codex" / "lifecycle"


def _identity(value: object) -> str:
    """Reject missing or unbounded identities before they reach paths or state."""
    return value if isinstance(value, str) and value.strip() == value and 0 < len(value) <= 512 else ""


def _key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _prepare(root: Path) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("sessions", "turns", "locks", "scans", "intake"):
        (root / name).mkdir(mode=0o700, exist_ok=True)


def _read(path: Path, default: dict | None = None) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {} if default is None else default
    if not isinstance(data, dict):
        raise ValueError("Invalid Codex lifecycle state")
    return data


def _write(path: Path, data: dict) -> None:
    """Replace one private state file atomically, then persist its directory entry."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _coordinator(root: Path) -> FileLock:
    return FileLock(root / "coordinator.lock", timeout=_LOCK_SECONDS, break_on_timeout=False)


def _lifetime(root: Path) -> FileLock:
    return FileLock(root / "worker.lock", timeout=0, break_on_timeout=False)


def _generation(root: Path) -> int:
    return int(_read(root / "control.json").get("generation", 0))


def _transport(root: Path) -> FileLock:
    return FileLock(root / "transport.lock", timeout=15.0, break_on_timeout=False)


def set_installation_enabled(enabled: bool) -> bool:
    """Set the durable transport boundary, waiting for any current send to finish.

    Return the previous state for installer rollback. Never remove live lock files.
    """
    root = _state_root()
    _prepare(root)
    with _transport(root), _coordinator(root):
        control = _read(root / "control.json")
        previous = control.get("installation_enabled", True)
        if control.get("installation_enabled") is not enabled:
            control["installation_enabled"] = enabled
            _write(root / "control.json", control)
        return bool(previous)


def set_enabled(enabled: bool) -> bool:
    """Compatibility name for the installer transport boundary."""
    return set_installation_enabled(enabled)


def _worker_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "hook", "codex", "worker"]
    # Isolated mode includes safe-path (-P on Python 3.11+) and ignores explicit
    # PYTHONPATH/PYTHONHOME, so project packages cannot replace installed modules.
    return [sys.executable, "-I", "-m", "tracing.codex.hooks.lifecycle", "--worker"]


def _start_worker(root: Path) -> None:
    """Called under coordinator. Child acquisition and worker exit use that lock too."""
    probe = _lifetime(root)
    try:
        probe.__enter__()
    except TimeoutError:
        return
    probe.__exit__(None, None, None)
    child_env = dict(os.environ)
    child_env[_STATE_ENV] = str(root)
    options: dict = {"start_new_session": True} if os.name != "nt" else {"creationflags": 0x00000008 | 0x00000200}
    subprocess.Popen(
        _worker_command(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        env=child_env,
        **options,
    )


def _adoption_boundary(path: Path | None) -> dict:
    """Capture ownership at the first hook, before a delayed worker can scan history."""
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


def _ensure_adoption(root: Path, namespace: str, entry: dict) -> None:
    """Called under coordinator. Preserve work already requested by older workers."""
    if "adoption" in entry:
        return
    value = entry.get("rollout_path")
    entry["adoption"] = _adoption_boundary(Path(value) if value else None)
    if entry.get("scan_session"):
        cache = _read(root / "scans" / f"{namespace}.json")
        entry["adoption"]["turn_ids"] = sorted(set(cache.get("started", [])) | set(cache.get("completed", [])))


def handle_lifecycle_event(input_json: dict) -> None:
    """Synchronously persist a metadata-only hint, then request a bounded worker."""
    if not isinstance(input_json, dict):
        return
    # Codex descendants share the root session_id but own a different rollout.
    # Main-thread lifecycle state must never adopt a descendant's path or turns.
    if input_json.get("agent_id"):
        return
    event_name = input_json.get("hook_event_name")
    session_id = _identity(input_json.get("session_id"))
    turn_id = _identity(input_json.get("turn_id"))
    if event_name not in _EVENTS or not session_id:
        return
    if event_name not in _SESSION_EVENTS and not turn_id:
        return
    transcript = input_json.get("transcript_path")
    if transcript is not None and not isinstance(transcript, str):
        return
    codex_home = str(get_codex_home().resolve())
    root = _state_root()
    _prepare(root)
    rollout_path = transcript if transcript and Path(transcript).is_absolute() else None
    intake = {
        "codex_home": codex_home,
        "session_id": session_id,
        "turn_ids": [turn_id] if turn_id else [],
        "scan_session": event_name in _SESSION_EVENTS,
        "adoption": _adoption_boundary(Path(rollout_path) if rollout_path else None),
    }
    if rollout_path:
        intake["rollout_path"] = rollout_path
    # Independent immutable records do not need the contended coordinator. Only
    # publish complete records, and retain them until the merged state is durable.
    _write(root / "intake" / f"{time.time_ns():020d}-{uuid.uuid4().hex}.json", intake)
    try:
        with _coordinator(root):
            _drain_intake(root)
            control = _read(root / "control.json")
            if control.get("installation_enabled", True) and _tracing_enabled():
                _start_worker(root)
    except TimeoutError:
        error("Codex lifecycle hint retained; reconciliation deferred")


def _has_intake(root: Path) -> bool:
    with os.scandir(root / "intake") as entries:
        return any(entry.name.endswith(".json") for entry in entries)


def _drain_intake(root: Path, *, deadline: float | None = None) -> None:
    """Merge one bounded metadata batch under coordinator, retaining replayable work."""
    with os.scandir(root / "intake") as entries:
        pending = (Path(entry.path) for entry in entries if entry.name.endswith(".json"))
        for index, path in enumerate(pending):
            if index >= _MAX_INTAKE_PER_PASS or (deadline is not None and time.monotonic() >= deadline):
                break
            _merge_intake(root, path)


def _merge_intake(root: Path, pending: Path) -> None:
    """Commit one hint before removal, safely replaying either write after a crash."""
    hint = _read(pending)
    namespace = _key(hint["codex_home"] + "\0" + hint["session_id"])
    path = root / "sessions" / f"{namespace}.json"
    entry = _read(path)
    if not entry:
        entry = hint
    else:
        entry["turn_ids"] = sorted(set(entry.get("turn_ids", [])) | set(hint["turn_ids"]))
        entry["scan_session"] = entry.get("scan_session", False) or hint["scan_session"]
        if hint.get("rollout_path"):
            entry["rollout_path"] = hint["rollout_path"]
        if "adoption" not in entry:
            _ensure_adoption(root, namespace, entry)
        if hint["adoption"]["observed_at_ms"] < entry["adoption"]["observed_at_ms"]:
            entry["adoption"] = hint["adoption"]
    _write(path, entry)
    control = _read(root / "control.json")
    control["generation"] = int(control.get("generation", 0)) + 1
    _write(root / "control.json", control)
    pending.unlink()


class _Environment:
    """Refresh settings without retaining removed overrides in a long-lived worker."""

    def __init__(self) -> None:
        self.original = dict(os.environ)
        self.applied: set[str] = set()

    def refresh(self) -> None:
        for key in self.applied:
            if key in self.original:
                os.environ[key] = self.original[key]
            else:
                os.environ.pop(key, None)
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
    """Read current settings without passing temporary overrides to a child."""
    environment = _Environment()
    try:
        environment.refresh()
        return env.trace_enabled("codex")
    finally:
        environment.restore()


def _tighten_pending_privacy(root: Path) -> None:
    """Scrub captured payloads once before a tracing-disabled worker exits."""
    for path in (root / "turns").glob("*/*.json"):
        outbox = _read(path)
        if outbox.get("status") == "pending":
            _persist_outbox_policy(path, outbox)


@dataclass(frozen=True)
class _Scan:
    started: set[str]
    completed: set[str]
    pending: bool
    signature: str
    owned: set[str]
    tentative: set[str]


def _tail_digest(stream, offset: int) -> str:
    stream.seek(max(0, offset - 256))
    return hashlib.sha256(stream.read(min(offset, 256))).hexdigest()


def _scan(path: Path, session_id: str, cache_path: Path, adoption: dict) -> _Scan | None:
    """Advance a metadata-only cursor with bounded reads and no raw bytes on disk.

    Oversized lines produce tentative hints only. The strict extractor is the
    authority for session identity, valid JSON, and exact terminal completion.
    """
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            identity = [stat.st_dev, stat.st_ino]
            cache = _read(cache_path)
            if cache.get("adoption") != adoption:
                cache = {}
            owned = set(cache.get("owned", [])) | set(adoption.get("turn_ids", []))
            boundary_offset = int(adoption.get("offset", 0))
            same_history = (
                adoption.get("identity") == identity
                and boundary_offset <= stat.st_size
                and adoption.get("tail") == _tail_digest(stream, boundary_offset)
            )
            offset = int(cache.get("offset", 0))
            if (
                cache.get("identity") != identity
                or offset > stat.st_size
                or cache.get("tail") != _tail_digest(stream, offset)
            ):
                cache = {}
                offset = 0
            started = set(cache.get("started", []))
            completed = set(cache.get("completed", []))
            tentative = set(cache.get("tentative", []))
            current_turn = cache.get("current_turn", "")
            skipping = bool(cache.get("skipping", False))
            consumed = 0
            stream.seek(offset)
            while consumed < _SCAN_BYTES:
                line_start = stream.tell()
                limit = min(_SCAN_LINE_BYTES, _SCAN_BYTES - consumed)
                line = stream.readline(limit)
                if not line:
                    break
                consumed += len(line)
                if not line.endswith(b"\n"):
                    if not skipping and (len(line) < limit or limit < _SCAN_LINE_BYTES):
                        stream.seek(line_start)
                        break
                    skipping = True
                    offset = stream.tell()
                    continue
                offset = stream.tell()
                if skipping:
                    # A large terminal can include an arbitrarily long response.
                    # Do not drop it permanently because discovery is chunked.
                    if current_turn:
                        completed.add(current_turn)
                        if not same_history or offset > boundary_offset:
                            tentative.add(current_turn)
                    skipping = False
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
                    continue
                payload = row["payload"]
                if row.get("type") == "session_meta" and payload.get("id") != session_id:
                    return None
                if row.get("type") != "event_msg":
                    continue
                turn_id = _identity(payload.get("turn_id"))
                # Byte position is authoritative while the adopted prefix is intact.
                # Delayed/replaced rollouts need a valid post-adoption timestamp.
                timestamp = row.get("timestamp")
                observed_after = (
                    offset > boundary_offset
                    if same_history
                    else isinstance(timestamp, str) and handlers._iso_to_ms(timestamp) >= adoption["observed_at_ms"]
                )
                if turn_id and observed_after and payload.get("type") in {"task_started", "task_complete"}:
                    owned.add(turn_id)
                if payload.get("type") == "task_started" and turn_id:
                    started.add(turn_id)
                    current_turn = turn_id
                elif payload.get("type") == "task_complete" and turn_id:
                    completed.add(turn_id)
            tail = _tail_digest(stream, offset)
            updated = {
                "adoption": adoption,
                "identity": identity,
                "offset": offset,
                "tail": tail,
                "started": sorted(started),
                "completed": sorted(completed),
                "owned": sorted(owned),
                "tentative": sorted(tentative),
                "current_turn": current_turn,
                "skipping": skipping,
            }
            if updated != cache:
                _write(cache_path, updated)
            signature = f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"
            return _Scan(started, completed, offset < stat.st_size or skipping, signature, owned, tentative)
    except OSError:
        return None


def _privacy() -> dict[str, bool]:
    return {"prompts": env.log_prompts, "tool_details": env.log_tool_details, "tool_content": env.log_tool_content}


def _redact_outbox(payload: dict, previous: dict[str, bool]) -> dict:
    """Strip text on policy tightening only, preserving already-redacted placeholders."""
    payload = copy.deepcopy(payload)
    current = _privacy()
    tightened = {key for key in current if previous.get(key, True) and not current[key]}
    for resource in payload.get("resourceSpans", []):
        for scope in resource.get("scopeSpans", []):
            for span in scope.get("spans", []):
                attributes = span.get("attributes", [])
                is_tool = any(
                    a.get("key") == "openinference.span.kind" and a.get("value", {}).get("stringValue") == "TOOL"
                    for a in attributes
                )
                for attribute in attributes:
                    key = attribute.get("key", "")
                    policy = ""
                    if key == "input.value":
                        policy = "tool_details" if is_tool else "prompts"
                    elif key == "output.value":
                        policy = "tool_content" if is_tool else "prompts"
                    elif key.startswith(("llm.input_messages.", "llm.output_messages.")) and key.endswith(
                        ".message.content"
                    ):
                        policy = "prompts"
                    value = attribute.get("value", {})
                    if policy in tightened and isinstance(value.get("stringValue"), str):
                        value["stringValue"] = redact_content(False, value["stringValue"])
    return payload


@dataclass
class _PassBudget:
    deadline: float | None
    exports_left: int

    def expired(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def exhausted(self) -> bool:
        return self.exports_left <= 0 or self.expired()

    def claim_export(self) -> bool:
        if self.exhausted():
            return False
        self.exports_left -= 1
        return True


@dataclass(frozen=True)
class _TurnSelection:
    session_id: str
    rollout_path: Path | None
    scan: _Scan | None
    turn_ids: list[str]
    terminal_check_required: set[str]
    adoption: dict
    rejections_path: Path
    rejections: dict


def _select_turns(root: Path, entry: dict, namespace: str) -> _TurnSelection:
    """Combine owned hints, durable outboxes and eligible scan discoveries fairly."""
    session_id = entry["session_id"]
    path_value = entry.get("rollout_path")
    path = (
        Path(path_value)
        if path_value
        else handlers._find_rollout_file(session_id, sessions_root=Path(entry["codex_home"]) / "sessions")
    )
    scan = (
        _scan(path, session_id, root / "scans" / f"{namespace}.json", entry["adoption"]) if path is not None else None
    )
    requested = {_identity(turn) for turn in entry.get("turn_ids", [])}
    for saved in (root / "turns" / namespace).glob("*.json"):
        requested.add(_identity(_read(saved).get("turn_id")))
    requested.discard("")
    terminal_check_required: set[str] = set()
    rejections_path = root / "scans" / f"{namespace}.excluded.json"
    rejections = _read(rejections_path)
    if scan is not None and rejections.get("signature") != scan.signature:
        rejections = {"signature": scan.signature, "turn_ids": []}
    if entry.get("scan_session") and scan is not None:
        candidates = scan.tentative - set(rejections.get("turn_ids", []))
        terminal_check_required = candidates - scan.owned - requested
        requested.update(scan.owned | candidates)
    cursor = _identity(_read(root / "scans" / f"{namespace}.turns.json").get("turn_id"))
    ordered = sorted(requested)
    ordered = [turn for turn in ordered if turn > cursor] + [turn for turn in ordered if turn <= cursor]
    return _TurnSelection(
        session_id, path, scan, ordered, terminal_check_required, entry["adoption"], rejections_path, rejections
    )


@dataclass(frozen=True)
class _PreparedOutbox:
    outbox: dict | None = None
    unresolved: bool = False


def _persist_outbox_policy(path: Path, outbox: dict) -> None:
    """Apply privacy tightening before persisting or retrying a captured payload."""
    previous = outbox.get("privacy", {})
    outbox["payload"] = _redact_outbox(outbox["payload"], previous)
    outbox["privacy"] = {key: previous.get(key, True) and value for key, value in _privacy().items()}
    _write(path, outbox)


def _accept_discovered_terminal(turn: dict, turn_id: str, selection: _TurnSelection) -> bool:
    """Authorize tentative discovery only with the exact validated terminal record."""
    if turn["ownership_prefix_matches"]:
        accepted = turn["terminal_end_offset"] > selection.adoption["offset"]
    else:
        terminal_ms = turn["terminal_event_ms"]
        accepted = terminal_ms is not None and terminal_ms >= selection.adoption["observed_at_ms"]
    if not accepted:
        selection.rejections["turn_ids"].append(turn_id)
        _write(selection.rejections_path, selection.rejections)
    return accepted


def _prepare_outbox(
    outbox_path: Path, turn_id: str, selection: _TurnSelection, environment: _Environment
) -> _PreparedOutbox:
    """Validate terminal ownership, refresh privacy, and durably prepare one payload."""
    outbox = _read(outbox_path)
    if outbox.get("status") == "sent":
        return _PreparedOutbox()
    scan = selection.scan
    if outbox.get("status") == "waiting":
        if scan is not None and outbox.get("signature") == scan.signature:
            return _PreparedOutbox(unresolved=True)
        outbox = {}
    path = selection.rollout_path
    if not outbox and (scan is None or turn_id not in scan.completed or path is None):
        return _PreparedOutbox(unresolved=True)
    environment.refresh()
    if outbox:
        _persist_outbox_policy(outbox_path, outbox)
    if not env.trace_enabled("codex"):
        return _PreparedOutbox(unresolved=True)
    if not outbox:
        assert path is not None
        turn = handlers._extract_turn_from_rollout(
            path,
            turn_id,
            completed_only=True,
            session_id=selection.session_id,
            ownership_boundary=selection.adoption,
        )
        if turn is None:
            if scan is not None and turn_id not in selection.terminal_check_required:
                _write(outbox_path, {"status": "waiting", "turn_id": turn_id, "signature": scan.signature})
            return _PreparedOutbox(unresolved=True)
        if turn_id in selection.terminal_check_required and not _accept_discovered_terminal(turn, turn_id, selection):
            return _PreparedOutbox()
        outbox = {
            "status": "pending",
            "turn_id": turn_id,
            "privacy": _privacy(),
            "payload": handlers._build_turn_payload(selection.session_id, turn_id, turn),
        }
    _persist_outbox_policy(outbox_path, outbox)
    return _PreparedOutbox(outbox)


def _deliver_outbox(
    root: Path, outbox_path: Path, outbox: dict, cursor_path: Path, budget: _PassBudget, environment: _Environment
) -> bool:
    """Return whether delivery remains unresolved, retaining IDs until acknowledged."""
    if not budget.claim_export():
        return True
    # Advance before transport so a crash or transport exception also leaves a
    # fair starting point for the next reconciler, rather than a failing prefix.
    turn_id = outbox["turn_id"]
    _write(cursor_path, {"turn_id": turn_id})
    with _transport(root):
        environment.refresh()
        _persist_outbox_policy(outbox_path, outbox)
        if not env.trace_enabled("codex"):
            return True
        with _coordinator(root):
            installation_enabled = _read(root / "control.json").get("installation_enabled", True)
        if installation_enabled and send_span_to_backend(outbox["payload"]):
            _write(outbox_path, {"status": "sent", "turn_id": turn_id})
            return False
    return True


def _reconcile_session(root: Path, entry: dict, environment: _Environment, budget: _PassBudget) -> bool:
    """Return whether this session has incomplete or unacknowledged requested work."""
    session_id = _identity(entry.get("session_id"))
    if not session_id:
        return False
    codex_home = entry.get("codex_home")
    if not isinstance(codex_home, str) or not Path(codex_home).is_absolute():
        raise ValueError("Invalid Codex home in lifecycle state")
    namespace = _key(codex_home + "\0" + session_id)
    with FileLock(root / "locks" / f"{namespace}.lock", timeout=_LOCK_SECONDS, break_on_timeout=False):
        if "adoption" not in entry:
            with _coordinator(root):
                entry_path = root / "sessions" / f"{namespace}.json"
                entry = _read(entry_path)
                _ensure_adoption(root, namespace, entry)
                _write(entry_path, entry)
        selection = _select_turns(root, entry, namespace)
        unresolved = selection.scan.pending if selection.scan is not None else True
        cursor_path = root / "scans" / f"{namespace}.turns.json"
        for turn_id in selection.turn_ids:
            if budget.exhausted():
                return True
            outbox_path = root / "turns" / namespace / f"{_key(turn_id)}.json"
            if turn_id in selection.terminal_check_required:
                # Eligibility extraction can consume the pass deadline too.
                _write(cursor_path, {"turn_id": turn_id})
            prepared = _prepare_outbox(outbox_path, turn_id, selection, environment)
            unresolved = prepared.unresolved or unresolved
            if prepared.outbox is not None:
                unresolved = (
                    _deliver_outbox(root, outbox_path, prepared.outbox, cursor_path, budget, environment) or unresolved
                )
        return unresolved


def reconcile_pending(*, state_root: Path | None = None, timeout_seconds: float = _WORKER_SECONDS) -> None:
    """Run at most one bounded reconciler. Timeout retains pending hints and outbox."""
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    root = state_root if state_root is not None else _state_root()
    _prepare(root)
    lifetime = _lifetime(root)
    with _coordinator(root):
        try:
            lifetime.__enter__()
        except TimeoutError:
            return
        covered_generation = _generation(root)
    environment = _Environment()
    released = False
    cycle_generation: int | None = None
    remaining: deque[Path] = deque()
    unresolved = False
    try:
        while True:
            environment.refresh()
            if not env.trace_enabled("codex"):
                _tighten_pending_privacy(root)
                return
            with _coordinator(root):
                _drain_intake(root, deadline=deadline if timeout_seconds > 0 else None)
                generation = _generation(root)
                if cycle_generation != generation or not remaining:
                    cycle_generation = generation
                    cursor = _read(root / "control.json").get("session_cursor", "")
                    entries = sorted((root / "sessions").glob("*.json"))
                    remaining = deque(
                        [path for path in entries if path.name > cursor]
                        + [path for path in entries if path.name <= cursor]
                    )
                    unresolved = False
            budget = _PassBudget(deadline if timeout_seconds > 0 else None, _MAX_EXPORTS_PER_PASS)
            last_entry = None
            for _ in range(_MAX_SESSIONS_PER_PASS):
                if not remaining or budget.exhausted():
                    break
                entry_path = remaining.popleft()
                last_entry = entry_path.name
                try:
                    with _coordinator(root):
                        entry = _read(entry_path)
                    unresolved = _reconcile_session(root, entry, environment, budget) or unresolved
                except (OSError, ValueError, TimeoutError):
                    error("Codex reconciliation deferred: state or rollout unavailable")
                    unresolved = True
            with _coordinator(root):
                intake_pending = _has_intake(root)
                if last_entry is not None:
                    control = _read(root / "control.json")
                    control["session_cursor"] = last_entry
                    _write(root / "control.json", control)
                current_generation = _generation(root)
                cycle_complete = not remaining and cycle_generation == current_generation
                if cycle_complete:
                    covered_generation = current_generation
                expired = time.monotonic() >= deadline
                disabled = not _read(root / "control.json").get("installation_enabled", True)
                if expired or disabled or (cycle_complete and not unresolved and not intake_pending):
                    # Keep final generation check, lifetime release and any handoff
                    # atomic against enqueue. Visited retries do not chain workers.
                    lifetime.__exit__(None, None, None)
                    released = True
                    if (
                        expired
                        and not disabled
                        and (intake_pending or current_generation != covered_generation)
                        and _tracing_enabled()
                    ):
                        # Do not make transient settings overrides the next worker's
                        # inherited defaults when the settings are later removed.
                        environment.restore()
                        _start_worker(root)
                    return
            time.sleep(min(_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    finally:
        environment.restore()
        if not released:
            with _coordinator(root):
                lifetime.__exit__(None, None, None)


def main() -> None:
    """Installed synchronous hook entry point. Never echo hook text or unknown fields."""
    try:
        handle_lifecycle_event(json.load(sys.stdin))
    except (OSError, ValueError, TypeError, TimeoutError):
        error("Codex lifecycle hint could not be queued")


def worker_main() -> None:
    try:
        reconcile_pending()
    except (OSError, ValueError, TypeError, TimeoutError):
        error("Codex lifecycle reconciliation deferred")


def reconcile_main() -> None:
    """Explicit bounded recovery, including work left by a killed or timed-out worker."""
    worker_main()


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker_main()
    else:
        main()
