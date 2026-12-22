#!/usr/bin/env python3
"""Codex notify handler -- rollout-JSONL-driven span emission.

Codex's `agent-turn-complete` notify callback is the only signal we listen
for. When it fires, we locate the session's rollout JSONL at
``~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<session_id>.jsonl`` and extract
the full turn's data: user prompt, assistant message, token usage, and every
tool call (shell, apply_patch, web_search, open_page) with structured args,
output, and timing. We then ship one OTLP payload with the parent LLM span
plus all TOOL child spans.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from core.common import (
    apply_harness_env,
    build_multi_span,
    build_span,
    debug_dump,
    env,
    error,
    generate_span_id,
    generate_trace_id,
    get_timestamp_ms,
    log,
    redact_content,
)
from core.common import send_span as send_span_to_backend
from core.common import trace_export_boundary
from core.constants import MODEL_FAMILY_SYSTEMS
from tracing.codex.constants import get_codex_home
from tracing.codex.hooks.adapter import SCOPE_NAME, SERVICE_NAME, check_requirements

# Root of Codex's per-session rollout transcripts.
_CODEX_SESSIONS_ROOT = Path.home() / ".codex" / "sessions"


# ---------------------------------------------------------------------------
# Payload helpers (notify payload from Codex)
# ---------------------------------------------------------------------------


def _flex_get(d: dict, *keys, default: str = "") -> str:
    """Return the first non-empty value among `keys`, else `default`."""
    for key in keys:
        val = d.get(key)
        if val is not None and val != "":
            return val
    return default


# ---------------------------------------------------------------------------
# Rollout location
# ---------------------------------------------------------------------------


def _find_rollout_file(session_id: str, sessions_root: "Path | None" = None) -> "Path | None":
    """Locate the rollout JSONL file for a given session_id.

    File names embed the session_id, so a filename-pattern match is fast even
    on a deep directory tree.
    """
    if sessions_root is not None:
        root = sessions_root
    elif os.environ.get("CODEX_HOME", ""):
        root = get_codex_home() / "sessions"
    else:
        root = _CODEX_SESSIONS_ROOT
    if not root.is_dir() or not session_id:
        return None
    try:
        for path in root.rglob(f"rollout-*-{session_id}.jsonl"):
            return path
    except OSError:
        return None
    return None


# ---------------------------------------------------------------------------
# Rollout extraction
# ---------------------------------------------------------------------------


def _iso_to_ms(ts: str) -> int:
    """Convert an ISO-8601 timestamp string (e.g. ``2026-05-20T23:42:45.649Z``) to ms.

    Returns 0 on any parse failure -- callers tolerate zero timestamps.
    """
    if not ts:
        return 0
    try:
        # Python's fromisoformat doesn't accept the trailing Z prior to 3.11;
        # normalize by swapping Z for +00:00 for compatibility.
        normalized = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return 0


def _task_timestamp_ms(seconds: object, event_ms: int) -> int:
    """Use the event's finer timestamp when it agrees with the task's Unix second."""
    if type(seconds) is int and seconds > 0 and event_ms // 1000 != seconds:
        return seconds * 1000
    return event_ms


def _fallback_turn_start_ms() -> int:
    """Start time for a turn with no recorded start.

    Without an export cutoff, use the current time. With one, a synthetic time
    would make an undated turn look newer than the cutoff, so return zero and
    let the exporter drop it. Unreadable settings are treated like a cutoff.
    """
    try:
        has_cutoff = bool(trace_export_boundary(SERVICE_NAME))
    except ValueError:
        has_cutoff = True
    return 0 if has_cutoff else get_timestamp_ms()


def _user_message_item_text(item: dict) -> str:
    """Join the text parts of a paginated-mode UserMessage item's content list."""
    parts = []
    for part in item.get("content") or []:
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "\n".join(parts)


def _valid_rollout_record(value: object) -> bool:
    """Validate nested containers used by the strict lifecycle parser at its edge."""
    if not isinstance(value, dict) or not isinstance(value.get("payload"), dict):
        return False
    if not isinstance(value.get("timestamp", ""), str):
        return False
    payload = value["payload"]
    kind = payload.get("type")
    if value.get("type") == "turn_context":
        return isinstance(payload.get("sandbox_policy") or {}, dict)
    if kind == "token_count":
        info = payload.get("info") or {}
        return isinstance(info, dict) and all(
            isinstance(info.get(key) or {}, dict) for key in ("last_token_usage", "total_token_usage")
        )
    if kind == "item_completed":
        item = payload.get("item") or {}
        return isinstance(item, dict) and isinstance(item.get("content") or [], list)
    if kind == "web_search_call":
        return isinstance(payload.get("action") or {}, dict)
    if kind in {"user_message", "agent_message", "task_complete"}:
        field = "last_agent_message" if kind == "task_complete" else "message"
        return isinstance(payload.get(field) or "", str)
    return True


def _matches_ownership_prefix(stream, boundary: dict | None) -> bool:
    """Check the adopted binary prefix on the same stream used for extraction."""
    if boundary is None:
        return False
    stat = os.fstat(stream.fileno())
    offset = int(boundary.get("offset", 0))
    if boundary.get("identity") != [stat.st_dev, stat.st_ino] or offset > stat.st_size:
        return False
    stream.seek(max(0, offset - 256))
    digest = hashlib.sha256(stream.read(min(offset, 256))).hexdigest()
    stream.seek(0)
    return boundary.get("tail") == digest


def _extract_turn_from_rollout(
    rollout_path: Path,
    turn_id: str,
    *,
    completed_only: bool = False,
    session_id: str | None = None,
    ownership_boundary: dict | None = None,
) -> "dict | None":
    """Extract a turn, optionally requiring its validated, newline-complete terminal record."""
    if not turn_id or not rollout_path.is_file():
        return None

    codex_token_count_fields = (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "reasoning_output_tokens",
    )
    token_sums: dict = {k: 0 for k in codex_token_count_fields}
    observed_fields: set = set()
    prev_total_token_usage: "dict | None" = None

    session_matches = session_id is None
    terminal_found = False
    in_turn = False
    trace_count = 0
    turn_start_ms = 0
    turn_end_ms = 0
    terminal_event_ms: int | None = None
    terminal_end_offset: int | None = None
    line_end_offset = 0
    duration_ms: "int | None" = None
    user_prompt = ""
    assistant_output = ""
    model = ""
    model_provider: "str | None" = None
    cwd = ""
    permission_mode = ""
    sandbox_mode = ""

    tool_calls: list = []
    pending_func: dict = {}  # call_id -> entry being filled
    pending_custom: dict = {}  # call_id -> Code Mode entry being filled
    pending_search_end: "dict | None" = None  # most recent unmatched web_search_end

    try:
        with open(rollout_path, "rb") as f:
            ownership_prefix_matches = _matches_ownership_prefix(f, ownership_boundary)
            for raw_line in f:
                line_end_offset += len(raw_line)
                if completed_only and not raw_line.endswith(b"\n"):
                    break
                line = raw_line.decode("utf-8")
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if completed_only and not _valid_rollout_record(obj):
                    continue
                outer = obj.get("type")
                payload = obj.get("payload") or {}
                ptype = payload.get("type") if isinstance(payload, dict) else None
                ts_ms = _iso_to_ms(obj.get("timestamp", ""))

                # session_meta is the rollout's first record and carries the
                # authoritative provider id for the whole session. It arrives
                # before any task_started, so it must be read outside the
                # in_turn gate below.
                if outer == "session_meta" and isinstance(payload, dict):
                    if session_id is not None:
                        if payload.get("id") != session_id:
                            return None
                        session_matches = True
                    model_provider = payload.get("model_provider")
                    continue

                # turn_context records carry per-turn settings (model, cwd, sandbox).
                if outer == "turn_context" and isinstance(payload, dict):
                    if payload.get("turn_id") == turn_id:
                        model = payload.get("model") or model
                        cwd = payload.get("cwd") or cwd
                        permission_mode = payload.get("approval_policy") or permission_mode
                        sandbox_mode = (payload.get("sandbox_policy") or {}).get("type") or sandbox_mode
                    continue

                if outer != "event_msg" and outer != "response_item":
                    continue

                # Turn boundaries
                if outer == "event_msg" and ptype == "task_started":
                    if in_turn:
                        # Next turn started after ours -- stop walking.
                        break
                    trace_count += 1
                    if payload.get("turn_id") == turn_id:
                        in_turn = True
                        turn_start_ms = _task_timestamp_ms(payload.get("started_at"), ts_ms)
                    continue

                if not in_turn:
                    continue

                # task_complete: final assistant message + accurate timing
                if outer == "event_msg" and ptype == "task_complete":
                    if completed_only and payload.get("turn_id") != turn_id:
                        continue
                    terminal_event_ms = ts_ms or None
                    terminal_end_offset = line_end_offset
                    msg = payload.get("last_agent_message")
                    if msg:
                        assistant_output = msg
                    completed_at = payload.get("completed_at")
                    if type(completed_at) is int:
                        turn_end_ms = _task_timestamp_ms(completed_at, ts_ms)
                    d = payload.get("duration_ms")
                    if isinstance(d, int):
                        duration_ms = d
                    if completed_only:
                        terminal_found = True
                        break
                    continue

                # User prompt (legacy history mode: Codex < 0.148, or
                # --ephemeral / Legacy-mode threads)
                if outer == "event_msg" and ptype == "user_message":
                    msg = payload.get("message")
                    if msg:
                        user_prompt = msg
                    continue

                # User prompt (paginated history mode: the default for
                # `codex exec` since 0.148). The prompt is persisted as an
                # item_completed event whose item is a UserMessage with a
                # content list; the legacy user_message event is not written.
                if outer == "event_msg" and ptype == "item_completed":
                    item = payload.get("item") or {}
                    if isinstance(item, dict) and item.get("type") == "UserMessage":
                        text = _user_message_item_text(item)
                        if text:
                            user_prompt = text
                    continue

                # Intermediate assistant message (overwritten by task_complete if both present)
                if outer == "event_msg" and ptype == "agent_message":
                    msg = payload.get("message")
                    if msg:
                        assistant_output = msg
                    continue

                # Token counts -- sum per-call deltas
                if outer == "event_msg" and ptype == "token_count":
                    info = payload.get("info") or {}
                    total = info.get("total_token_usage")
                    # rate-limit-only rebroadcasts repeat the prior snapshot (openai/codex#14489)
                    if isinstance(total, dict) and total == prev_total_token_usage:
                        continue
                    if isinstance(total, dict):
                        prev_total_token_usage = total
                    last = info.get("last_token_usage") or {}
                    for k in codex_token_count_fields:
                        v = last.get(k)
                        if isinstance(v, int):
                            token_sums[k] += v
                            observed_fields.add(k)
                    continue

                # Shell / apply_patch tool call
                if outer == "response_item" and ptype == "function_call":
                    call_id = payload.get("call_id") or ""
                    entry = {
                        "tool": payload.get("name") or "function_call",
                        "args": payload.get("arguments") or "",
                        "output": "",
                        "call_id": call_id,
                        "start_ts": ts_ms,
                        "end_ts": ts_ms,
                        "decision": None,
                    }
                    tool_calls.append(entry)
                    if call_id:
                        pending_func[call_id] = entry
                    continue

                if outer == "response_item" and ptype == "function_call_output":
                    call_id = payload.get("call_id") or ""
                    pending = pending_func.get(call_id) if call_id else None
                    if pending is not None:
                        pending["output"] = payload.get("output") or ""
                        pending["end_ts"] = ts_ms or pending["end_ts"]
                    continue

                # Code Mode exposes its outer exec invocation as a custom tool
                # call rather than a function_call. Pair it with the durable
                # output record by call_id so it is rendered like other tools.
                if outer == "response_item" and ptype == "custom_tool_call":
                    call_id = payload.get("call_id") or ""
                    entry = {
                        "tool": payload.get("name") or "custom_tool_call",
                        "args": payload.get("input") or "",
                        "output": "",
                        "call_id": call_id,
                        "start_ts": ts_ms,
                        "end_ts": ts_ms,
                        "decision": None,
                    }
                    tool_calls.append(entry)
                    if call_id:
                        pending_custom[call_id] = entry
                    continue

                if outer == "response_item" and ptype == "custom_tool_call_output":
                    call_id = payload.get("call_id") or ""
                    pending = pending_custom.get(call_id) if call_id else None
                    if pending is not None:
                        pending["output"] = payload.get("output") or ""
                        pending["end_ts"] = ts_ms or pending["end_ts"]
                    continue

                # Web search: web_search_end (event_msg, has call_id) is paired with
                # the next web_search_call (response_item) by emission order.
                if outer == "event_msg" and ptype == "web_search_end":
                    pending_search_end = {
                        "call_id": payload.get("call_id") or "",
                        "ts_ms": ts_ms,
                    }
                    continue

                if outer == "response_item" and ptype == "web_search_call":
                    action = payload.get("action") or {}
                    action_type = action.get("type") or "search"
                    if action_type == "open_page":
                        tool_name = "open_page"
                        args = action.get("url") or ""
                    else:
                        tool_name = "web_search"
                        args = action.get("query") or ""
                    start_ts = ts_ms
                    call_id = ""
                    if pending_search_end is not None:
                        call_id = pending_search_end["call_id"]
                        start_ts = pending_search_end["ts_ms"] or start_ts
                        pending_search_end = None
                    tool_calls.append(
                        {
                            "tool": tool_name,
                            "args": args,
                            "output": payload.get("status") or "",
                            "call_id": call_id,
                            "start_ts": start_ts,
                            "end_ts": ts_ms,
                            "decision": None,
                        }
                    )
                    continue
    except OSError:
        return None

    if not in_turn or not session_matches or (completed_only and not terminal_found):
        return None

    if not turn_end_ms:
        candidates = [e["end_ts"] for e in tool_calls if e.get("end_ts")]
        turn_end_ms = max(candidates) if candidates else turn_start_ms

    token_usage: "dict | None" = None
    if observed_fields:
        token_usage = {"model": model or ""}
        codex_token_count_to_token_usage = {
            "input_tokens": "prompt_tokens",
            "output_tokens": "completion_tokens",
            "total_tokens": "total_tokens",
            "cached_input_tokens": "cached_input_tokens",
            "cache_write_input_tokens": "cache_write_input_tokens",
            "reasoning_output_tokens": "reasoning_output_tokens",
        }
        for field, key in codex_token_count_to_token_usage.items():
            if field in observed_fields:
                token_usage[key] = token_sums[field]
        # Codex derives non_cached_input_tokens rather than serializing it
        # we do the same, but only when BOTH input and cached are observed
        # otherwise, we'd be fabricating a number from unknown cache data
        if "input_tokens" in observed_fields and "cached_input_tokens" in observed_fields:
            token_usage["non_cached_input_tokens"] = max(
                token_sums["input_tokens"] - token_sums["cached_input_tokens"], 0
            )

    return {
        "trace_count": trace_count,
        "turn_start_ms": turn_start_ms or _fallback_turn_start_ms(),
        "turn_end_ms": turn_end_ms or get_timestamp_ms(),
        "terminal_event_ms": terminal_event_ms,
        "terminal_end_offset": terminal_end_offset,
        "ownership_prefix_matches": ownership_prefix_matches,
        "duration_ms": duration_ms,
        "user_prompt": user_prompt,
        "assistant_output": assistant_output,
        "model": model,
        "model_provider": model_provider,
        "cwd": cwd,
        "permission_mode": permission_mode,
        "sandbox_mode": sandbox_mode,
        "token_usage": token_usage,
        "tool_calls": tool_calls,
    }


# ---------------------------------------------------------------------------
# Span assembly
# ---------------------------------------------------------------------------

# o1/o3/o4 only as a whole model-name token (o1, o1-preview, ...), not as a
# substring of an unrelated word.
_O_SERIES_MODEL_RE = re.compile(r"^o[134](\b|-|$)")


def _llm_identity(model: "object", provider: "object") -> "tuple[str, str | None]":
    """Derive OpenInference ``llm.system``/``llm.provider`` for a Codex turn.

    ``llm.system`` = the AI product/model family
    ``llm.provider`` = the hosting provider.
    Different bc DeepSeek models can be hosted on Azure, and other such cases.

    For llm.system, per OpenInference, a well-known value MUST be used when one
    applies:
        1. A model-family match on the model name
        2. Else, the provider, when it is ``openai`` or ``azure``
        3. Else, when the provider is absent, ``"openai"``, which is the default
           provider id when ``session_meta`` omits the field.
        4. Else, the provider id itself as a spec permitted custom value
    """
    model_str = model if isinstance(model, str) else ""
    provider_str = provider if isinstance(provider, str) else None

    model_lower = model_str.lower()
    provider_lower = provider_str.lower() if provider_str else None

    llm_system: "str | None" = None
    model_id = model_lower.rsplit("/", 1)[-1]
    if _O_SERIES_MODEL_RE.match(model_id):
        llm_system = "openai"
    else:
        for substr, system in MODEL_FAMILY_SYSTEMS:
            if substr in model_lower:
                llm_system = system
                break

    if llm_system is None:
        if provider_lower in ("openai", "azure"):
            llm_system = "openai"
        elif provider_lower is None:
            llm_system = "openai"
        else:
            llm_system = provider_lower

    return llm_system, provider_lower


def _put_indexed_message(attrs: dict, prefix: str, role: str, content: str) -> None:
    """Write one OpenInference indexed message attribute pair at index 0."""
    if not content:
        return
    attrs[f"{prefix}.0.message.role"] = role
    attrs[f"{prefix}.0.message.content"] = content


def _build_turn_payload(thread_id: str, turn_id: str, turn: dict) -> dict:
    """Build policy-redacted LLM and TOOL spans without transport or debug output."""
    project_name = env.project_name_for(SERVICE_NAME) or "codex"
    user_id = env.get_user_id(SERVICE_NAME) or ""

    trace_id = generate_trace_id()
    parent_span_id = generate_span_id()

    user_prompt = redact_content(env.log_prompts, turn.get("user_prompt") or "")
    assistant_output = redact_content(env.log_prompts, turn.get("assistant_output") or "")
    final_output = assistant_output or "(No response)"
    cwd = turn.get("cwd") or ""
    workspace = Path(cwd).name if cwd else ""

    attrs: dict = {
        "session.id": thread_id,
        "trace.number": str(turn.get("trace_count") or 1),
        "project.name": project_name,
        "openinference.span.kind": "LLM",
        "input.value": user_prompt,
        "output.value": final_output,
        "codex.thread_id": thread_id,
    }
    if cwd:
        attrs["codex.cwd"] = cwd
    if workspace:
        attrs["codex.workspace"] = workspace
    if turn_id:
        attrs["codex.turn_id"] = turn_id
    if user_id:
        attrs["user.id"] = user_id
    if turn.get("model"):
        attrs["llm.model_name"] = turn["model"]
    if turn.get("permission_mode"):
        attrs["codex.approval_mode"] = turn["permission_mode"]
    if turn.get("sandbox_mode"):
        attrs["codex.sandbox_mode"] = turn["sandbox_mode"]
    if turn.get("duration_ms") is not None:
        attrs["codex.turn.duration_ms"] = turn["duration_ms"]

    llm_system, llm_provider = _llm_identity(turn.get("model"), turn.get("model_provider"))
    attrs["llm.system"] = llm_system
    if llm_provider:
        attrs["llm.provider"] = llm_provider

    _put_indexed_message(attrs, "llm.input_messages", "user", user_prompt)
    _put_indexed_message(attrs, "llm.output_messages", "assistant", assistant_output)

    usage = turn.get("token_usage") or {}
    for src, dst in (
        ("prompt_tokens", "llm.token_count.prompt"),
        ("completion_tokens", "llm.token_count.completion"),
        ("total_tokens", "llm.token_count.total"),
    ):
        v = usage.get(src)
        if isinstance(v, int):
            attrs[dst] = v
    # map the token_usage keys to the OpenInference attribute names
    for src, dst in (
        ("cached_input_tokens", "llm.token_count.prompt_details.cache_read"),
        ("cache_write_input_tokens", "llm.token_count.prompt_details.cache_write"),
        ("reasoning_output_tokens", "llm.token_count.completion_details.reasoning"),
    ):
        v = usage.get(src)
        if isinstance(v, int):
            attrs[dst] = v
    if usage:
        attrs["codex.token_usage"] = json.dumps(usage)

    child_spans: list = []
    for entry in turn.get("tool_calls") or []:
        tool_name = entry.get("tool") or "unknown_tool"
        args_raw = entry.get("args") or ""
        output_raw = entry.get("output") or ""
        tool_attrs: dict = {
            "openinference.span.kind": "TOOL",
            "tool.name": tool_name,
            "input.value": redact_content(env.log_tool_details, args_raw),
            "output.value": redact_content(env.log_tool_content, output_raw),
            "session.id": thread_id,
        }
        if cwd:
            tool_attrs["codex.cwd"] = cwd
        if workspace:
            tool_attrs["codex.workspace"] = workspace
        if entry.get("call_id"):
            tool_attrs["tool.id"] = entry["call_id"]
            tool_attrs["codex.tool.call_id"] = entry["call_id"]
        child_start = entry.get("start_ts") or turn["turn_start_ms"]
        child_end = entry.get("end_ts") or child_start
        child = build_span(
            tool_name,
            "TOOL",
            generate_span_id(),
            trace_id,
            parent_span_id,
            child_start,
            child_end,
            tool_attrs,
            SERVICE_NAME,
            SCOPE_NAME,
        )
        child_spans.append(child)

    parent_span = build_span(
        f"Turn {turn.get('trace_count') or 1}",
        "LLM",
        parent_span_id,
        trace_id,
        "",
        turn["turn_start_ms"],
        turn["turn_end_ms"],
        attrs,
        SERVICE_NAME,
        SCOPE_NAME,
    )

    if child_spans:
        return build_multi_span([parent_span] + child_spans, SERVICE_NAME, SCOPE_NAME)
    return parent_span


def _build_and_send_spans(thread_id: str, turn_id: str, turn: dict) -> None:
    """Assemble the LLM + TOOL spans from an extracted turn and ship them."""
    payload = _build_turn_payload(thread_id, turn_id, turn)
    debug_dump(f"notify_{thread_id}_multi_span", payload)
    if not send_span_to_backend(payload):
        error("Failed to send span to backend")
    else:
        log(f"Turn sent (thread={thread_id}, turn={turn_id}, children={len(turn.get('tool_calls') or [])})")


def _send_legacy_single_span(thread_id: str, turn_id: str, input_json: dict) -> None:
    """Fallback when no rollout file or turn is found - emit a single LLM span from
    the notify payload alone."""
    if trace_export_boundary(SERVICE_NAME):
        # Notifications without a rollout do not establish when the turn began.
        return
    assistant_msg = (
        input_json.get("last-assistant-message")
        or input_json.get("last_assistant_message")
        or input_json.get("lastAssistantMessage")
    )
    if isinstance(assistant_msg, dict):
        # Sometimes wrapped: try common keys
        for k in ("text", "message", "content"):
            v = assistant_msg.get(k)
            if isinstance(v, str) and v:
                assistant_msg = v
                break

    user_msgs = input_json.get("input-messages") or input_json.get("input_messages") or ""
    user_prompt = ""
    if isinstance(user_msgs, list):
        for m in reversed(user_msgs):
            if isinstance(m, str) and m:
                user_prompt = m
                break
            if isinstance(m, dict) and m.get("role") == "user":
                c = m.get("content")
                if isinstance(c, str) and c:
                    user_prompt = c
                    break
                if isinstance(c, list):
                    for piece in c:
                        if isinstance(piece, dict) and piece.get("text"):
                            user_prompt = piece["text"]
                            break
                    if user_prompt:
                        break
    elif isinstance(user_msgs, str):
        user_prompt = user_msgs

    user_prompt = redact_content(env.log_prompts, user_prompt)
    assistant_output = redact_content(env.log_prompts, assistant_msg if isinstance(assistant_msg, str) else "")
    final_output = assistant_output or "(No response)"

    trace_id = generate_trace_id()
    span_id = generate_span_id()
    now = get_timestamp_ms()

    attrs = {
        "session.id": thread_id,
        "project.name": env.project_name_for(SERVICE_NAME) or "codex",
        "openinference.span.kind": "LLM",
        "input.value": user_prompt,
        "output.value": final_output,
        "codex.thread_id": thread_id,
        "codex.turn_id": turn_id,
        "codex.notify_fallback": "true",
        # No rollout here, so the real model/provider is unknown.
        "llm.system": "codex",
    }
    user_id = env.get_user_id(SERVICE_NAME)
    if user_id:
        attrs["user.id"] = user_id
    _put_indexed_message(attrs, "llm.input_messages", "user", user_prompt)
    _put_indexed_message(attrs, "llm.output_messages", "assistant", assistant_output)

    parent_span = build_span(
        "Turn",
        "LLM",
        span_id,
        trace_id,
        "",
        now,
        now,
        attrs,
        SERVICE_NAME,
        SCOPE_NAME,
    )
    debug_dump(f"notify_fallback_{thread_id}_{turn_id}_span", parent_span)
    if not send_span_to_backend(parent_span):
        error("Failed to send fallback span to backend")
    else:
        log(f"Turn sent via fallback (thread={thread_id}, turn={turn_id})")


# ---------------------------------------------------------------------------
# Main handler
# ---------------------------------------------------------------------------


def _handle_notify(input_json: dict) -> None:
    """Handle one Codex notify event."""
    if input_json.get("type") != "agent-turn-complete":
        log(f"Ignoring event type: {input_json.get('type')}")
        return

    thread_id = _flex_get(input_json, "thread-id", "thread_id", "threadId")
    turn_id = _flex_get(input_json, "turn-id", "turn_id", "turnId")

    debug_dump(f"notify_{thread_id or 'unknown'}_{turn_id or 'unknown'}_raw", input_json)

    rollout_path = _find_rollout_file(thread_id)
    if rollout_path is None:
        log(f"notify: no rollout file for session {thread_id}, falling back to single span")
        _send_legacy_single_span(thread_id, turn_id, input_json)
        return

    turn = _extract_turn_from_rollout(rollout_path, turn_id)
    if turn is None:
        log(f"notify: turn {turn_id} not found in {rollout_path}; falling back to single span")
        _send_legacy_single_span(thread_id, turn_id, input_json)
        return

    debug_dump(f"notify_{thread_id}_{turn_id}_extracted", turn)
    _build_and_send_spans(thread_id, turn_id, turn)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def notify() -> None:
    """Entry point for ``arize-hook-codex-notify``.

    Codex passes the notify-event JSON on ``sys.argv[1]`` (not stdin) and
    expects no stdout response.
    """
    try:
        apply_harness_env(SERVICE_NAME)
        if not check_requirements():
            return
        raw = sys.argv[1] if len(sys.argv) > 1 else "{}"
        input_json = json.loads(raw)
        _handle_notify(input_json)
    except Exception as e:
        error(f"codex notify hook failed: {e}")


if __name__ == "__main__":
    notify()
