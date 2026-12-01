"""Kiro CLI hook handlers — dispatches by hook_event_name.

Span model:
- agentSpawn:        init session state (no span)
- userPromptSubmit:  start a turn — generate trace_id + span_id, save raw
                     prompt + start_ms (no span emitted yet — deferred root)
- preToolUse:        push tool-state with span_id + start_ms (no span yet)
- postToolUse:       pop matching tool-state, build TOOL span, emit
- stop:              emit the LLM span from the payload (V2) or defer V3
                     until Kiro has flushed its session record
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Any

from core.common import (
    FileLock,
    StateManager,
    build_span,
    env,
    generate_span_id,
    generate_trace_id,
    get_timestamp_ms,
    log,
    redact_content,
    send_span,
)
from tracing.kiro.hooks import outbox
from tracing.kiro.hooks.adapter import (
    SCOPE_NAME,
    SERVICE_NAME,
    check_requirements,
    ensure_session_initialized,
    extract_sidecar_attrs,
    gc_stale_state_files,
    is_v3_session,
    is_v3_session_data_complete,
    latest_v3_turn_id,
    load_session_sidecar,
    resolve_session,
)

# ---------------------------------------------------------------------------
# Event handlers
# ---------------------------------------------------------------------------

_OUTBOX_WORKER_ENV = "ARIZE_KIRO_OUTBOX_WORKER"
_V3_FLUSH_GRACE_SECS = 10.0


def _handle_agent_spawn(input_json: dict, state: StateManager) -> None:
    ensure_session_initialized(state, input_json)
    _capture_v3_turn_baseline(state, force=True)


def _capture_v3_turn_baseline(state: StateManager, *, force: bool) -> None:
    session_id = state.get("session_id") or ""
    if not is_v3_session(session_id):
        return
    try:
        latest_turn_id = latest_v3_turn_id(session_id)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        log(f"sessionStart: could not capture V3 turn baseline: {exc!r}")
        return

    baseline_trace_count = state.get("v3_session_start_trace_count")
    baseline_turn_id = state.get("v3_session_start_turn_id") or ""
    should_refresh = baseline_trace_count is None or (latest_turn_id and latest_turn_id != baseline_turn_id)
    if force and latest_turn_id:
        should_refresh = True
    elif force and baseline_trace_count is None:
        # The session folder can exist before Kiro writes messages.jsonl. Keep
        # a zero-turn baseline until a later prompt can observe the last turn.
        should_refresh = True
    if should_refresh:
        state.set("v3_session_start_turn_id", latest_turn_id or "")
        state.set("v3_session_start_trace_count", state.get("trace_count") or "0")


def _handle_session_end(input_json: dict, state: StateManager) -> None:
    del input_json, state  # SessionEnd is a queue-drain opportunity, not a span event.
    log("sessionEnd: checking pending V3 turn spans")


def _handle_user_prompt_submit(input_json: dict, state: StateManager) -> None:
    ensure_session_initialized(state, input_json)
    _capture_v3_turn_baseline(state, force=False)
    state.increment("trace_count")

    trace_id = generate_trace_id()
    span_id = generate_span_id()
    state.set("pending_turn_trace_id", trace_id)
    state.set("pending_turn_span_id", span_id)
    state.set("pending_turn_start_ms", str(get_timestamp_ms()))
    # Store RAW prompt; redact at emit (in _handle_stop)
    state.set("pending_turn_prompt", input_json.get("prompt", "") or "")


def _handle_pre_tool_use(input_json: dict, state: StateManager) -> None:
    ensure_session_initialized(state, input_json)
    state.increment("tool_count")
    tool_count = state.get("tool_count") or "?"

    span_id = generate_span_id()
    start_ms = get_timestamp_ms()
    slot = f"tool_pending_{tool_count}"
    state.set(slot + "_span_id", span_id)
    state.set(slot + "_start_ms", str(start_ms))
    state.set(slot + "_tool_name", input_json.get("tool_name", "") or "")
    # Store RAW tool_input as JSON; redact at emit (in postToolUse)
    state.set(slot + "_tool_input", json.dumps(input_json.get("tool_input", {})))


def _handle_post_tool_use(input_json: dict, state: StateManager) -> None:
    ensure_session_initialized(state, input_json)
    tool_count = state.get("tool_count") or "0"
    slot = f"tool_pending_{tool_count}"

    pending_span_id = state.get(slot + "_span_id")
    if not pending_span_id:
        log(f"postToolUse: no pending tool slot at tool_count={tool_count}; emitting orphan span")
        pending_span_id = generate_span_id()
        start_ms = get_timestamp_ms()
        tool_name = input_json.get("tool_name", "") or ""
        tool_input_raw = input_json.get("tool_input", {})
    else:
        start_ms = int(state.get(slot + "_start_ms") or get_timestamp_ms())
        tool_name = state.get(slot + "_tool_name") or input_json.get("tool_name", "") or ""
        tool_input_raw_json = state.get(slot + "_tool_input") or "{}"
        tool_input_raw = json.loads(tool_input_raw_json)

    end_ms = get_timestamp_ms()
    tool_response_raw = input_json.get("tool_response", {})

    # Build attrs — redact at emit
    redacted_input = redact_content(env.log_tool_content, json.dumps(tool_input_raw))
    redacted_output = redact_content(env.log_tool_content, json.dumps(tool_response_raw))
    description = ""
    if isinstance(tool_input_raw, dict):
        description = tool_input_raw.get("__tool_use_purpose", "") or ""

    parent_span_id = state.get("pending_turn_span_id") or ""
    trace_id = state.get("pending_turn_trace_id") or generate_trace_id()
    session_id = state.get("session_id") or ""

    attrs: dict[str, Any] = {
        "session.id": session_id,
        "openinference.span.kind": "TOOL",
        "tool.name": tool_name,
        "input.value": redacted_input,
        "output.value": redacted_output,
    }
    if description:
        attrs["tool.description"] = description
    user_id = state.get("user_id") or ""
    if user_id:
        attrs["user.id"] = user_id
    project_name = state.get("project_name") or ""
    if project_name:
        attrs["project.name"] = project_name

    span = build_span(
        f"Tool: {tool_name}" if tool_name else "Tool",
        "TOOL",
        pending_span_id,
        trace_id,
        parent_span_id,
        start_ms,
        end_ms,
        attrs,
        SERVICE_NAME,
        SCOPE_NAME,
    )
    send_span(span)
    log(f"postToolUse: emitted TOOL span {pending_span_id}")

    # Clear the pending slot
    for suffix in ("_span_id", "_start_ms", "_tool_name", "_tool_input"):
        state.set(slot + suffix, "")


def _handle_stop(input_json: dict, state: StateManager) -> None:
    ensure_session_initialized(state, input_json)
    session_id = state.get("session_id") or ""
    if is_v3_session(session_id):
        payload_turn_id = input_json.get("turnId") or input_json.get("turn_id")
        turn_id = payload_turn_id if isinstance(payload_turn_id, str) else ""
        baseline_trace_count = state.get("v3_session_start_trace_count")
        baseline_turn_id = state.get("v3_session_start_turn_id")
        turn_offset = None
        if not turn_id and baseline_trace_count is not None:
            try:
                turn_offset = max(0, int(state.get("trace_count") or "0") - int(baseline_trace_count) - 1)
            except (TypeError, ValueError):
                turn_offset = None
        after_turn_id = (
            ""
            if turn_id
            else (
                (baseline_turn_id or "")
                if baseline_trace_count is not None
                else (state.get("last_queued_v3_turn_id") or "")
            )
        )
        if not state.get("pending_turn_span_id") and turn_id and state.get("last_queued_v3_turn_id") == turn_id:
            log(f"stop: ignoring duplicate V3 Stop for turn {turn_id}")
            return
        job = {
            "version": 1,
            "session_id": session_id,
            "turn_id": turn_id,
            "after_turn_id": after_turn_id,
            "turn_offset": turn_offset,
            "trace_id": state.get("pending_turn_trace_id") or generate_trace_id(),
            "span_id": state.get("pending_turn_span_id") or generate_span_id(),
            "start_ms": state.get("pending_turn_start_ms") or str(get_timestamp_ms()),
            "end_ms": str(get_timestamp_ms()),
            "prompt": redact_content(env.log_prompts, state.get("pending_turn_prompt") or ""),
            "prompt_redacted": True,
            "assistant_response": (
                redact_content(env.log_prompts, input_json.get("assistant_response", "") or "")
                if input_json.get("assistant_response")
                else ""
            ),
            "assistant_response_redacted": bool(input_json.get("assistant_response")),
            "log_prompts": env.log_prompts,
            "project_name": state.get("project_name") or "",
            "user_id": state.get("user_id") or "",
            "trace_count": state.get("trace_count") or "?",
            "created_at": time.time(),
            "attempts": 0,
            "next_attempt_at": 0,
        }
        try:
            outbox.enqueue(job)
        except Exception as exc:  # noqa: BLE001 — never block Kiro on local queue errors
            log(f"stop: could not persist V3 span to outbox: {exc!r}; attempting inline emit")
            sidecar = load_session_sidecar(
                session_id,
                turn_id=turn_id or None,
                after_turn_id=after_turn_id or None,
                turn_offset=turn_offset,
            )
            _emit_stop_job(job, sidecar)
        else:
            if turn_id:
                _remember_last_queued_v3_turn(state, turn_id, job["trace_count"])
            _clear_pending_turn(state)
            _schedule_outbox_worker()
            log(f"stop: queued V3 turn span {job['span_id']} in {outbox.outbox_dir()}")
        return

    job = {
        "session_id": session_id,
        "trace_id": state.get("pending_turn_trace_id") or generate_trace_id(),
        "span_id": state.get("pending_turn_span_id") or generate_span_id(),
        "start_ms": state.get("pending_turn_start_ms") or str(get_timestamp_ms()),
        "end_ms": str(get_timestamp_ms()),
        "prompt": state.get("pending_turn_prompt") or "",
        "assistant_response": input_json.get("assistant_response", "") or "",
        "project_name": state.get("project_name") or "",
        "user_id": state.get("user_id") or "",
        "trace_count": state.get("trace_count") or "?",
    }
    _emit_stop_job(job, load_session_sidecar(session_id))
    _clear_pending_turn(state)


def _emit_stop_job(job: dict, session_data: dict | None) -> bool:
    """Build and send a turn span from a V2 hook or a persisted V3 job."""
    stored_response = job.get("assistant_response") or ""
    raw_response = stored_response or (
        session_data.get("_kiro_assistant_response", "") if isinstance(session_data, dict) else ""
    )
    log_prompts = job.get("log_prompts", env.log_prompts)
    redacted_input = (
        job.get("prompt", "") or ""
        if job.get("prompt_redacted")
        else redact_content(log_prompts, job.get("prompt", "") or "")
    )
    redacted_output = (
        stored_response
        if stored_response and job.get("assistant_response_redacted")
        else redact_content(log_prompts, raw_response or "")
    )
    output_messages = [{"message.role": "assistant", "message.content": redacted_output}]

    attrs: dict[str, Any] = {
        "session.id": job.get("session_id", ""),
        "openinference.span.kind": "LLM",
        "trace.number": job.get("trace_count", "?"),
        "input.value": redacted_input,
        "output.value": redacted_output,
        "llm.output_messages": json.dumps(output_messages),
    }
    if job.get("project_name"):
        attrs["project.name"] = job["project_name"]
    if job.get("user_id"):
        attrs["user.id"] = job["user_id"]
    attrs.update(extract_sidecar_attrs(session_data, turn_index=-1))

    span = build_span(
        f"Turn {job.get('trace_count', '?')}",
        "LLM",
        job["span_id"],
        job["trace_id"],
        "",
        int(job.get("start_ms") or get_timestamp_ms()),
        int(job.get("end_ms") or get_timestamp_ms()),
        attrs,
        SERVICE_NAME,
        SCOPE_NAME,
    )
    sent = send_span(span)
    if sent:
        log(f"stop: emitted LLM span {job['span_id']}")
    return sent


def _clear_pending_turn(state: StateManager) -> None:
    for key in ("pending_turn_trace_id", "pending_turn_span_id", "pending_turn_start_ms", "pending_turn_prompt"):
        state.set(key, "")


def _remember_last_queued_v3_turn(state: StateManager, turn_id: str, trace_count: Any) -> None:
    """Advance the session cursor without letting an older worker move it back."""
    try:
        new_count = int(trace_count)
    except (TypeError, ValueError):
        new_count = None
    try:
        previous_count = int(state.get("last_queued_v3_trace_count") or "")
    except (TypeError, ValueError):
        previous_count = None
    if new_count is not None and previous_count is not None and new_count < previous_count:
        return
    state.set("last_queued_v3_turn_id", turn_id)
    if new_count is not None:
        state.set("last_queued_v3_trace_count", str(new_count))


def _drain_outbox() -> None:
    """Send due V3 turn jobs, retaining failed jobs for a later hook retry."""
    now = time.time()
    for path in outbox.pending_paths():
        try:
            with FileLock(path.with_suffix(".lock"), timeout=0.05, break_on_timeout=False):
                if not path.exists():
                    continue
                try:
                    job = outbox.read(path)
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    invalid_path = path.with_suffix(".invalid")
                    path.replace(invalid_path)
                    log(f"outbox: quarantined invalid job {path.name}: {exc!r}")
                    continue
                if not isinstance(job, dict) or float(job.get("next_attempt_at", 0)) > now:
                    continue
                try:
                    created_at = float(job.get("created_at", now))
                except (TypeError, ValueError):
                    created_at = now
                grace_deadline = created_at + _V3_FLUSH_GRACE_SECS
                remaining_grace = max(0.0, grace_deadline - time.time())
                session_data = load_session_sidecar(
                    job.get("session_id", ""),
                    turn_id=job.get("turn_id") or None,
                    after_turn_id=job.get("after_turn_id") or None,
                    retry_secs=remaining_grace,
                    turn_offset=job.get("turn_offset"),
                )
                if not is_v3_session_data_complete(session_data):
                    log(
                        f"outbox: V3 turn data incomplete after grace period; sending partial span {job.get('span_id', '')}"
                    )
                resolved_turn_id = session_data.get("_kiro_turn_id") if isinstance(session_data, dict) else None
                if isinstance(resolved_turn_id, str) and resolved_turn_id:
                    if job.get("turn_id") != resolved_turn_id:
                        job["turn_id"] = resolved_turn_id
                        outbox.write_locked(path, job)
                    state = resolve_session({"session_id": job.get("session_id", "")})
                    _remember_last_queued_v3_turn(state, resolved_turn_id, job.get("trace_count", "?"))
                if _emit_stop_job(job, session_data):
                    path.unlink(missing_ok=True)
                    log(f"outbox: delivered turn span {job.get('span_id', '')}")
                else:
                    attempts = int(job.get("attempts", 0)) + 1
                    job["attempts"] = attempts
                    job["next_attempt_at"] = time.time() + min(300, 2 ** min(attempts, 8))
                    outbox.write_locked(path, job)
                    log(f"outbox: retained turn span {job.get('span_id', '')} for retry {attempts}")
        except TimeoutError:
            continue  # Another worker currently owns this job.
        except Exception as exc:  # noqa: BLE001 — one bad job must not block others
            log(f"outbox: failed to process {path.name}: {exc!r}")


def _schedule_outbox_worker() -> bool:
    """Drain pending jobs in a detached process, matching sibling harnesses."""
    if not outbox.has_due_jobs():
        return False
    if os.environ.get("ARIZE_DISABLE_FORK", "").lower() == "true":
        _drain_outbox()
        return True

    if os.name != "nt" and hasattr(os, "fork"):
        try:
            pid = os.fork()
        except OSError:
            return _spawn_outbox_process()
        if pid > 0:
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass
            return True
        try:
            if os.fork() > 0:
                os._exit(0)
        except OSError:
            _detach_worker_stdio()
            try:
                _drain_outbox()
            finally:
                os._exit(0)
        _detach_worker_stdio()
        try:
            _drain_outbox()
        except Exception as exc:  # noqa: BLE001 — detached worker must not crash the host
            log(f"outbox: detached worker failed: {exc!r}")
        finally:
            os._exit(0)

    return _spawn_outbox_process()


def _spawn_outbox_process() -> bool:
    child_env = os.environ.copy()
    child_env[_OUTBOX_WORKER_ENV] = "true"
    try:
        subprocess.Popen(
            [sys.executable, "-m", "tracing.kiro.hooks.handlers"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            env=child_env,
            close_fds=os.name != "nt",
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) if os.name == "nt" else 0,
        )
        return True
    except OSError as exc:
        log(f"outbox: could not start worker: {exc!r}")
        return False


def _detach_worker_stdio() -> None:
    try:
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            try:
                os.dup2(devnull, fd)
            except OSError:
                pass
        os.close(devnull)
    except OSError:
        pass


_DISPATCH = {
    "agentSpawn": _handle_agent_spawn,
    "userPromptSubmit": _handle_user_prompt_submit,
    "preToolUse": _handle_pre_tool_use,
    "postToolUse": _handle_post_tool_use,
    "stop": _handle_stop,
    "sessionEnd": _handle_session_end,
}

_EVENT_ALIASES = {
    "SessionStart": "agentSpawn",
    "AgentSpawn": "agentSpawn",
    "UserPromptSubmit": "userPromptSubmit",
    "PreToolUse": "preToolUse",
    "PostToolUse": "postToolUse",
    "Stop": "stop",
    "SessionEnd": "sessionEnd",
}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> int:
    """Hook entry point. NEVER raises — always exits 0 even on internal error."""
    try:
        if not check_requirements():
            return 0
        if os.environ.get(_OUTBOX_WORKER_ENV) == "true":
            _drain_outbox()
            return 0
        try:
            input_json = json.load(sys.stdin)
        except (json.JSONDecodeError, ValueError) as exc:
            log(f"Could not parse stdin JSON: {exc}")
            return 0
        if not isinstance(input_json, dict):
            log(f"stdin payload not a dict: {type(input_json).__name__}")
            return 0

        event = input_json.get("hook_event_name") or ""
        canonical_event = _EVENT_ALIASES.get(event, event)
        handler = _DISPATCH.get(canonical_event)
        if handler is None:
            log(f"Unknown hook_event_name: {event!r}")
            return 0

        state = resolve_session(input_json)
        if canonical_event != "stop":
            _schedule_outbox_worker()
        handler(input_json, state)

        if canonical_event == "agentSpawn":
            try:
                gc_stale_state_files()
            except OSError as exc:
                log(f"GC failed (non-fatal): {exc}")
    except Exception as exc:  # noqa: BLE001 — never block Kiro on a bug
        log(f"hook main() crashed: {exc!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
