"""Kiro CLI adapter — session resolution, init, GC, and session-data mining.

Kiro CLI provides KIRO_SESSION_ID as an env var on every hook invocation
(also echoed in the stdin payload as session_id). State files are keyed by
this UUID; no PID fallback needed because session_id is stable across all
hooks of one CLI run.

This module also exposes helpers for reading per-session data used to enrich
LLM spans. CLI 2.x uses `~/.kiro/sessions/cli/<session_id>.json`; CLI 3.x
uses a workspace-hash/session-id directory containing `session.json` and
`messages.jsonl`. All session reads are fail-soft.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from core.common import StateManager, env, get_timestamp_ms, log, redirect_stderr_to_log_file
from core.constants import HARNESSES, STATE_BASE_DIR
from tracing.kiro.constants import HARNESS_NAME, KIRO_SESSIONS_DIR, KIRO_V3_SESSIONS_DIR

# --- Module-level constants derived from HARNESSES ---
_HARNESS = HARNESSES["kiro"]
SERVICE_NAME = _HARNESS["service_name"]  # "kiro"
SCOPE_NAME = _HARNESS["scope_name"]  # "arize-kiro-plugin"
STATE_DIR: Path = STATE_BASE_DIR / _HARNESS["state_subdir"]  # ~/.arize/harness/state/kiro
_SIDECAR_RETRY_SECS = 1.0
_SIDECAR_POLL_INTERVAL = 0.1
_V3_USAGE_RETRY_SECS = 5.0

# Route hook stderr to a per-harness log file unless ARIZE_LOG_FILE is set.
os.environ.setdefault("ARIZE_LOG_FILE", str(_HARNESS["default_log_file"]))
redirect_stderr_to_log_file()


def check_requirements() -> bool:
    """Return True if env.trace_enabled. Create STATE_DIR if so."""
    if not env.trace_enabled(SERVICE_NAME):
        return False
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return True


def resolve_session(input_json: dict) -> StateManager:
    """Build a StateManager keyed off the Kiro session UUID.

    Order: payload.session_id → KIRO_SESSION_ID env → "unknown-<pid>".
    The fallback is a last-resort guard so we never crash; it logs a warning.
    """
    key = input_json.get("session_id") or os.environ.get("KIRO_SESSION_ID", "")
    if not key:
        key = f"unknown-{os.getpid()}"
        log(f"resolve_session: no session_id in payload or env; using {key}")

    state_file = STATE_DIR / f"state_{key}.json"
    lock_path = STATE_DIR / f".lock_{key}"

    sm = StateManager(state_dir=STATE_DIR, state_file=state_file, lock_path=lock_path)
    sm.init_state()
    return sm


def ensure_session_initialized(state: StateManager, input_json: dict) -> None:
    """Idempotent session initialization.

    On first call, populate session_id (Kiro's UUID — preserves correlation),
    session_start_time, project_name, trace_count, tool_count, user_id.
    Subsequent calls are no-ops.
    """
    if state.get("session_id") is not None:
        return

    # Preserve Kiro's payload UUID as the Arize session.id. This is what lets
    # users find a Kiro session in Arize. NEVER substitute a fresh trace ID.
    session_id = input_json.get("session_id") or os.environ.get("KIRO_SESSION_ID") or ""

    project_name = env.project_name_for(SERVICE_NAME)
    if not project_name:
        cwd = input_json.get("cwd", "") or os.getcwd()
        project_name = os.path.basename(cwd) if cwd else HARNESS_NAME

    state.set("session_id", session_id)
    state.set("session_start_time", str(get_timestamp_ms()))
    state.set("project_name", project_name)
    state.set("trace_count", "0")
    state.set("tool_count", "0")
    state.set("user_id", env.get_user_id(SERVICE_NAME) or "")

    log(f"Session initialized: {session_id} (project={project_name})")


def gc_stale_state_files() -> None:
    """Remove state and lock files older than 24h. Mirrors the gemini pattern."""
    if not STATE_DIR.is_dir():
        return
    cutoff = time.time() - 86400
    for f in STATE_DIR.glob("state_*.json"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
                lock = STATE_DIR / f".lock_{f.stem.replace('state_', '', 1)}"
                lock.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Session sidecar mining
# ---------------------------------------------------------------------------


def load_session_sidecar(
    session_id: str,
    turn_id: str | None = None,
    after_turn_id: str | None = None,
    retry_secs: float | None = None,
    turn_offset: int | None = None,
) -> dict | None:
    """Load session enrichment data from Kiro CLI 2.x or 3.x storage.

    CLI 2.x writes a JSON sidecar. CLI 3.x writes `session.json` and
    `messages.jsonl` below a workspace-hash/session-id directory. V3 may
    append usage after Stop fires, so retain the response/model immediately
    and poll briefly for usage. All paths are best-effort and fail-soft.
    """
    if not session_id:
        return None

    # The V3 outbox passes an explicit timeout so its detached worker can
    # wait until the job's grace deadline, including while the session folder
    # itself is still being created.
    if retry_secs is not None:
        return _load_v3_session_with_retry(None, session_id, turn_id, after_turn_id, retry_secs, turn_offset)

    v3_dir = _find_v3_session_dir(session_id)
    if v3_dir is not None:
        return _load_v3_session_with_retry(v3_dir, session_id, turn_id, after_turn_id, turn_offset=turn_offset)

    v2_path = KIRO_SESSIONS_DIR / f"{session_id}.json"
    deadline = time.monotonic() + _SIDECAR_RETRY_SECS
    last_exc: Exception | None = None
    while True:
        try:
            data = json.loads(v2_path.read_text())
            if isinstance(data, dict):
                # Stop retrying once metering data has been flushed.
                turns = data.get("session_state", {}).get("conversation_metadata", {}).get("user_turn_metadatas", [])
                if turns and isinstance(turns[-1], dict) and turns[-1].get("metering_usage"):
                    return data
                v2_data = data
            else:
                v2_data = None
        except (OSError, json.JSONDecodeError) as exc:
            last_exc = exc
            v2_data = None

        if time.monotonic() >= deadline:
            break
        time.sleep(_SIDECAR_POLL_INTERVAL)

    # Legacy v2 sidecars remain supported, including sessions that have no
    # metering data yet.
    if v2_data is not None:
        return v2_data

    if last_exc:
        log(f"session data load failed for {session_id}: {last_exc!r}")
    return None


def _load_v3_session_with_retry(
    session_dir: Path | None,
    session_id: str,
    turn_id: str | None = None,
    after_turn_id: str | None = None,
    retry_secs: float | None = None,
    turn_offset: int | None = None,
) -> dict | None:
    timeout = _V3_USAGE_RETRY_SECS if retry_secs is None else max(0.0, retry_secs)
    deadline = time.monotonic() + timeout
    v3_data: dict | None = None
    last_exc: Exception | None = None
    while True:
        try:
            current_dir = session_dir or _find_v3_session_dir(session_id)
            if current_dir is not None:
                v3_data = _load_v3_session(current_dir, session_id, turn_id, after_turn_id, turn_offset)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            last_exc = exc
        if is_v3_session_data_complete(v3_data):
            return v3_data
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_SIDECAR_POLL_INTERVAL, remaining))
    if v3_data is None and last_exc:
        log(f"V3 session data load failed for {session_id}: {last_exc!r}")
    return v3_data


def is_v3_session_data_complete(session_data: dict | None) -> bool:
    """Whether the selected V3 turn has its assistant, usage, and end records."""
    return bool(
        isinstance(session_data, dict)
        and session_data.get("_kiro_v3")
        and session_data.get("_kiro_assistant_found")
        and session_data.get("_kiro_usage_summary_found")
        and session_data.get("_kiro_turn_end_found")
    )


def _find_v3_session_dir(session_id: str) -> Path | None:
    """Find a V3 session directory without assuming its workspace hash."""
    if Path(session_id).name != session_id or session_id in ("", ".", ".."):
        return None
    try:
        for workspace_dir in KIRO_V3_SESSIONS_DIR.iterdir():
            if not workspace_dir.is_dir():
                continue
            session_dir = workspace_dir / session_id
            if session_dir.is_dir():
                return session_dir
    except OSError:
        pass
    return None


def is_v3_session(session_id: str) -> bool:
    """Whether this session has the local V3 session directory layout."""
    return _find_v3_session_dir(session_id) is not None


def latest_v3_turn_id(session_id: str) -> str | None:
    """Return the newest assistant turn currently written for a V3 session."""
    session_dir = _find_v3_session_dir(session_id)
    if session_dir is None:
        return None
    session = json.loads((session_dir / "session.json").read_text())
    if not isinstance(session, dict) or session.get("id") != session_id:
        return None
    turn_ids = _v3_assistant_turn_ids(session_dir)
    return turn_ids[-1] if turn_ids else None


def _load_v3_session(
    session_dir: Path,
    session_id: str,
    turn_id: str | None = None,
    after_turn_id: str | None = None,
    turn_offset: int | None = None,
) -> dict:
    """Normalize Kiro CLI V3 files into the v2 enrichment shape."""
    session = json.loads((session_dir / "session.json").read_text())
    if not isinstance(session, dict) or session.get("id") != session_id:
        raise ValueError("V3 session metadata does not match requested session")

    records: list[tuple[dict, dict]] = []
    messages_path = session_dir / "messages.jsonl"
    for line in messages_path.read_text().splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue  # Kiro may be appending the final line concurrently.
        payload = row.get("payload") if isinstance(row, dict) else None
        if isinstance(payload, dict):
            records.append((row, payload))

    assistant_turns = [
        (row, payload)
        for row, payload in records
        if payload.get("type") == "assistant" and payload.get("operationType") == "Say"
    ]
    assistant_turn_ids = list(
        dict.fromkeys(
            payload.get("turnId")
            for _, payload in assistant_turns
            if isinstance(payload.get("turnId"), str) and payload.get("turnId")
        )
    )
    if turn_id:
        selected_turn_id = turn_id
    elif after_turn_id:
        try:
            previous_index = assistant_turn_ids.index(after_turn_id)
        except ValueError:
            # Without the boundary turn, choosing the latest record could
            # silently attach a previous turn's response to this span.
            selected_turn_id = None
        else:
            next_index = previous_index + 1 + (turn_offset or 0)
            selected_turn_id = assistant_turn_ids[next_index] if next_index < len(assistant_turn_ids) else None
    elif turn_offset is not None:
        selected_turn_id = assistant_turn_ids[turn_offset] if turn_offset < len(assistant_turn_ids) else None
    else:
        selected_turn_id = assistant_turn_ids[0] if assistant_turn_ids else None
    selected_assistant = next(
        (payload for _, payload in reversed(assistant_turns) if payload.get("turnId") == selected_turn_id),
        None,
    )
    response = _v3_content_text(selected_assistant.get("content")) if selected_assistant else ""

    # Keep Kiro's selected model ID; use the Reasoning model ID if absent.
    model_id = session.get("modelId") or ""
    for _, payload in reversed(records):
        if payload.get("type") == "assistant" and payload.get("turnId") == selected_turn_id:
            model_id = model_id or payload.get("reasoningModelId") or ""
            if model_id:
                break

    summaries = [
        payload
        for _, payload in records
        if payload.get("type") == "usage_summary" and payload.get("turnId") == selected_turn_id
    ]
    turn_end_found = any(
        payload.get("type") == "turn_end" and payload.get("turnId") == selected_turn_id for _, payload in records
    )
    turn: dict[str, Any] = {"metering_usage": []}
    elapsed_ms = None
    if summaries:
        summary = summaries[-1]
        elapsed_ms = summary.get("elapsedTime")
        prompt_summaries = summary.get("promptTurnSummaries")
        if isinstance(prompt_summaries, list):
            for item in prompt_summaries:
                if isinstance(item, dict) and isinstance(item.get("usage"), (int, float)):
                    turn["metering_usage"].append(
                        {"value": item["usage"], "unit": item.get("unit"), "unit_plural": item.get("unitPlural")}
                    )
    if isinstance(elapsed_ms, (int, float)) and elapsed_ms >= 0:
        whole_ms = int(elapsed_ms)
        turn["turn_duration"] = {"secs": whole_ms // 1000, "nanos": (whole_ms % 1000) * 1_000_000}

    normalized = {
        "session_state": {
            "agent_name": _v3_agent_name(session),
            "rts_model_state": {"model_info": {"model_id": model_id}} if model_id else {},
            "conversation_metadata": {"user_turn_metadatas": [turn]},
        },
        "_kiro_v3": True,
        "_kiro_assistant_response": response,
        "_kiro_assistant_found": selected_assistant is not None,
        "_kiro_usage_summary_found": bool(summaries),
        "_kiro_turn_end_found": turn_end_found,
        "_kiro_turn_id": selected_turn_id,
    }
    return normalized


def _v3_assistant_turn_ids(session_dir: Path) -> list[str]:
    """Return assistant turn IDs in first-seen order from a V3 message log."""
    turn_ids: list[str] = []
    seen: set[str] = set()
    for line in (session_dir / "messages.jsonl").read_text().splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = row.get("payload") if isinstance(row, dict) else None
        turn_id = payload.get("turnId") if isinstance(payload, dict) else None
        if (
            isinstance(payload, dict)
            and payload.get("type") == "assistant"
            and payload.get("operationType") == "Say"
            and isinstance(turn_id, str)
            and turn_id
            and turn_id not in seen
        ):
            seen.add(turn_id)
            turn_ids.append(turn_id)
    return turn_ids


def _v3_agent_name(session: dict) -> str:
    meta = session.get("_meta")
    kiro_meta = meta.get("kiro") if isinstance(meta, dict) else None
    agent_name = kiro_meta.get("agentMode") if isinstance(kiro_meta, dict) else None
    return agent_name if isinstance(agent_name, str) else ""


def _v3_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces = []
        for item in content:
            if isinstance(item, str):
                pieces.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    pieces.append(text)
        return "".join(pieces)
    return ""


def extract_sidecar_attrs(sidecar: dict | None, turn_index: int = -1) -> dict[str, Any]:
    """Distill enrichment span attributes from a sidecar.

    `turn_index = -1` selects the most recent completed turn.

    Returns a dict of attribute name → value for any fields that are
    present and meaningful. Token counts of 0 are treated as unknown
    and omitted. Cost is the sum of metering values, attached only when
    > 0. Always fail-soft — silently skip missing or malformed branches.
    """
    out: dict[str, Any] = {}
    if not isinstance(sidecar, dict):
        return out

    state = sidecar.get("session_state")
    if not isinstance(state, dict):
        return out

    agent_name = state.get("agent_name")
    if isinstance(agent_name, str) and agent_name:
        out["kiro.agent_name"] = agent_name

    rts = state.get("rts_model_state")
    if isinstance(rts, dict):
        model_info = rts.get("model_info")
        if isinstance(model_info, dict):
            model_id = model_info.get("model_id")
            if isinstance(model_id, str) and model_id:
                out["llm.model_name"] = model_id
        ctx_pct = rts.get("context_usage_percentage")
        if isinstance(ctx_pct, (int, float)):
            out["kiro.context_usage_percentage"] = float(ctx_pct)

    conv_meta = state.get("conversation_metadata")
    if not isinstance(conv_meta, dict):
        return out
    turns = conv_meta.get("user_turn_metadatas")
    if not isinstance(turns, list) or not turns:
        return out
    try:
        turn = turns[turn_index]
    except IndexError:
        return out
    if not isinstance(turn, dict):
        return out

    in_tok = turn.get("input_token_count")
    out_tok = turn.get("output_token_count")
    if isinstance(in_tok, int) and in_tok > 0:
        out["llm.token_count.prompt"] = in_tok
    if isinstance(out_tok, int) and out_tok > 0:
        out["llm.token_count.completion"] = out_tok
    if isinstance(in_tok, int) and in_tok > 0 and isinstance(out_tok, int) and out_tok > 0:
        out["llm.token_count.total"] = in_tok + out_tok

    metering = turn.get("metering_usage")
    if isinstance(metering, list) and metering:
        out["kiro.metering_usage"] = json.dumps(metering)
        cost = 0.0
        for entry in metering:
            if isinstance(entry, dict):
                v = entry.get("value")
                if isinstance(v, (int, float)):
                    cost += float(v)
        if cost > 0:
            out["kiro.cost.credits"] = cost

    duration = turn.get("turn_duration")
    if isinstance(duration, dict):
        secs = duration.get("secs")
        nanos = duration.get("nanos")
        if isinstance(secs, int) and isinstance(nanos, int):
            out["kiro.turn_duration_ms"] = secs * 1000 + nanos // 1_000_000

    return out
