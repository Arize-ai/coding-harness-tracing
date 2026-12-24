#!/usr/bin/env python3
"""opencode hook handlers — snapshot reconciler.

opencode is in-process: the TypeScript plugin shim pulls authoritative
session snapshots via the SDK on lifecycle events and pipes them to this
Python entry point as a single JSON payload.

Payload shape:
    { "type": "reconcile" | "close",
      "sessionID": "ses_xyz",
      "messages": [ { "info": <Message>, "parts": [ <Part>, ... ] }, ... ] }

`reconcile` emits any newly-completed LLM and TOOL child spans deduped by
message ID and tool callID. `close` does the same and then emits the
Turn CHAIN root for the pending turn.
"""

from __future__ import annotations

import json
import math
import os
import sys
from typing import Any, Optional

from core.common import (
    FileLock,
    StateManager,
    build_span,
    debug_dump,
    env,
    error,
    exported_skill_name,
    generate_span_id,
    generate_trace_id,
    get_timestamp_ms,
    is_skill_tool,
    log,
    redact_content,
    redact_skill_name,
    scrub_skill_name,
    send_span,
    skill_name_of,
)
from tracing.opencode.hooks import adapter
from tracing.opencode.hooks.adapter import check_requirements, ensure_session_initialized, resolve_session

# Kept for callers/tests that monkeypatch the module-level state directory;
# the active directory follows adapter.STATE_DIR when the harness is configured.
STATE_DIR = adapter.STATE_DIR

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _read_stdin() -> dict:
    """Read JSON from stdin. Returns {} on empty/invalid input."""
    try:
        raw = sys.stdin.read()
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError, ValueError):
        return {}


def _send_span_async(span_dict: dict) -> None:
    """Send a span without blocking the host. Double-fork detached unless
    ARIZE_DISABLE_FORK=true (tests) or fork() is unavailable (Windows)."""
    if os.environ.get("ARIZE_DISABLE_FORK", "").lower() == "true":
        send_span(span_dict)
        return
    if not hasattr(os, "fork"):
        send_span(span_dict)
        return

    try:
        pid = os.fork()
    except OSError:
        send_span(span_dict)
        return

    if pid > 0:
        try:
            os.waitpid(pid, 0)
        except OSError:
            # Best-effort detach: failure to reap here must not impact host flow.
            pass
        return

    try:
        if os.fork() > 0:
            os._exit(0)
    except OSError:
        os._exit(0)

    try:
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            try:
                os.dup2(devnull, fd)
            except OSError:
                # Best-effort stdio redirection in detached child; continue if remap fails.
                pass
        os.close(devnull)
    except OSError:
        # Best-effort stdio detachment; if this fails, continue and still emit the span.
        pass
    try:
        send_span(span_dict)
    except Exception as _exc:
        # Intentionally suppress all errors in the detached child process:
        # span export is best-effort and must never impact the host process.
        pass
    os._exit(0)


# ---------------------------------------------------------------------------
# Snapshot helpers
# ---------------------------------------------------------------------------


def _text_of(parts: list) -> str:
    """Concatenate well-formed TextPart strings, skipping malformed leaves."""
    chunks = []
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text":
            text = p.get("text")
            if isinstance(text, str) and text:
                chunks.append(text)
    return "".join(chunks)


def _reasoning_of(parts: list) -> str:
    """Concatenate ReasoningPart strings, skipping malformed leaves."""
    chunks = []
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "reasoning":
            text = p.get("text")
            if isinstance(text, str) and text:
                chunks.append(text)
    return "\n".join(chunks)


_ERROR_SUMMARY_FIELDS = ("type", "message", "status", "code", "name", "retryAfterMs")


def _error_summary(value: Any) -> str:
    """Serialize only safe, allowlisted error fields (never raw provider response bodies)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:2000]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key in _ERROR_SUMMARY_FIELDS:
            item = value.get(key)
            if isinstance(item, (str, int, float, bool)) and not (isinstance(item, float) and not math.isfinite(item)):
                out[key] = item
        if out:
            return json.dumps(out, separators=(",", ":"), sort_keys=True)
        return "error"
    return str(value)[:2000]


def _request_context_attrs(value: Any) -> dict[str, Any]:
    """Return sanitized system/tool definition attributes from a request context."""
    data = value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except (TypeError, ValueError):
            return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for key, attr in (("system", "input.system"), ("tools", "input.tools")):
        item = data.get(key)
        if item in (None, [], {}):
            continue
        try:
            raw = json.dumps(item, separators=(",", ":"), sort_keys=True)
        except (TypeError, ValueError):
            continue
        out[attr] = redact_content(env.log_prompts, raw)
    return out


def _string_value(value: Any, default: str = "") -> str:
    """Return a safe string representation for an untrusted SDK leaf value."""
    if isinstance(value, str):
        return value
    if value is None:
        return default
    try:
        return json.dumps(value, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError):
        return default


def _timestamp_value(value: Any, default: Optional[int] = None) -> Optional[int]:
    """Coerce an SDK timestamp without allowing malformed leaves to abort close."""
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError, OverflowError):
        return default


def _integer_value(value: Any, default: int = 0) -> int:
    """Coerce an integer counter, rejecting malformed and non-finite leaves."""
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError, OverflowError):
        return default


def _tool_parts(parts: list) -> list:
    return [p for p in (parts or []) if isinstance(p, dict) and p.get("type") == "tool"]


def _validated_messages(messages: Any, session_id: str) -> Optional[list[dict]]:
    """Return an SDK snapshot only when every record belongs to one session.

    Snapshot ownership is a privacy boundary: never relabel foreign messages or
    parts with the enclosing session ID. Nested containers used by the
    reconciler are validated here as well so malformed SDK data fails closed.
    """
    if not session_id or not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict):
            return None
        info = message.get("info")
        parts = message.get("parts")
        if not isinstance(info, dict) or not isinstance(parts, list):
            return None
        message_id = info.get("id")
        if not message_id or info.get("sessionID") != session_id:
            return None
        if not isinstance(info.get("time") or {}, dict):
            return None
        tokens = info.get("tokens") or {}
        if not isinstance(tokens, dict) or not isinstance(tokens.get("cache") or {}, dict):
            return None
        for part in parts:
            if not isinstance(part, dict):
                return None
            if part.get("sessionID") != session_id:
                return None
            state = part.get("state") or {}
            if not isinstance(state, dict) or not isinstance(state.get("time") or {}, dict):
                return None
    return messages


def _message_span_id(state: StateManager, message_id: str) -> str:
    """Return the stable span ID reserved for an OpenCode assistant message."""
    key = f"span_msg_{message_id}"
    existing = state.get(key)
    if existing:
        return existing
    span_id = generate_span_id()
    state.set(key, span_id)
    return span_id


def _tool_span_id(state: StateManager, call_id: str) -> str:
    """Return the stable span ID reserved for one OpenCode tool call."""
    key = f"span_tool_{call_id}"
    existing = state.get(key)
    if existing:
        return existing
    span_id = generate_span_id()
    state.set(key, span_id)
    return span_id


def _agent_span_id(state: StateManager, session_id: str) -> str:
    """Return the stable span ID reserved for one child session."""
    key = f"span_agent_{session_id}"
    existing = state.get(key)
    if existing:
        return existing
    span_id = generate_span_id()
    state.set(key, span_id)
    return span_id


# ---------------------------------------------------------------------------
# Turn open / fail-safe close
# ---------------------------------------------------------------------------


_CURRENT_TURN_KEYS = (
    "current_trace_id",
    "current_trace_span_id",
    "current_trace_start_time",
    "current_trace_prompt",
    "current_trace_last_output",
    "current_trace_request_context",
    "current_trace_attachments",
    "current_user_message_id",
)


def _clear_current_turn(state: StateManager) -> None:
    for key in _CURRENT_TURN_KEYS:
        state.delete(key)


def _close_pending_turn(
    state: StateManager,
    reason: str = "(closed by reconcile fail-safe)",
    *,
    final_output: Optional[str] = None,
) -> None:
    """Emit a CHAIN root for any pending turn, then clear trace state.

    Called when a new user message arrives while a prior turn is still open
    (idle never fired — crash, abort, etc.). Ensures child LLM/TOOL spans
    always end up with a root span. If an assistant output was already observed
    for the pending turn, preserve it instead of showing the fail-safe marker.
    """
    pending_trace_id = state.get("current_trace_id")
    pending_span_id = state.get("current_trace_span_id")
    if not pending_trace_id or not pending_span_id:
        return

    session_id = state.get("session_id") or ""
    project_name = state.get("project_name") or ""
    user_id = state.get("user_id") or ""
    start_time = state.get("current_trace_start_time") or str(get_timestamp_ms())
    prompt = state.get("current_trace_prompt") or ""
    pending_uid = state.get("current_user_message_id") or ""
    output_value = final_output if final_output is not None else state.get("current_trace_last_output")
    if output_value is None or output_value == "":
        output_value = reason

    attrs: dict[str, Any] = {
        "session.id": session_id,
        "openinference.span.kind": "CHAIN",
        "project.name": project_name,
        "input.value": redact_content(env.log_prompts, prompt),
        "output.value": redact_content(env.log_prompts, output_value),
    }
    attachments_raw = state.get("current_trace_attachments") or ""
    if attachments_raw:
        attrs["input.attachments"] = redact_content(env.log_prompts, attachments_raw)
    attrs.update(_request_context_attrs(state.get("current_trace_request_context")))
    if user_id:
        attrs["user.id"] = user_id

    span = build_span(
        "Turn",
        "CHAIN",
        pending_span_id,
        pending_trace_id,
        "",
        start_time,
        str(get_timestamp_ms()),
        attrs,
        adapter.SERVICE_NAME,
        adapter.SCOPE_NAME,
    )
    _send_span_async(span)

    if pending_uid:
        state.set(f"closed_user_{pending_uid}", "1")

    _clear_current_turn(state)


def _open_turn_if_new(state: StateManager, user_info: dict, user_parts: list) -> None:
    """Open a new turn keyed by the user message id. No-op if already open or
    already closed (the SDK returns full session history on every snapshot,
    so prior-turn user messages reappear and must not re-open closed turns)."""
    uid = user_info.get("id") or ""
    if not uid:
        return

    if state.get(f"closed_user_{uid}") is not None:
        return

    if state.get("current_user_message_id") == uid:
        return

    # A different user message id with a prior turn still set -> force close.
    if state.get("current_trace_id"):
        _close_pending_turn(state)

    state.set("current_user_message_id", uid)
    state.set("current_trace_id", generate_trace_id())
    state.set("current_trace_span_id", generate_span_id())

    t_created = _timestamp_value((user_info.get("time") or {}).get("created"), get_timestamp_ms())
    start_ms = str(t_created)
    state.set("current_trace_start_time", start_ms)
    state.set("current_trace_prompt", _text_of(user_parts))
    state.delete("current_trace_last_output")
    state.delete("current_trace_request_context")
    attachments = {
        key: user_info[key]
        for key in ("files", "agents", "skills")
        if isinstance(user_info.get(key), list) and user_info.get(key)
    }
    if attachments:
        state.set("current_trace_attachments", json.dumps(attachments, separators=(",", ":"), sort_keys=True))
    else:
        state.delete("current_trace_attachments")
    state.increment("trace_count")


# ---------------------------------------------------------------------------
# Per-tool specialized attribute mapping (opencode tool names + arg keys)
# ---------------------------------------------------------------------------


def _per_tool_attrs(tool_name: str, tool_input: dict) -> dict:
    """Return per-tool specialized attrs. Values returned RAW (not redacted)."""
    out: dict[str, str] = {}
    if not isinstance(tool_input, dict):
        return out
    if tool_name == "bash":
        cmd = tool_input.get("command") or ""
        if cmd:
            out["tool.command"] = str(cmd)
    elif tool_name in ("read", "edit", "write"):
        fp = tool_input.get("filePath") or ""
        if fp:
            out["tool.file_path"] = str(fp)
    elif tool_name == "grep":
        q = tool_input.get("pattern") or ""
        if q:
            out["tool.query"] = str(q)
    elif tool_name == "glob":
        q = tool_input.get("pattern") or ""
        if q:
            out["tool.query"] = str(q)
    elif tool_name == "webfetch":
        url = tool_input.get("url") or ""
        if url:
            out["tool.url"] = str(url)
    return out


# ---------------------------------------------------------------------------
# Emit LLM span for assistant message
# ---------------------------------------------------------------------------


def _emit_llm_span(
    state: StateManager,
    info: dict,
    parts: list,
    *,
    parent_span_id_override: str = "",
    trace_id_override: str = "",
    session_id_override: str = "",
    prompt_override: Optional[str] = None,
) -> None:
    msg_id = info.get("id") if isinstance(info.get("id"), str) else ""
    if not msg_id:
        return
    if state.get(f"emitted_msg_{msg_id}") is not None:
        return

    trace_id = trace_id_override or state.get("current_trace_id")
    parent_span_id = parent_span_id_override or state.get("current_trace_span_id")
    if not trace_id or not parent_span_id:
        return

    session_id = session_id_override or state.get("session_id") or ""
    project_name = state.get("project_name") or ""
    user_id = state.get("user_id") or ""

    model_id = _string_value(info.get("modelID"))
    provider_id = _string_value(info.get("providerID"))
    tokens = info.get("tokens") or {}
    cache = tokens.get("cache") or {}
    input_tokens = _integer_value(tokens.get("input"))
    output_tokens = _integer_value(tokens.get("output"))
    reasoning_tokens = _integer_value(tokens.get("reasoning"))
    cache_read = _integer_value(cache.get("read"))
    cache_write = _integer_value(cache.get("write"))
    try:
        cost = float(info.get("cost") or 0)
    except (TypeError, ValueError):
        cost = 0.0
    if not math.isfinite(cost):
        cost = 0.0

    time_block = info.get("time") or {}
    start_ms = _timestamp_value(time_block.get("created"))
    if start_ms is None:
        start_ms = get_timestamp_ms()
    end_ms = _timestamp_value(time_block.get("completed"))
    if end_ms is None:
        end_ms = start_ms

    prompt = (state.get("current_trace_prompt") or "") if prompt_override is None else prompt_override
    output_text = _text_of(parts)

    # OpenInference: ``prompt`` is the total prompt and the cache buckets are
    # reported as ``prompt_details.*`` subsets of it. OpenCode's ``tokens.input``
    # is the fresh/uncached input only (cache reads/writes are tracked as separate
    # disjoint buckets — see OpenCode's own cost formula), so the total prompt is
    # input + cache_read + cache_write.
    prompt_tokens = input_tokens + cache_read + cache_write

    attrs: dict[str, Any] = {
        "session.id": session_id,
        "project.name": project_name,
        "openinference.span.kind": "LLM",
        "llm.message_id": msg_id,
        "llm.model_name": model_id,
        "llm.provider": provider_id,
        "llm.token_count.prompt": prompt_tokens,
        "llm.token_count.completion": output_tokens,
        "llm.token_count.total": prompt_tokens + output_tokens,
        "input.value": redact_content(env.log_prompts, prompt),
        "output.value": redact_content(env.log_prompts, output_text),
    }
    if output_text:
        attrs["llm.output_messages"] = json.dumps(
            [{"message.role": "assistant", "message.content": redact_content(env.log_prompts, output_text)}]
        )
    if reasoning_tokens:
        attrs["llm.token_count.completion_details.reasoning"] = reasoning_tokens
    if cache_read:
        attrs["llm.token_count.prompt_details.cache_read"] = cache_read
    if cache_write:
        attrs["llm.token_count.prompt_details.cache_write"] = cache_write
    if cost:
        attrs["llm.cost"] = cost
    if user_id:
        attrs["user.id"] = user_id

    reasoning_text = _reasoning_of(parts)
    if reasoning_text:
        attrs["llm.reasoning"] = redact_content(env.log_prompts, reasoning_text)

    message_error = info.get("error")
    llm_status = 1
    llm_status_message = ""
    if message_error:
        error_text = _error_summary(message_error)
        llm_status = 2
        llm_status_message = redact_content(env.log_prompts, error_text)

    span_name = f"LLM: {model_id}" if model_id else "LLM"
    span_id = _message_span_id(state, msg_id)
    span = build_span(
        span_name,
        "LLM",
        span_id,
        trace_id,
        parent_span_id,
        start_ms,
        end_ms,
        attrs,
        adapter.SERVICE_NAME,
        adapter.SCOPE_NAME,
        status_code=llm_status,
        status_message=llm_status_message,
    )
    _send_span_async(span)
    state.set(f"emitted_msg_{msg_id}", "1")


# ---------------------------------------------------------------------------
# Emit TOOL spans for completed/error tool parts
# ---------------------------------------------------------------------------


def _emit_tool_span(
    state: StateManager,
    tool_part: dict,
    assistant_message_id: str = "",
    assistant_session_id: str = "",
    *,
    trace_id_override: str = "",
    turn_span_id_override: str = "",
    session_id_override: str = "",
) -> None:
    call_id = tool_part.get("callID") if isinstance(tool_part.get("callID"), str) else ""
    if not call_id:
        return
    if state.get(f"emitted_tool_{call_id}") is not None:
        return

    tstate = tool_part.get("state") or {}
    status = tstate.get("status") or ""
    if status not in ("completed", "error"):
        return

    trace_id = trace_id_override or state.get("current_trace_id")
    turn_span_id = turn_span_id_override or state.get("current_trace_span_id")
    if not trace_id or not turn_span_id:
        return

    # ToolPart.messageID is authoritative in the OpenCode SDK. Validate it
    # against the containing assistant message before reserving an LLM parent;
    # malformed or legacy payloads retain an honest Turn-root fallback.
    tool_message_id = tool_part.get("messageID") if isinstance(tool_part.get("messageID"), str) else ""
    tool_session_id = tool_part.get("sessionID") if isinstance(tool_part.get("sessionID"), str) else ""
    message_link_is_authoritative = bool(
        assistant_message_id
        and assistant_session_id
        and tool_message_id == assistant_message_id
        and tool_session_id == assistant_session_id
    )
    if message_link_is_authoritative and state.get(f"emitted_msg_{tool_message_id}") is not None:
        parent_span_id = _message_span_id(state, assistant_message_id)
        parentage = "assistant_message"
    else:
        parent_span_id = turn_span_id
        parentage = "turn_fallback"

    session_id = session_id_override or state.get("session_id") or ""
    project_name = state.get("project_name") or ""
    user_id = state.get("user_id") or ""

    tool_name = _string_value(tool_part.get("tool"), "unknown") or "unknown"
    tool_input = tstate.get("input") or {}

    time_block = tstate.get("time") or {}
    start_ms = _timestamp_value(time_block.get("start"))
    if start_ms is None:
        start_ms = get_timestamp_ms()
    end_ms = _timestamp_value(time_block.get("end"))
    if end_ms is None:
        end_ms = start_ms

    is_error = status == "error"
    if is_error:
        output_raw = _string_value(tstate.get("error"))
    else:
        output_raw = _string_value(tstate.get("output"))
    title_raw = _string_value(tstate.get("title"))

    is_skill = is_skill_tool(adapter.HARNESS_NAME, tool_name)
    found_name = skill_name_of(adapter.HARNESS_NAME, tool_name, tool_input)
    skill_name = exported_skill_name(found_name)
    if is_skill and not env.log_skill_names:
        tool_input = redact_skill_name(adapter.HARNESS_NAME, tool_input)
        title_raw = scrub_skill_name(title_raw, found_name)

    input_json_str = json.dumps(tool_input) if isinstance(tool_input, (dict, list)) else str(tool_input)

    specialized = _per_tool_attrs(tool_name, tool_input if isinstance(tool_input, dict) else {})
    content_ok = env.log_skill_details if is_skill else env.log_tool_content
    details_ok = env.log_skill_details if is_skill else env.log_tool_details

    attrs: dict[str, Any] = {
        "session.id": session_id,
        "project.name": project_name,
        "openinference.span.kind": "TOOL",
        "tool.name": tool_name,
        "tool.call_id": call_id,
        "tracing.parentage": parentage,
        "input.value": redact_content(content_ok, input_json_str),
        "output.value": redact_content(content_ok, output_raw),
    }
    if skill_name:
        attrs["skill.name"] = skill_name
    if title_raw:
        attrs["tool.description"] = redact_content(details_ok, title_raw)
    for k, v in specialized.items():
        attrs[k] = redact_content(details_ok, v)
    if user_id:
        attrs["user.id"] = user_id

    status_code = 2 if is_error else 1
    status_message = redact_content(content_ok, output_raw) if is_error else ""

    span = build_span(
        tool_name,
        "TOOL",
        _tool_span_id(state, call_id),
        trace_id,
        parent_span_id,
        start_ms,
        end_ms,
        attrs,
        adapter.SERVICE_NAME,
        adapter.SCOPE_NAME,
        status_code=status_code,
        status_message=status_message,
    )
    _send_span_async(span)
    if message_link_is_authoritative:
        state.set(f"tool_session_{call_id}", assistant_session_id)
        state.set(f"tool_trace_{call_id}", trace_id)
        state.set(f"tool_turn_span_{call_id}", turn_span_id)
    state.set(f"emitted_tool_{call_id}", "1")
    state.increment("tool_count")


# ---------------------------------------------------------------------------
# Child session / subagent spans
# ---------------------------------------------------------------------------


_PENDING_CHILD_FINALIZERS = "pending_child_finalizers"


def _pending_child_finalizers(state: StateManager) -> dict[str, dict]:
    raw = state.get(_PENDING_CHILD_FINALIZERS) or ""
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _remember_child_finalizer(state: StateManager, child: dict, info: dict) -> None:
    child_session_id = child.get("sessionID")
    if not isinstance(child_session_id, str) or not child_session_id:
        return
    pending = _pending_child_finalizers(state)
    pending[child_session_id] = {
        "sessionID": child_session_id,
        "parentSessionID": child.get("parentSessionID"),
        "parentCallID": child.get("parentCallID"),
        "info": {
            "id": info.get("id"),
            "parentID": info.get("parentID"),
            "time": info.get("time") if isinstance(info.get("time"), dict) else {},
            "agent": info.get("agent"),
        },
        "messages": [],
    }
    state.set(_PENDING_CHILD_FINALIZERS, json.dumps(pending, separators=(",", ":"), sort_keys=True))


def _forget_child_finalizer(state: StateManager, child_session_id: str) -> None:
    pending = _pending_child_finalizers(state)
    if pending.pop(child_session_id, None) is None:
        return
    if pending:
        state.set(_PENDING_CHILD_FINALIZERS, json.dumps(pending, separators=(",", ":"), sort_keys=True))
    else:
        state.delete(_PENDING_CHILD_FINALIZERS)


def _emit_child_session(state: StateManager, child: dict, *, finalize_agent: bool = False) -> None:
    """Emit one child AGENT subtree linked to its authoritative task call."""
    child_session_id = child.get("sessionID") if isinstance(child.get("sessionID"), str) else ""
    parent_call_id = child.get("parentCallID") if isinstance(child.get("parentCallID"), str) else ""
    transport_parent_session = child.get("parentSessionID") if isinstance(child.get("parentSessionID"), str) else ""
    if not child_session_id or not parent_call_id:
        return
    if state.get(f"emitted_tool_{parent_call_id}") is None:
        return

    info = child.get("info") or {}
    if not isinstance(info, dict):
        return
    expected_parent_session = state.get(f"tool_session_{parent_call_id}") or ""
    sdk_parent_session = info.get("parentID") if isinstance(info.get("parentID"), str) else ""
    if (
        not expected_parent_session
        or transport_parent_session != expected_parent_session
        or sdk_parent_session != expected_parent_session
        or info.get("id") != child_session_id
    ):
        return

    trace_id = state.get(f"tool_trace_{parent_call_id}") or ""
    task_turn_span_id = state.get(f"tool_turn_span_{parent_call_id}") or ""
    if not trace_id or not task_turn_span_id:
        return

    messages = _validated_messages(child.get("messages"), child_session_id)
    if messages is None:
        return
    if not finalize_agent and state.get(f"emitted_agent_{child_session_id}") is None:
        _remember_child_finalizer(state, child, info)
    agent_span_id = _agent_span_id(state, child_session_id)
    prompt = ""
    final_output = ""
    final_completed = None

    for message in messages:
        if not isinstance(message, dict):
            continue
        message_info = message.get("info") or {}
        parts = message.get("parts") or []
        role = message_info.get("role")
        if role == "user" and not prompt:
            prompt = _text_of(parts)
        elif role == "assistant":
            completed = (message_info.get("time") or {}).get("completed")
            if completed is not None:
                final_output = _text_of(parts)
                final_completed = completed

    if finalize_agent and state.get(f"emitted_agent_{child_session_id}") is None:
        time_block = info.get("time") or {}
        start_ms = _timestamp_value(time_block.get("created"))
        end_ms = _timestamp_value(time_block.get("updated")) or _timestamp_value(final_completed)
        if start_ms is None:
            start_ms = get_timestamp_ms()
        if end_ms is None:
            end_ms = start_ms
        agent_name = _string_value(info.get("agent"), "subagent") or "subagent"
        attrs: dict[str, Any] = {
            "session.id": child_session_id,
            "session.parent_id": child.get("parentSessionID") or info.get("parentID") or "",
            "project.name": state.get("project_name") or "",
            "openinference.span.kind": "AGENT",
            "agent.name": agent_name,
            "input.value": redact_content(env.log_prompts, prompt),
            "output.value": redact_content(env.log_prompts, final_output),
        }
        attrs.update(_request_context_attrs(child.get("requestContext")))
        user_id = state.get("user_id") or ""
        if user_id:
            attrs["user.id"] = user_id
        span = build_span(
            f"Agent: {agent_name}",
            "AGENT",
            agent_span_id,
            trace_id,
            _tool_span_id(state, parent_call_id),
            start_ms,
            end_ms,
            attrs,
            adapter.SERVICE_NAME,
            adapter.SCOPE_NAME,
        )
        _send_span_async(span)
        state.set(f"emitted_agent_{child_session_id}", "1")
    if finalize_agent and state.get(f"emitted_agent_{child_session_id}") is not None:
        _forget_child_finalizer(state, child_session_id)

    for message in messages:
        if not isinstance(message, dict):
            continue
        message_info = message.get("info") or {}
        parts = message.get("parts") or []
        if message_info.get("role") != "assistant":
            continue
        if (message_info.get("time") or {}).get("completed") is not None:
            _emit_llm_span(
                state,
                message_info,
                parts,
                parent_span_id_override=agent_span_id,
                trace_id_override=trace_id,
                session_id_override=child_session_id,
                prompt_override=prompt,
            )
        for tool_part in _tool_parts(parts):
            _emit_tool_span(
                state,
                tool_part,
                message_info.get("id") or "",
                message_info.get("sessionID") or "",
                trace_id_override=trace_id,
                turn_span_id_override=agent_span_id,
                session_id_override=child_session_id,
            )


def _reconcile_child_sessions(state: StateManager, child_sessions: list, *, finalize_agents: bool = False) -> None:
    if not isinstance(child_sessions, list):
        return
    for child in child_sessions:
        if isinstance(child, dict):
            try:
                _emit_child_session(state, child, finalize_agent=finalize_agents)
            except Exception:
                # One malformed/vanished child must not prevent root close.
                continue
    if finalize_agents:
        for child in list(_pending_child_finalizers(state).values()):
            if isinstance(child, dict):
                try:
                    _emit_child_session(state, child, finalize_agent=True)
                except Exception:
                    continue


# ---------------------------------------------------------------------------
# Tracing-off bookkeeping
# ---------------------------------------------------------------------------


_OFF_WATERMARK = "tracing_off_seen_ms"


def _add_marker(existing: dict, updates: dict, key: str) -> None:
    if key not in existing:
        updates[key] = "1"


def _mark_message(existing: dict, updates: dict, message: dict) -> None:
    """Queue markers for one message and its tool parts, finished or not.

    A user message not already closed also gets ``off_user_<id>``: its turn was closed while tracing was off.
    """
    info = message.get("info") or {}
    message_id = info.get("id")
    role = info.get("role")
    if role == "user" and f"closed_user_{message_id}" not in existing:
        updates[f"closed_user_{message_id}"] = "1"
        updates[f"off_user_{message_id}"] = "1"
    elif role == "assistant":
        _add_marker(existing, updates, f"emitted_msg_{message_id}")
    for tool_part in _tool_parts(message.get("parts") or []):
        call_id = tool_part.get("callID")
        if isinstance(call_id, str) and call_id:
            _add_marker(existing, updates, f"emitted_tool_{call_id}")


def _created_at_or_before(info: Any, watermark: Optional[int]) -> bool:
    """True only when ``info.time.created`` is valid and not after *watermark*."""
    if watermark is None or not isinstance(info, dict) or not isinstance(info.get("time") or {}, dict):
        return False
    created = _timestamp_value((info.get("time") or {}).get("created"))
    return created is not None and created <= watermark


def _child_session_id(child: Any) -> str:
    if not isinstance(child, dict):
        return ""
    child_id = child.get("sessionID")
    return child_id if isinstance(child_id, str) else ""


def _child_list(children: Any) -> list:
    return children if isinstance(children, list) else []


def _handle_tracing_off(input_json: dict, off_seen_ms: int) -> None:
    """Mark the snapshot as handled without sending, so re-enabling tracing never replays it.

    *off_seen_ms* is when tracing was read as off, before waiting for the handler lock.
    """
    state = resolve_session(input_json)
    existing = state.get_all()
    prior = _timestamp_value(existing.get(_OFF_WATERMARK))
    # The watermark and the open turn's cancellation go in one write before the walk, so a walk
    # or batch write that fails below never leaves the watermark with an open turn.
    first = {_OFF_WATERMARK: str(off_seen_ms if prior is None else max(prior, off_seen_ms))}
    pending_uid = existing.get("current_user_message_id")
    if pending_uid:
        _mark_message(existing, first, {"info": {"id": pending_uid, "role": "user"}})
    state.update(first, remove=_CURRENT_TURN_KEYS)
    existing.update(first)

    updates: dict[str, str] = {}
    messages = _validated_messages(input_json.get("messages"), input_json.get("sessionID") or "")
    for message in messages or []:
        _mark_message(existing, updates, message)

    for child in _child_list(input_json.get("childSessions")):
        child_id = _child_session_id(child)
        if not child_id:
            continue
        _add_marker(existing, updates, f"emitted_agent_{child_id}")
        for message in _validated_messages(child.get("messages"), child_id) or []:
            _mark_message(existing, updates, message)
    for child_id in _pending_child_finalizers(state):
        _add_marker(existing, updates, f"emitted_agent_{child_id}")

    state.update(updates, remove=(_PENDING_CHILD_FINALIZERS,))


def _skip_off_period(state: StateManager, messages: list, children: Any) -> None:
    """Mark unmarked off-period items so they're never sent.

    Off-period means created at or before the watermark, or an assistant reply to a turn closed while off.
    """
    existing = state.get_all()
    if _OFF_WATERMARK not in existing:
        return
    watermark = _timestamp_value(existing.get(_OFF_WATERMARK))
    updates: dict[str, str] = {}

    def skip(info: Any) -> bool:
        if _created_at_or_before(info, watermark):
            return True
        if not isinstance(info, dict) or info.get("role") != "assistant":
            return False
        key = f"off_user_{info.get('parentID')}"
        return key in existing or key in updates

    for message in messages:
        if skip(message.get("info")):
            _mark_message(existing, updates, message)

    forget = set()
    for child in _child_list(children):
        child_id = _child_session_id(child)
        if not child_id:
            continue
        if _created_at_or_before(child.get("info"), watermark):
            _add_marker(existing, updates, f"emitted_agent_{child_id}")
            forget.add(child_id)
        for message in _validated_messages(child.get("messages"), child_id) or []:
            if skip(message.get("info")):
                _mark_message(existing, updates, message)

    remove: list[str] = []
    pending = _pending_child_finalizers(state)
    if forget & pending.keys():
        for child_id in forget:
            pending.pop(child_id, None)
        if pending:
            updates[_PENDING_CHILD_FINALIZERS] = json.dumps(pending, separators=(",", ":"), sort_keys=True)
        else:
            remove.append(_PENDING_CHILD_FINALIZERS)
    if updates or remove:
        state.update(updates, remove=remove)


# ---------------------------------------------------------------------------
# Core reconcile walk
# ---------------------------------------------------------------------------


def _reconcile_messages(state: StateManager, messages: list) -> Optional[dict]:
    """Walk messages: open turn, emit LLM + TOOL spans. Returns final
    assistant message info dict (for the Turn CHAIN output), or None."""
    final_assistant_info: Optional[dict] = None
    final_assistant_parts: Optional[list] = None

    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        info = msg.get("info") or {}
        parts = msg.get("parts") or []
        role = info.get("role")

        if role == "user":
            _open_turn_if_new(state, info, parts)
        elif role == "assistant":
            # Only emit LLM if the message completed.
            completed = (info.get("time") or {}).get("completed")
            if completed is not None:
                _emit_llm_span(state, info, parts)
                # Track as the "final" assistant ONLY if it belongs to the
                # currently open turn — otherwise a stale assistant from a
                # closed turn replayed in the snapshot would poison the
                # output.value of the next Turn CHAIN.
                if info.get("parentID") == state.get("current_user_message_id"):
                    final_assistant_info = info
                    final_assistant_parts = parts
                    state.set("current_trace_last_output", _text_of(parts))
            # Always process the tool parts (they may be completed even if
            # the assistant message has not yet completed in some snapshots).
            for tp in _tool_parts(parts):
                _emit_tool_span(state, tp, info.get("id") or "", info.get("sessionID") or "")

    if final_assistant_info is None:
        return None
    return {"info": final_assistant_info, "parts": final_assistant_parts or []}


# ---------------------------------------------------------------------------
# Top-level dispatch handlers
# ---------------------------------------------------------------------------


def _handle_reconcile(input_json: dict) -> None:
    """Process a reconcile snapshot: emit any new LLM/TOOL child spans."""
    debug_dump("opencode_reconcile", input_json)
    state = resolve_session(input_json)
    ensure_session_initialized(state, input_json)

    snapshot_session_id = input_json.get("sessionID") or ""
    messages = _validated_messages(input_json.get("messages"), snapshot_session_id)
    if messages is None:
        return
    _skip_off_period(state, messages, input_json.get("childSessions"))
    _reconcile_messages(state, messages)
    _reconcile_child_sessions(state, input_json.get("childSessions") or [])
    request_context = input_json.get("requestContext")
    if isinstance(request_context, dict) and state.get("current_trace_id"):
        state.set(
            "current_trace_request_context",
            json.dumps(request_context, separators=(",", ":"), sort_keys=True),
        )


def _handle_close(input_json: dict) -> None:
    """Process a close (session.idle) snapshot: reconcile, then emit Turn root."""
    debug_dump("opencode_close", input_json)
    state = resolve_session(input_json)
    ensure_session_initialized(state, input_json)

    snapshot_session_id = input_json.get("sessionID") or ""
    messages = _validated_messages(input_json.get("messages"), snapshot_session_id)
    if messages is None:
        return
    _skip_off_period(state, messages, input_json.get("childSessions"))
    final = _reconcile_messages(state, messages)
    _reconcile_child_sessions(state, input_json.get("childSessions") or [], finalize_agents=True)

    trace_id = state.get("current_trace_id")
    span_id = state.get("current_trace_span_id")
    if not trace_id or not span_id:
        return

    session_id = state.get("session_id") or ""
    project_name = state.get("project_name") or ""
    user_id = state.get("user_id") or ""
    start_time = state.get("current_trace_start_time") or str(get_timestamp_ms())
    prompt = state.get("current_trace_prompt") or ""
    final_output = _text_of(final["parts"]) if final else (state.get("current_trace_last_output") or "")

    execution_error = input_json.get("executionError")
    assistant_error = ((final or {}).get("info") or {}).get("error") if final else None
    turn_error = execution_error if execution_error not in (None, "", {}, []) else assistant_error
    turn_error_text = _error_summary(turn_error) if turn_error else ""
    turn_status = 2 if turn_error else 1
    turn_status_message = redact_content(env.log_prompts, turn_error_text) if turn_error_text else ""

    attrs: dict[str, Any] = {
        "session.id": session_id,
        "openinference.span.kind": "CHAIN",
        "project.name": project_name,
        "input.value": redact_content(env.log_prompts, prompt),
        "output.value": redact_content(env.log_prompts, final_output),
    }
    attachments_raw = state.get("current_trace_attachments") or ""
    if attachments_raw:
        attrs["input.attachments"] = redact_content(env.log_prompts, attachments_raw)
    request_context = input_json.get("requestContext")
    if not isinstance(request_context, dict):
        request_context = state.get("current_trace_request_context")
    attrs.update(_request_context_attrs(request_context))
    if user_id:
        attrs["user.id"] = user_id

    span = build_span(
        "Turn",
        "CHAIN",
        span_id,
        trace_id,
        "",
        start_time,
        str(get_timestamp_ms()),
        attrs,
        adapter.SERVICE_NAME,
        adapter.SCOPE_NAME,
        status_code=turn_status,
        status_message=turn_status_message,
    )
    _send_span_async(span)

    pending_uid = state.get("current_user_message_id") or ""
    if pending_uid:
        state.set(f"closed_user_{pending_uid}", "1")

    _clear_current_turn(state)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_harness(harness_key: str) -> None:
    """Run the shared reconciler with explicitly selected OpenCode harness metadata."""
    adapter.configure_harness(harness_key)
    try:
        observed_ms = get_timestamp_ms()
        tracing_on = check_requirements()
        if not tracing_on:
            adapter.STATE_DIR.mkdir(parents=True, exist_ok=True)
        input_json = _read_stdin()
        if not isinstance(input_json, dict) or not input_json:
            return

        lock_state = resolve_session(input_json, initialize=False)
        if lock_state.state_file is None:
            return
        handler_lock = lock_state.state_file.with_name(lock_state.state_file.name + ".handler.lock")
        with FileLock(handler_lock, timeout=30.0, break_on_timeout=False):
            lock_state.init_state()
            kind = input_json.get("type")
            if kind in ("reconcile", "close") and not tracing_on:
                try:
                    _handle_tracing_off(input_json, observed_ms)
                except Exception as exc:  # noqa: BLE001
                    error(f"opencode tracing-off pass failed: {exc!r}")
            elif kind == "reconcile":
                try:
                    _handle_reconcile(input_json)
                except Exception as exc:  # noqa: BLE001
                    error(f"opencode reconcile failed: {exc!r}")
            elif kind == "close":
                try:
                    _handle_close(input_json)
                except Exception as exc:  # noqa: BLE001
                    error(f"opencode close failed: {exc!r}")
            else:
                log(f"opencode: unknown type {kind!r}")
    except Exception as exc:  # noqa: BLE001
        error(f"opencode main() crashed: {exc!r}")


def main() -> None:
    """OpenCode V1 hook entry point."""
    run_harness("opencode")


if __name__ == "__main__":
    main()
