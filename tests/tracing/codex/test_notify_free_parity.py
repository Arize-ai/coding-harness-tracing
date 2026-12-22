"""Notify-free terminal gating, durable retries, and differential span parity."""

from __future__ import annotations

import copy
import json
import os
import queue
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest

from tracing.codex.hooks import handlers, lifecycle


def record(kind, payload, second=0):
    return {"timestamp": f"2026-12-21T00:00:{second:02d}.000Z", "type": kind, "payload": payload}


def event(kind, second=0, **fields):
    return record("event_msg", {"type": kind, **fields}, second)


def turn_records(turn_id="t1", *, terminal=True):
    records = [
        event("task_started", turn_id=turn_id),
        record("turn_context", {"turn_id": turn_id, "model": "gpt-6-luna", "cwd": "/work/project"}),
        event("user_message", 1, message="distinctive-private-prompt"),
        record(
            "response_item",
            {"type": "function_call", "name": "exec_command", "call_id": "c1", "arguments": "distinctive-private-args"},
            2,
        ),
        record(
            "response_item",
            {"type": "function_call_output", "call_id": "c1", "output": "distinctive-private-tool-output"},
            3,
        ),
        event("agent_message", 4, message="distinctive-private-response"),
        event(
            "token_count", 5, info={"last_token_usage": {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}}
        ),
    ]
    if terminal:
        records.append(
            event(
                "task_complete",
                6,
                turn_id=turn_id,
                completed_at=handlers._iso_to_ms("2026-12-21T00:00:06.000Z") // 1000,
                last_agent_message="distinctive-private-response",
            )
        )
    return records


def write_rollout(path, records, *, session_id="s1", newline=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [record("session_meta", {"id": session_id, "model_provider": "openai"}), *records]
    path.write_text("\n".join(json.dumps(row) for row in rows) + ("\n" if newline else ""))
    return path


def hint(path, event_name="Stop", turn_id="t1", session_id="s1"):
    return {
        "hook_event_name": event_name,
        "session_id": session_id,
        "turn_id": turn_id,
        "transcript_path": str(path),
        "prompt": "queue-must-not-retain-prompt",
        "last_assistant_message": "queue-must-not-retain-response",
    }


def spans(payload):
    return [
        span for resource in payload["resourceSpans"] for scope in resource["scopeSpans"] for span in scope["spans"]
    ]


def canonical(payload):
    result = copy.deepcopy(payload)
    entries = spans(result)
    root_id = entries[0]["spanId"]
    for index, span in enumerate(entries):
        span["traceId"] = "TRACE"
        span["spanId"] = f"SPAN-{index}"
        if span.get("parentSpanId") == root_id:
            span["parentSpanId"] = "SPAN-0"
    return result


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    state = tmp_path / "lifecycle"
    rollout = tmp_path / "rollout-s1.jsonl"
    sent = []
    monkeypatch.setattr(lifecycle, "_state_root", lambda: state)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: None)
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(copy.deepcopy(payload)) or True)
    monkeypatch.setattr(
        handlers, "_find_rollout_file", lambda session_id, **kwargs: rollout if session_id == "s1" else None
    )
    monkeypatch.setenv("ARIZE_LOG_PROMPTS", "true")
    monkeypatch.setenv("ARIZE_LOG_TOOL_DETAILS", "true")
    monkeypatch.setenv("ARIZE_LOG_TOOL_CONTENT", "true")
    return state, rollout, sent


def reconcile(state):
    lifecycle.reconcile_pending(state_root=state, timeout_seconds=0)


def test_first_hints_survive_coordinator_timeout_and_reconcile_without_another_event(runtime, monkeypatch):
    state, path, sent = runtime
    turns = ["t1", "t2", "t3", "t4"]
    write_rollout(path, [row for turn in turns for row in turn_records(turn)])
    lifecycle._prepare(state)
    monkeypatch.setattr(lifecycle, "_LOCK_SECONDS", 0.02)
    failures = []

    def enqueue(turn):
        try:
            lifecycle.handle_lifecycle_event(hint(path, turn_id=turn))
        except Exception as exc:
            failures.append(exc)

    with lifecycle._coordinator(state):
        threads = [threading.Thread(target=enqueue, args=(turn,)) for turn in turns]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()
        assert not failures
        assert not list((state / "sessions").glob("*.json"))
        durable = "".join(file.read_text() for file in state.rglob("*.json"))
        assert "queue-must-not-retain" not in durable
        assert "distinctive-private" not in durable
        assert all(turn in durable for turn in turns)
    reconcile(state)
    reconcile(state)
    assert len(sent) == 4
    assert len({spans(payload)[0]["spanId"] for payload in sent}) == 4
    assert all(len(spans(payload)) == 2 for payload in sent)
    assert not list((state / "intake").glob("*.json"))


@pytest.mark.parametrize("failure_stage", ["session", "generation", "unlink"])
def test_intake_replay_after_partial_merge_keeps_one_terminal_identity(runtime, monkeypatch, failure_stage):
    from pathlib import Path

    state, path, sent = runtime
    write_rollout(path, turn_records())
    original_write = lifecycle._write
    original_unlink = Path.unlink
    injected = []

    def fail_write(file, data):
        original_write(file, data)
        stage = (
            "session" if file.parent == state / "sessions" else "generation" if file == state / "control.json" else ""
        )
        if stage == failure_stage and not injected:
            injected.append(stage)
            raise OSError("simulated crash after durable write")

    def fail_unlink(file, *args, **kwargs):
        if failure_stage == "unlink" and file.parent == state / "intake" and file.suffix == ".json" and not injected:
            injected.append("unlink")
            raise OSError("simulated crash before intake removal")
        return original_unlink(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_write", fail_write)
        patch.setattr(Path, "unlink", fail_unlink)
        with pytest.raises(OSError):
            lifecycle.handle_lifecycle_event(hint(path))
    assert injected == [failure_stage]
    assert len(list((state / "intake").glob("*.json"))) == 1
    reconcile(state)
    identity = spans(sent[0])[0]["spanId"]
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert len(sent) == 1
    assert spans(sent[0])[0]["spanId"] == identity
    assert not list((state / "intake").glob("*.json"))


def test_out_of_order_intake_preserves_earliest_boundary_and_new_turn_ownership(runtime, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, turn_records("historical"))
    lifecycle._prepare(state)
    monkeypatch.setattr(lifecycle, "_LOCK_SECONDS", 0)
    with lifecycle._coordinator(state):
        lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    early = next((state / "intake").glob("*.json"))
    earliest = json.loads(early.read_text())["adoption"]
    hidden = early.with_suffix(".held")
    early.rename(hidden)
    with path.open("a") as stream:
        for row in turn_records("new"):
            stream.write(json.dumps(row) + "\n")
    # A later event is merged first and initially excludes both completed turns.
    lifecycle.handle_lifecycle_event(hint(path, "SessionEnd", turn_id=None))
    reconcile(state)
    assert sent == []
    hidden.rename(early)
    reconcile(state)
    reconcile(state)
    assert len(sent) == 1
    entry = json.loads(next((state / "sessions").glob("*.json")).read_text())
    assert entry["adoption"] == earliest
    attributes = {item["key"]: item["value"] for item in spans(sent[0])[0]["attributes"]}
    assert attributes["codex.turn_id"] == {"stringValue": "new"}


def test_worker_does_not_exit_quietly_before_retained_earlier_adoption_is_merged(runtime, monkeypatch):
    from contextlib import contextmanager
    from pathlib import Path

    state, path, sent = runtime
    write_rollout(path, turn_records("historical"))
    lifecycle._prepare(state)
    monkeypatch.setattr(lifecycle, "_LOCK_SECONDS", 0)
    with lifecycle._coordinator(state):
        lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    early = next((state / "intake").glob("*.json"))
    adoption = json.loads(early.read_text())["adoption"]
    with path.open("a") as stream:
        for row in turn_records("new"):
            stream.write(json.dumps(row) + "\n")
    with lifecycle._coordinator(state):
        for _ in range(2):
            lifecycle.handle_lifecycle_event(hint(path, "SessionEnd", turn_id=None))
    original_scandir = os.scandir
    closed = []

    @contextmanager
    def earlier_hint_last(directory):
        if Path(directory) != state / "intake":
            with original_scandir(directory) as entries:
                yield entries
            return
        with original_scandir(directory) as entries:
            ordered = sorted(entries, key=lambda entry: Path(entry.path) == early)
        try:
            yield iter(ordered)
        finally:
            closed.append(True)

    clock = [0.0]
    passes = []

    def next_pass(seconds):
        if not passes:
            assert early.exists()
            assert sent == []
        passes.append(True)
        clock[0] += seconds

    monkeypatch.setattr(lifecycle, "_MAX_INTAKE_PER_PASS", 1)
    monkeypatch.setattr(lifecycle.os, "scandir", earlier_hint_last)
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(lifecycle.time, "sleep", next_pass)
    lifecycle.reconcile_pending(state_root=state, timeout_seconds=5)
    assert passes
    assert len(sent) == 1
    assert len(spans(sent[0])) == 2
    entry = json.loads(next((state / "sessions").glob("*.json")).read_text())
    assert entry["adoption"] == adoption
    attributes = {item["key"]: item["value"] for item in spans(sent[0])[0]["attributes"]}
    assert attributes["codex.turn_id"] == {"stringValue": "new"}
    assert not early.exists()
    assert closed


@pytest.mark.parametrize("terminal_before_tail", [False, True])
def test_strict_extraction_ignores_split_utf8_tail_then_recovers(runtime, terminal_before_tail):
    state, path, sent = runtime
    write_rollout(path, turn_records(terminal=terminal_before_tail))
    tail = json.dumps(event("agent_message", 7, message="split-€"), ensure_ascii=False).encode()
    split = tail.index("€".encode()) + 1
    with path.open("ab") as stream:
        stream.write(tail[:split])
    # A complete earlier terminal stays usable even when the next record is partial.
    turn = handlers._extract_turn_from_rollout(path, "t1", completed_only=True, session_id="s1")
    assert (turn is not None) is terminal_before_tail
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert len(sent) == int(terminal_before_tail)
    with path.open("ab") as stream:
        stream.write(tail[split:] + b"\n")
        if not terminal_before_tail:
            stream.write(json.dumps(turn_records()[-1]).encode() + b"\n")
    reconcile(state)
    reconcile(state)
    assert len(sent) == 1
    assert len(spans(sent[0])) == 2


def test_disabled_tracing_queues_without_spawn_or_rollout_scan_then_recovers(runtime, monkeypatch):
    from core.common import trace_settings_path

    state, path, sent = runtime
    write_rollout(path, turn_records())
    settings = trace_settings_path("codex")
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(json.dumps({"env": {"ARIZE_TRACE_ENABLED": "false"}}))
    requested = []
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: requested.append(root))
    lifecycle.handle_lifecycle_event(hint(path))
    assert requested == []
    assert len(list((state / "sessions").glob("*.json"))) == 1
    with mock.patch.object(lifecycle, "_scan", side_effect=AssertionError("disabled worker scanned rollout")):
        reconcile(state)
    assert sent == []
    settings.write_text(json.dumps({"env": {"ARIZE_TRACE_ENABLED": "true"}}))
    lifecycle.handle_lifecycle_event(hint(path))
    assert requested == [state]
    reconcile(state)
    reconcile(state)
    assert len(sent) == 1
    assert len(spans(sent[0])) == 2


def test_worker_reads_session_snapshot_under_coordinator_but_reconciles_outside(runtime, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, turn_records())
    lifecycle.handle_lifecycle_event(hint(path))
    original_read = lifecycle._read
    original_reconcile = lifecycle._reconcile_session

    def guarded_read(file, default=None):
        if file.parent == state / "sessions":
            with pytest.raises(TimeoutError):
                with lifecycle._coordinator(state):
                    pass
        return original_read(file, default)

    def unlocked_reconcile(root, entry, environment, budget):
        with lifecycle._coordinator(root):
            pass
        return original_reconcile(root, entry, environment, budget)

    monkeypatch.setattr(lifecycle, "_read", guarded_read)
    monkeypatch.setattr(lifecycle, "_reconcile_session", unlocked_reconcile)
    reconcile(state)
    assert len(sent) == 1


def test_concurrent_hook_waits_until_worker_closes_session_snapshot(runtime, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, [*turn_records("t1"), *turn_records("t2")])
    lifecycle.handle_lifecycle_event(hint(path))
    opened = threading.Event()
    release = threading.Event()
    writer_started = threading.Event()
    writer_done = threading.Event()
    failures = []
    original_read = lifecycle._read
    worker_thread = None

    def read_with_open_handle(file, default=None):
        if file.parent == state / "sessions" and threading.current_thread() is worker_thread and not opened.is_set():
            with file.open(encoding="utf-8") as stream:
                opened.set()
                assert release.wait(5)
                return json.load(stream)
        return original_read(file, default)

    def work():
        try:
            reconcile(state)
        except Exception as exc:
            failures.append(exc)

    def enqueue():
        writer_started.set()
        try:
            lifecycle.handle_lifecycle_event(hint(path, turn_id="t2"))
        except Exception as exc:
            failures.append(exc)
        finally:
            writer_done.set()

    monkeypatch.setattr(lifecycle, "_read", read_with_open_handle)
    worker_thread = threading.Thread(target=work)
    writer = threading.Thread(target=enqueue)
    worker_thread.start()
    try:
        assert opened.wait(5)
        writer.start()
        assert writer_started.wait(5)
        # The hook cannot replace an open session snapshot, including on Windows.
        assert not writer_done.wait(0.1)
    finally:
        release.set()
        worker_thread.join(timeout=5)
        if writer.ident is not None:
            writer.join(timeout=5)
    assert not failures
    assert not worker_thread.is_alive() and not writer.is_alive()
    reconcile(state)
    reconcile(state)
    assert len(sent) == 2
    assert len({spans(payload)[0]["spanId"] for payload in sent}) == 2


def test_running_worker_stops_polling_when_tracing_is_disabled(runtime, monkeypatch):
    from core.common import trace_settings_path

    state, path, sent = runtime
    write_rollout(path, turn_records(terminal=False))
    lifecycle.handle_lifecycle_event(hint(path))
    settings = trace_settings_path("codex")
    settings.parent.mkdir(exist_ok=True)
    sleeps = []

    def disable_after_first_pass(seconds):
        sleeps.append(seconds)
        settings.write_text(json.dumps({"env": {"ARIZE_TRACE_ENABLED": "false"}}))

    monkeypatch.setattr(lifecycle.time, "sleep", disable_after_first_pass)
    lifecycle.reconcile_pending(state_root=state, timeout_seconds=1)
    assert len(sleeps) == 1
    assert sent == []
    assert len(list((state / "sessions").glob("*.json"))) == 1
    with lifecycle._lifetime(state):
        pass
    with path.open("a") as stream:
        stream.write(json.dumps(turn_records()[-1]) + "\n")
    settings.write_text(json.dumps({"env": {"ARIZE_TRACE_ENABLED": "true"}}))
    reconcile(state)
    assert len(sent) == 1


def test_trace_disable_at_transport_boundary_retains_ids_and_tightens_privacy(runtime, monkeypatch):
    from contextlib import contextmanager

    from core.common import trace_settings_path

    state, path, sent = runtime
    write_rollout(path, turn_records())
    lifecycle.handle_lifecycle_event(hint(path))
    settings = trace_settings_path("codex")
    settings.parent.mkdir(exist_ok=True)
    original_transport = lifecycle._transport

    @contextmanager
    def disable_before_send(root):
        with original_transport(root):
            settings.write_text(json.dumps({"env": {"ARIZE_TRACE_ENABLED": "false", "ARIZE_LOG_PROMPTS": "false"}}))
            yield

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_transport", disable_before_send)
        reconcile(state)
    assert sent == []
    outbox = json.loads(next((state / "turns").rglob("*.json")).read_text())
    identity = spans(outbox["payload"])[0]["spanId"]
    assert "distinctive-private-prompt" not in json.dumps(outbox)
    settings.write_text(json.dumps({"env": {"ARIZE_TRACE_ENABLED": "true"}}))
    reconcile(state)
    assert len(sent) == 1
    assert spans(sent[0])[0]["spanId"] == identity


def test_lifecycle_event_mapping_is_shared():
    from tracing.codex.constants import LIFECYCLE_EVENTS

    assert LIFECYCLE_EVENTS == {
        "SessionStart": "session-start",
        "UserPromptSubmit": "user-prompt-submit",
        "Stop": "stop",
        "Interrupt": "interrupt",
        "SessionEnd": "session-end",
    }
    assert lifecycle._EVENTS == frozenset(LIFECYCLE_EVENTS)


@pytest.mark.parametrize("enabled", [True, False])
def test_installation_boundary_repeated_state_preserves_control_file(runtime, enabled):
    state, _, _ = runtime
    assert lifecycle.set_installation_enabled(enabled) is True
    control = state / "control.json"
    before = control.stat()
    contents = control.read_bytes()
    assert lifecycle.set_installation_enabled(enabled) is enabled
    after = control.stat()
    assert (after.st_ino, after.st_mtime_ns, control.read_bytes()) == (before.st_ino, before.st_mtime_ns, contents)
    assert lifecycle.set_installation_enabled(not enabled) is enabled
    assert json.loads(control.read_text())["installation_enabled"] is not enabled


@pytest.mark.parametrize("deadline_limited", [False, True])
def test_failed_older_outboxes_do_not_starve_later_turn(runtime, monkeypatch, deadline_limited):
    state, path, _ = runtime
    turns = list("abcdefghi")
    write_rollout(path, [row for turn in turns for row in turn_records(turn)])
    for turn in turns:
        lifecycle.handle_lifecycle_event(hint(path, turn_id=turn))
    # Persist all nine completed batches before testing transport fairness.
    monkeypatch.setattr(lifecycle, "_MAX_EXPORTS_PER_PASS", 9)
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: False)
    reconcile(state)
    outboxes = list((state / "turns").glob("*/*.json"))
    assert len(outboxes) == 9
    payloads = {json.loads(p.read_text())["turn_id"]: json.loads(p.read_text())["payload"] for p in outboxes}
    identity = {spans(payload)[0]["spanId"]: turn for turn, payload in payloads.items()}
    attempts = []
    clock = [0.0]
    if deadline_limited:
        monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])

    def send(payload):
        turn = identity[spans(payload)[0]["spanId"]]
        assert payload == payloads[turn]
        attempts.append(turn)
        if deadline_limited:
            clock[0] += 2.0
        return turn == "i"

    monkeypatch.setattr(lifecycle, "send_span_to_backend", send)
    monkeypatch.setattr(lifecycle, "_MAX_EXPORTS_PER_PASS", 8)
    # Each call reacquires locks and reads durable state. Even one slow send
    # per deadline-limited worker must permit progress within nine calls.
    for _ in range(9 if deadline_limited else 2):
        before = len(attempts)
        lifecycle.reconcile_pending(state_root=state, timeout_seconds=1 if deadline_limited else 0)
        assert len(attempts) - before <= (1 if deadline_limited else 8)
    assert attempts.count("i") == 1
    for _ in range(2):
        reconcile(state)
    assert attempts.count("i") == 1
    statuses = {json.loads(p.read_text())["turn_id"]: json.loads(p.read_text())["status"] for p in outboxes}
    assert statuses == {turn: "sent" if turn == "i" else "pending" for turn in turns}


def test_stop_is_hint_not_terminal_and_continuation_is_complete(runtime):
    state, path, sent = runtime
    rows = turn_records(terminal=False)
    write_rollout(path, rows)
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert sent == []
    rows.extend(
        [
            event("agent_message", 7, message="continuation-final"),
            event(
                "token_count", 8, info={"last_token_usage": {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}}
            ),
            event("task_complete", 9, turn_id="t1", last_agent_message="continuation-final"),
        ]
    )
    write_rollout(path, rows)
    reconcile(state)
    assert len(sent) == 1
    attributes = {attr["key"]: attr["value"] for attr in spans(sent[0])[0]["attributes"]}
    assert attributes["output.value"] == {"stringValue": "continuation-final"}
    assert attributes["llm.token_count.total"] == {"intValue": 19}
    assert len(spans(sent[0])) == 2


@pytest.mark.parametrize("root_marker", [{}, {"agent_id": None}, {"agent_id": ""}])
@pytest.mark.parametrize("child_before_root", [False, True])
def test_child_lifecycle_hints_cannot_take_main_thread_ownership(runtime, root_marker, child_before_root):
    state, path, sent = runtime
    child_path = write_rollout(
        path.with_name("child.jsonl"),
        [
            event("task_started", turn_id="child-turn"),
            record("turn_context", {"turn_id": "child-turn", "model": "gpt-6-luna"}),
            event("user_message", 1, message="child-only-prompt"),
            event("agent_message", 2, message="child-only-response"),
            event(
                "token_count",
                3,
                info={"last_token_usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}},
            ),
            event("task_complete", 4, turn_id="child-turn", last_agent_message="child-only-response"),
        ],
        session_id="child-agent",
    )
    child_prompt = {
        **hint(child_path, "UserPromptSubmit", turn_id="child-turn"),
        "agent_id": "child-agent",
        "agent_type": "explorer",
    }
    if child_before_root:
        lifecycle.handle_lifecycle_event(child_prompt)
        assert not state.exists()
        reconcile(state)
        assert sent == []
        assert not list(state.glob("sessions/*.json"))

    rows = turn_records(terminal=False)
    write_rollout(path, rows)
    lifecycle.handle_lifecycle_event({**hint(path, "SessionStart", turn_id=""), **root_marker})
    lifecycle.handle_lifecycle_event({**hint(path, "UserPromptSubmit"), **root_marker})
    reconcile(state)
    assert sent == []
    # The persisted queue is the worker's input. Child hints must not change its
    # path, pending turn identities, adoption boundary, or generation.
    before = {file.relative_to(state): file.read_bytes() for file in state.rglob("*.json")}
    for name in ["SessionEnd", "UserPromptSubmit", "Interrupt", "UserPromptSubmit", "Stop", "SessionStart"]:
        lifecycle.handle_lifecycle_event({**child_prompt, "hook_event_name": name})
    assert {file.relative_to(state): file.read_bytes() for file in state.rglob("*.json")} == before
    reconcile(state)
    assert sent == []

    rows.append(event("task_complete", 6, turn_id="t1", last_agent_message="distinctive-private-response"))
    write_rollout(path, rows)
    # No replacement root hint: reconciliation must retain the original owner.
    reconcile(state)
    reconcile(state)
    assert len(sent) == 1
    parent, tool = spans(sent[0])
    attrs = {attr["key"]: attr["value"] for attr in parent["attributes"]}
    assert attrs["session.id"] == {"stringValue": "s1"}
    assert attrs["input.value"] == {"stringValue": "distinctive-private-prompt"}
    assert attrs["output.value"] == {"stringValue": "distinctive-private-response"}
    assert attrs["llm.token_count.prompt"] == {"intValue": 10}
    assert attrs["llm.token_count.completion"] == {"intValue": 3}
    assert attrs["llm.token_count.total"] == {"intValue": 13}
    assert not parent.get("parentSpanId")
    assert tool["parentSpanId"] == parent["spanId"]
    assert tool["traceId"] == parent["traceId"]
    assert tool["spanId"] != parent["spanId"]
    tool_attrs = {attr["key"]: attr["value"] for attr in tool["attributes"]}
    assert tool_attrs["input.value"] == {"stringValue": "distinctive-private-args"}
    assert tool_attrs["output.value"] == {"stringValue": "distinctive-private-tool-output"}
    receipts = [json.loads(file.read_text()) for file in (state / "turns").rglob("*.json")]
    assert receipts == [{"status": "sent", "turn_id": "t1"}]


@pytest.mark.parametrize("newline", [False, True])
@pytest.mark.parametrize("session_id", ["s1", "other"])
def test_requires_complete_terminal_line_and_matching_session(runtime, newline, session_id):
    state, path, sent = runtime
    write_rollout(path, turn_records(), session_id=session_id, newline=newline)
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert len(sent) == int(newline and session_id == "s1")


def test_wrong_turn_and_missing_ids_do_not_export(runtime):
    state, path, sent = runtime
    write_rollout(path, turn_records("other"))
    lifecycle.handle_lifecycle_event(hint(path, turn_id="missing"))
    lifecycle.handle_lifecycle_event(hint(path, session_id=""))
    lifecycle.handle_lifecycle_event(hint(path, turn_id=""))
    reconcile(state)
    assert sent == []


def test_session_scan_recovers_missing_stop_and_duplicate_hints(runtime):
    state, path, sent = runtime
    write_rollout(path, turn_records())
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    for name in ["SessionEnd", "UserPromptSubmit", "Stop", "Stop", "SessionStart"]:
        lifecycle.handle_lifecycle_event(hint(path, name))
        reconcile(state)
    assert len(sent) == 1
    assert not any(
        "distinctive-private" in file.read_text() or "queue-must" in file.read_text() for file in state.rglob("*.json")
    )


def test_adoption_excludes_notify_history_and_recovers_new_unhinted_turn(runtime):
    state, path, sent = runtime
    write_rollout(path, turn_records("old"))
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    reconcile(state)
    assert sent == []
    with path.open("a") as stream:
        for row in turn_records("new"):
            stream.write(json.dumps(row) + "\n")
    # A resumed session must retain its original boundary.
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    reconcile(state)
    reconcile(state)
    assert len(sent) == 1
    assert "new" in json.dumps(spans(sent[0])[0])
    receipts = [json.loads(file.read_text()) for file in (state / "turns").rglob("*.json")]
    assert receipts == [{"status": "sent", "turn_id": "new"}]


@pytest.mark.parametrize("first_event", ["SessionStart", "SessionEnd", "Stop"])
def test_adoption_keeps_explicit_current_turn_and_out_of_order_hints(runtime, first_event):
    state, path, sent = runtime
    write_rollout(path, [*turn_records("old"), *turn_records("current")])
    lifecycle.handle_lifecycle_event(hint(path, first_event, turn_id="current"))
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    reconcile(state)
    assert len(sent) == 1
    assert "current" in json.dumps(sent)
    assert not any(json.loads(file.read_text())["turn_id"] == "old" for file in (state / "turns").rglob("*.json"))


def test_adoption_boundary_survives_bounded_scans_and_partial_terminal(runtime, monkeypatch):
    state, path, sent = runtime
    monkeypatch.setattr(lifecycle, "_SCAN_BYTES", 1024)
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 512)
    history = [row for index in range(10) for row in turn_records(f"old-{index}")]
    rows = [*history, *turn_records("active")]
    write_rollout(path, rows, newline=False)
    # Adoption in the middle of the active terminal's final line.
    terminal = json.dumps(rows[-1])
    data = path.read_text()
    path.write_text(data[: -len(terminal)] + terminal[:30])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    with path.open("a") as stream:
        stream.write(terminal[30:] + "\n")
        for row in turn_records("new"):
            stream.write(json.dumps(row) + "\n")
    for _ in range(60):
        reconcile(state)
    assert len(sent) == 2
    receipts = {json.loads(file.read_text())["turn_id"] for file in (state / "turns").rglob("*.json")}
    assert receipts == {"active", "new"}


def test_delayed_rollout_adoption_uses_timestamp_without_importing_history(runtime, monkeypatch):
    state, path, sent = runtime
    adoption = handlers._iso_to_ms("2026-12-21T00:00:10.000Z") / 1000
    monkeypatch.setattr(lifecycle.time, "time", lambda: adoption)
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    old = turn_records("old")
    new = turn_records("new")
    for row in new:
        row["timestamp"] = "2026-12-21T00:00:11.000Z"
    write_rollout(path, [*old, *new])
    reconcile(state)
    assert len(sent) == 1
    assert "new" in json.dumps(sent)


def test_legacy_lifecycle_outbox_and_hints_survive_new_adoption_boundary(runtime, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, [*turn_records("queued"), *turn_records("other-history")])
    lifecycle.handle_lifecycle_event(hint(path, turn_id="queued"))
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: False)
    reconcile(state)
    entry_path = next((state / "sessions").glob("*.json"))
    entry = json.loads(entry_path.read_text())
    entry.pop("adoption", None)
    lifecycle._write(entry_path, entry)
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    path.unlink()
    reconcile(state)
    assert len(sent) == 1
    assert "queued" in json.dumps(sent)


def test_adoption_recovers_active_turn_with_oversized_post_boundary_terminal(runtime, monkeypatch):
    state, path, sent = runtime
    monkeypatch.setattr(lifecycle, "_SCAN_BYTES", 2048)
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 512)
    rows = turn_records("active", terminal=False)
    write_rollout(path, rows)
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    terminal = turn_records("active")[-1]
    terminal["payload"]["last_agent_message"] = "large-response" * 500
    with path.open("a") as stream:
        stream.write(json.dumps(terminal) + "\n")
    for _ in range(10):
        reconcile(state)
    assert len(sent) == 1
    assert "large-response" in json.dumps(sent)


@pytest.mark.parametrize("replacement", ["rotate", "truncate"])
def test_adoption_replaced_rollout_excludes_old_timestamps_but_keeps_new_turns(runtime, monkeypatch, replacement):
    state, path, sent = runtime
    cutoff = handlers._iso_to_ms("2026-12-21T00:00:10.000Z") / 1000
    monkeypatch.setattr(lifecycle.time, "time", lambda: cutoff)
    write_rollout(path, [*turn_records("old"), *turn_records("older-padding")])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    reconcile(state)
    new = turn_records("new")
    for row in new:
        row["timestamp"] = "2026-12-21T00:00:11.000Z"
    if replacement == "rotate":
        alternate = path.with_suffix(".replacement")
        write_rollout(alternate, [*turn_records("old"), *new])
        alternate.replace(path)
    else:
        write_rollout(path, [*turn_records("old"), *new])
    reconcile(state)
    assert len(sent) == 1
    assert "new" in json.dumps(sent)
    reconcile(state)
    assert len(sent) == 1


@pytest.mark.parametrize("timestamp", [None, "invalid", "2026-12-20T00:00:00.000Z"])
def test_delayed_history_without_new_timestamp_needs_explicit_turn_hint(runtime, timestamp):
    state, path, sent = runtime
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    rows = turn_records("old")
    for row in rows:
        if timestamp is None:
            row.pop("timestamp")
        else:
            row["timestamp"] = timestamp
    write_rollout(path, rows)
    reconcile(state)
    assert sent == []
    lifecycle.handle_lifecycle_event(hint(path, "Stop", turn_id="old"))
    reconcile(state)
    assert len(sent) == 1


def test_adoption_recovers_previously_scanned_legacy_lifecycle_turn(runtime):
    state, path, sent = runtime
    write_rollout(path, turn_records("queued"))
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    entry_path = next((state / "sessions").glob("*.json"))
    entry = json.loads(entry_path.read_text())
    entry.pop("adoption")
    lifecycle._write(entry_path, entry)
    namespace = entry_path.stem
    lifecycle._write(state / "scans" / f"{namespace}.json", {"started": ["queued"], "completed": ["queued"]})
    reconcile(state)
    assert len(sent) == 1
    assert "queued" in json.dumps(sent)


@pytest.mark.parametrize("logging", ["true", "false"])
def test_terminal_gated_payload_matches_notify_span_contract(runtime, monkeypatch, logging):
    state, path, sent = runtime
    for key in ("ARIZE_LOG_PROMPTS", "ARIZE_LOG_TOOL_DETAILS", "ARIZE_LOG_TOOL_CONTENT"):
        monkeypatch.setenv(key, logging)
    write_rollout(path, turn_records())
    baseline = []
    monkeypatch.setattr(handlers, "send_span_to_backend", lambda payload: baseline.append(payload) or True)
    handlers._handle_notify({"type": "agent-turn-complete", "thread-id": "s1", "turn-id": "t1"})
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert len(sent) == len(baseline) == 1
    assert canonical(sent[0]) == canonical(baseline[0])
    # Both paths share a builder, so parity alone cannot establish the span contract.
    parent, tool = spans(sent[0])
    attrs = {item["key"]: item["value"] for item in parent["attributes"]}
    tool_attrs = {item["key"]: item["value"] for item in tool["attributes"]}
    prompt, response, arguments, output = (
        (
            "distinctive-private-prompt",
            "distinctive-private-response",
            "distinctive-private-args",
            "distinctive-private-tool-output",
        )
        if logging == "true"
        else ("<redacted (26 chars)>", "<redacted (28 chars)>", "<redacted (24 chars)>", "<redacted (31 chars)>")
    )
    assert parent["name"] == "Turn 1"
    assert attrs["openinference.span.kind"] == {"stringValue": "LLM"}
    assert attrs["session.id"] == attrs["codex.thread_id"] == {"stringValue": "s1"}
    assert attrs["codex.turn_id"] == {"stringValue": "t1"}
    assert attrs["trace.number"] == {"stringValue": "1"}
    assert attrs["llm.model_name"] == {"stringValue": "gpt-6-luna"}
    assert attrs["input.value"] == {"stringValue": prompt}
    assert attrs["output.value"] == {"stringValue": response}
    assert attrs["llm.token_count.prompt"] == {"intValue": 10}
    assert attrs["llm.token_count.completion"] == {"intValue": 3}
    assert attrs["llm.token_count.total"] == {"intValue": 13}
    assert tool["name"] == "exec_command"
    assert tool_attrs["openinference.span.kind"] == {"stringValue": "TOOL"}
    assert tool_attrs["tool.name"] == {"stringValue": "exec_command"}
    assert tool_attrs["tool.id"] == tool_attrs["codex.tool.call_id"] == {"stringValue": "c1"}
    assert tool_attrs["session.id"] == {"stringValue": "s1"}
    assert tool_attrs["input.value"] == {"stringValue": arguments}
    assert tool_attrs["output.value"] == {"stringValue": output}
    assert not parent.get("parentSpanId")
    assert tool["parentSpanId"] == parent["spanId"]
    assert tool["traceId"] == parent["traceId"]
    assert parent["spanId"] != tool["spanId"]
    assert len(parent["traceId"]) == 32 and int(parent["traceId"], 16) != 0
    for span in (parent, tool):
        assert len(span["spanId"]) == 16 and int(span["spanId"], 16) != 0
    if logging == "false":
        assert "distinctive-private" not in json.dumps(sent[0])


@pytest.mark.parametrize("logging", [False, True])
@pytest.mark.parametrize("action_type", ["search", "open_page"])
@pytest.mark.parametrize("completed_at", ["missing", "integer", "invalid"])
def test_web_search_completed_rollout_matches_notify(runtime, monkeypatch, logging, action_type, completed_at):
    state, path, sent = runtime
    for key in ("ARIZE_LOG_PROMPTS", "ARIZE_LOG_TOOL_DETAILS", "ARIZE_LOG_TOOL_CONTENT"):
        monkeypatch.setenv(key, str(logging).lower())
    argument = "distinctive-web-query" if action_type == "search" else "https://example.com/distinctive-web-page"
    action = {"type": action_type, "query" if action_type == "search" else "url": argument}
    rows = [
        event("task_started", turn_id="t1"),
        event("user_message", 1, message="distinctive-private-prompt"),
        event("web_search_end", 2, call_id="ws_exact", action=action),
        record("response_item", {"type": "web_search_call", "status": "completed", "action": action}, 3),
        event("agent_message", 4, message="distinctive-private-response"),
        event(
            "task_complete",
            5,
            turn_id="t1",
            last_agent_message="distinctive-private-response",
            completed_at=handlers._iso_to_ms("2026-12-21T00:00:05.000Z") // 1000,
        ),
    ]
    if completed_at == "missing":
        rows[-1]["payload"].pop("completed_at")
    elif completed_at == "invalid":
        rows[-1]["payload"]["completed_at"] = "invalid"
    # Stop before task_complete cannot export the observed search prematurely.
    write_rollout(path, rows[:-1])
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert sent == []
    write_rollout(path, rows)
    baseline = []
    monkeypatch.setattr(handlers, "send_span_to_backend", lambda payload: baseline.append(payload) or True)
    handlers._handle_notify({"type": "agent-turn-complete", "thread-id": "s1", "turn-id": "t1"})
    reconcile(state)
    reconcile(state)
    assert len(sent) == len(baseline) == 1
    assert canonical(sent[0]) == canonical(baseline[0])
    parent, tool = spans(sent[0])
    attrs = {item["key"]: item["value"] for item in tool["attributes"]}
    name = "web_search" if action_type == "search" else "open_page"
    assert tool["name"] == name
    assert attrs["openinference.span.kind"] == {"stringValue": "TOOL"}
    assert attrs["tool.name"] == {"stringValue": name}
    assert attrs["tool.id"] == attrs["codex.tool.call_id"] == {"stringValue": "ws_exact"}
    assert attrs["input.value"] == {"stringValue": lifecycle.redact_content(logging, argument)}
    assert attrs["output.value"] == {"stringValue": lifecycle.redact_content(logging, "completed")}
    assert tool["status"] == {"code": 1}
    assert tool["parentSpanId"] == parent["spanId"]
    assert tool["traceId"] == parent["traceId"]
    assert tool["startTimeUnixNano"] == str(handlers._iso_to_ms(rows[2]["timestamp"]) * 1_000_000)
    assert tool["endTimeUnixNano"] == str(handlers._iso_to_ms(rows[3]["timestamp"]) * 1_000_000)
    if not logging:
        assert argument not in json.dumps(sent[0])
        assert "distinctive-private" not in json.dumps(sent[0])


@pytest.mark.parametrize("completed_at", [None, "invalid", True])
def test_no_tool_terminal_timing_matches_notify_fallback(runtime, monkeypatch, completed_at):
    state, path, sent = runtime
    terminal = event("task_complete", 5, turn_id="t1", last_agent_message="answer")
    if completed_at is not None:
        terminal["payload"]["completed_at"] = completed_at
    write_rollout(path, [event("task_started", turn_id="t1"), event("agent_message", 4, message="answer"), terminal])
    baseline = []
    monkeypatch.setattr(handlers, "send_span_to_backend", lambda payload: baseline.append(payload) or True)
    handlers._handle_notify({"type": "agent-turn-complete", "thread-id": "s1", "turn-id": "t1"})
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert len(sent) == len(baseline) == 1
    assert canonical(sent[0]) == canonical(baseline[0])
    (parent,) = spans(sent[0])
    assert parent["endTimeUnixNano"] == parent["startTimeUnixNano"]


def test_failed_export_retries_identical_ids_and_survives_new_invocation(runtime, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, turn_records())
    attempted = []
    monkeypatch.setattr(
        lifecycle, "send_span_to_backend", lambda payload: attempted.append(copy.deepcopy(payload)) or False
    )
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert len(attempted) == 1
    reconcile(state)
    assert len(attempted) == 2
    assert attempted[0] == attempted[1]
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    reconcile(state)
    reconcile(state)
    assert sent == [attempted[0]]


def test_retry_reapplies_stricter_privacy_without_changing_ids(runtime, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, turn_records())
    attempted = []
    monkeypatch.setattr(
        lifecycle, "send_span_to_backend", lambda payload: attempted.append(copy.deepcopy(payload)) or False
    )
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    for key in ("ARIZE_LOG_PROMPTS", "ARIZE_LOG_TOOL_DETAILS", "ARIZE_LOG_TOOL_CONTENT"):
        monkeypatch.setenv(key, "false")
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(copy.deepcopy(payload)) or True)
    reconcile(state)
    assert len(sent) == 1
    assert "distinctive-private" not in json.dumps(sent[0])
    assert [span["spanId"] for span in spans(sent[0])] == [span["spanId"] for span in spans(attempted[0])]
    assert "distinctive-private" not in "".join(file.read_text() for file in state.rglob("*.json"))


def test_hook_metadata_contains_no_content_or_unknown_arguments(runtime):
    state, path, _ = runtime
    payload = hint(path)
    payload["unknown"] = "distinctive-private-unknown"
    payload["api_key"] = "distinctive-private-credential"
    lifecycle.handle_lifecycle_event(payload)
    assert "distinctive-private" not in "".join(file.read_text() for file in state.rglob("*.json"))
    assert "queue-must" not in "".join(file.read_text() for file in state.rglob("*.json"))


def test_hook_does_not_parse_or_export_synchronously(runtime, monkeypatch):
    _, path, _ = runtime
    with (
        mock.patch.object(lifecycle, "reconcile_pending", side_effect=AssertionError("must detach")),
        mock.patch.object(handlers, "_extract_turn_from_rollout", side_effect=AssertionError("must not parse")),
    ):
        lifecycle.handle_lifecycle_event(hint(path))


def test_builder_has_no_transport_or_raw_debug_dump(runtime, monkeypatch):
    _, path, _ = runtime
    write_rollout(path, turn_records())
    turn = handlers._extract_turn_from_rollout(path, "t1")
    with (
        mock.patch.object(handlers, "send_span_to_backend", side_effect=AssertionError("pure builder")),
        mock.patch.object(handlers, "debug_dump", side_effect=AssertionError("no raw debug")),
    ):
        assert len(spans(handlers._build_turn_payload("s1", "t1", turn))) == 2


def test_redacted_failed_batches_are_byte_stable_on_retry(runtime, monkeypatch):
    state, path, _ = runtime
    for key in ("ARIZE_LOG_PROMPTS", "ARIZE_LOG_TOOL_DETAILS", "ARIZE_LOG_TOOL_CONTENT"):
        monkeypatch.setenv(key, "false")
    write_rollout(path, turn_records())
    attempts = []
    monkeypatch.setattr(
        lifecycle, "send_span_to_backend", lambda payload: attempts.append(copy.deepcopy(payload)) or False
    )
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    reconcile(state)
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]


def test_saved_outbox_retries_without_original_rollout(runtime, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, turn_records())
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: False)
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    path.unlink()
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    reconcile(state)
    assert len(sent) == 1


def test_strict_extractor_stops_exactly_at_terminal_and_checks_identity(runtime):
    _, path, _ = runtime
    write_rollout(
        path,
        [
            *turn_records(),
            event("agent_message", 7, message="must-not-replace-terminal"),
            {"type": "response_item", "payload": "malformed-later-record"},
        ],
    )
    turn = handlers._extract_turn_from_rollout(path, "t1", completed_only=True, session_id="s1")
    assert turn["assistant_output"] == "distinctive-private-response"
    assert handlers._extract_turn_from_rollout(path, "t1", completed_only=True, session_id="wrong") is None


def test_null_path_resolves_only_matching_session(runtime):
    state, path, sent = runtime
    write_rollout(path, turn_records())
    payload = hint(path)
    payload["transcript_path"] = None
    lifecycle.handle_lifecycle_event(payload)
    reconcile(state)
    assert len(sent) == 1


def test_spawn_failure_keeps_durable_pending(runtime, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, turn_records())

    def fail_spawn(root):
        raise OSError("simulated process failure")

    monkeypatch.setattr(lifecycle, "_start_worker", fail_spawn)
    with pytest.raises(OSError):
        lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert len(sent) == 1


def test_setting_removal_does_not_keep_old_logging_override(runtime, monkeypatch):
    from core.common import trace_settings_path

    state, path, sent = runtime
    settings = trace_settings_path("codex")
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(json.dumps({"env": {"ARIZE_LOG_PROMPTS": "false"}}))
    monkeypatch.delenv("ARIZE_LOG_PROMPTS", raising=False)
    write_rollout(path, turn_records())
    environment = lifecycle._Environment()
    try:
        environment.refresh()
        assert not lifecycle.env.log_prompts
        settings.write_text(json.dumps({"env": {}}))
        environment.refresh()
        assert lifecycle.env.log_prompts
    finally:
        environment.restore()


def test_tracing_disabled_defers_until_enabled_then_honors_cutoff(runtime, monkeypatch):
    from core.common import send_span, trace_settings_path

    state, path, sent = runtime
    write_rollout(path, turn_records())
    settings = trace_settings_path("codex")
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(json.dumps({"env": {"ARIZE_TRACE_ENABLED": "false"}}))
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert sent == []
    settings.write_text(
        json.dumps(
            {
                "env": {"ARIZE_TRACE_ENABLED": "true"},
                "trace_export_after_ns": handlers._iso_to_ms("2026-12-21T00:00:01.000Z") * 1_000_000,
            }
        )
    )
    monkeypatch.setattr(lifecycle, "send_span_to_backend", send_span)
    with mock.patch("core.common._post_otlp", side_effect=AssertionError("old turn must not export")):
        reconcile(state)
    assert all(json.loads(file.read_text())["status"] == "sent" for file in (state / "turns").rglob("*.json"))


def test_same_session_and_turn_in_distinct_codex_homes_do_not_collide(runtime, tmp_path, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, turn_records())
    homes = [tmp_path / "codex-a", tmp_path / "codex-b"]
    for home in homes:
        home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(home))
        lifecycle.handle_lifecycle_event(hint(path))
        reconcile(state)
    assert len(sent) == 2
    assert spans(sent[0])[0]["spanId"] != spans(sent[1])[0]["spanId"]
    assert len(list((state / "sessions").glob("*.json"))) == 2


@pytest.mark.parametrize(
    "malformed",
    [
        [],
        4,
        None,
        {"type": "response_item", "payload": "bad"},
        {"type": "turn_context", "payload": {"turn_id": "t1", "sandbox_policy": "bad"}},
        record("event_msg", {"type": "token_count", "info": "bad"}),
    ],
)
def test_complete_malformed_records_do_not_prevent_terminal_export(runtime, malformed):
    state, path, sent = runtime
    rows = turn_records()
    rows.insert(2, malformed)
    write_rollout(path, rows)
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert len(sent) == 1


def test_privacy_tightening_scrubs_outbox_even_while_tracing_disabled(runtime, monkeypatch):
    state, path, _ = runtime
    write_rollout(path, turn_records())
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: False)
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert "distinctive-private" in "".join(file.read_text() for file in (state / "turns").rglob("*.json"))
    monkeypatch.setenv("ARIZE_TRACE_ENABLED", "false")
    for key in ("ARIZE_LOG_PROMPTS", "ARIZE_LOG_TOOL_DETAILS", "ARIZE_LOG_TOOL_CONTENT"):
        monkeypatch.setenv(key, "false")
    reconcile(state)
    assert "distinctive-private" not in "".join(file.read_text() for file in (state / "turns").rglob("*.json"))


def test_installation_tombstone_survives_hints_and_blocks_new_exports(runtime):
    state, path, sent = runtime
    write_rollout(path, turn_records())
    assert lifecycle.set_installation_enabled(False) is True
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert sent == []
    assert json.loads((state / "control.json").read_text())["installation_enabled"] is False
    assert lifecycle.set_installation_enabled(True) is False
    reconcile(state)
    assert len(sent) == 1


@pytest.mark.parametrize("large_terminal", [False, True])
def test_large_records_advance_bounded_metadata_cursor_without_losing_content(runtime, monkeypatch, large_terminal):
    state, path, sent = runtime
    monkeypatch.setattr(lifecycle, "_SCAN_BYTES", 64 * 1024)
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 8192)
    rows = turn_records()
    large = "distinctive-private-large-" + "x" * (1024 * 1024 + 37)
    if large_terminal:
        rows[-1]["payload"]["last_agent_message"] = large
    else:
        rows[4]["payload"]["output"] = large
    write_rollout(path, rows)
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    cursor = next((state / "scans").glob("*.json"))
    first_offset = json.loads(cursor.read_text())["offset"]
    assert 0 < first_offset <= 64 * 1024
    assert sent == []
    for _ in range(25):
        reconcile(state)
        if sent:
            break
    assert len(sent) == 1
    assert large in json.dumps(sent[0])
    assert "distinctive-private" not in cursor.read_text()


def test_scan_cursor_recovers_after_rotation_and_truncation(runtime):
    state, path, sent = runtime
    write_rollout(path, turn_records(terminal=False))
    lifecycle.handle_lifecycle_event(hint(path))
    reconcile(state)
    assert sent == []
    replacement = path.with_suffix(".new")
    write_rollout(replacement, turn_records())
    replacement.replace(path)
    reconcile(state)
    assert len(sent) == 1
    write_rollout(path, turn_records("t2"))
    lifecycle.handle_lifecycle_event(hint(path, turn_id="t2"))
    reconcile(state)
    assert len(sent) == 2
    assert next((state / "scans").glob("*.json")).is_file()


def test_worker_checks_deadline_between_exports(runtime, monkeypatch):
    state, path, sent = runtime
    write_rollout(path, [])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    write_rollout(path, [*turn_records("t1"), *turn_records("t2")])
    clock = [0.0]
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])

    def send(payload):
        sent.append(payload)
        clock[0] += 10
        return True

    monkeypatch.setattr(lifecycle, "send_span_to_backend", send)
    lifecycle.reconcile_pending(state_root=state, timeout_seconds=0.1)
    assert len(sent) == 1
    reconcile(state)
    assert len(sent) == 2


def test_single_pass_caps_export_work_without_dropping_pending(runtime, monkeypatch):
    state, path, sent = runtime
    monkeypatch.setattr(lifecycle, "_MAX_EXPORTS_PER_PASS", 2)
    write_rollout(path, [])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    write_rollout(path, [row for index in range(5) for row in turn_records(f"t{index}")])
    reconcile(state)
    assert len(sent) == 2
    reconcile(state)
    assert len(sent) == 4
    reconcile(state)
    assert len(sent) == 5


@pytest.fixture
def processes(tmp_path):
    """Actual hook/worker processes and a local OTLP server, isolated from user state."""
    received = queue.Queue()
    release = threading.Event()
    release.set()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.put(self.rfile.read(int(self.headers["Content-Length"])))
            release.wait(10)
            try:
                self.send_response(200)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    codex_home.mkdir()
    state = tmp_path / "state"
    path = tmp_path / "rollout.jsonl"
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(("ARIZE_", "PHOENIX_", "OTEL_"))
    }
    environment.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "CODEX_HOME": str(codex_home),
            "ARIZE_CODEX_LIFECYCLE_STATE": str(state),
            "PHOENIX_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
            "PHOENIX_PROJECT": "lifecycle-test",
            "PHOENIX_API_KEY": "",
            "ARIZE_TRACE_ENABLED": "true",
            "ARIZE_LOG_PROMPTS": "true",
            "ARIZE_LOG_TOOL_DETAILS": "true",
            "ARIZE_LOG_TOOL_CONTENT": "true",
            "ARIZE_LOG_FILE": str(tmp_path / "hook.log"),
        }
    )
    children = []

    def start(*arguments, stdin=None):
        child = subprocess.Popen(
            [sys.executable, *arguments],
            env=environment,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        children.append(child)
        if stdin is not None:
            child.stdin.write(stdin.encode())
            child.stdin.close()
            child.stdin = None
        return child

    yield state, path, received, release, start
    release.set()
    for child in children:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)
    stop = subprocess.run(
        [
            sys.executable,
            "-c",
            "from tracing.codex.hooks.lifecycle import set_installation_enabled; set_installation_enabled(False)",
        ],
        env=environment,
        capture_output=True,
        timeout=20,
    )
    assert stop.returncode == 0
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def enqueue_process(start, path, *, event_name="Stop", turn_id="t1", crash=False):
    launch = "lambda root: __import__('os')._exit(17)" if crash else "lambda root: None"
    child = start(
        "-c",
        f"from tracing.codex.hooks import lifecycle as l; l._start_worker = {launch}; l.main()",
        stdin=json.dumps(hint(path, event_name, turn_id)),
    )
    stdout, stderr = child.communicate(timeout=5)
    assert child.returncode == (17 if crash else 0), stderr.decode()
    assert stdout == b""


def test_real_first_hint_timeout_recovers_via_cli_without_another_hook(processes):
    state, path, received, _, start = processes
    write_rollout(path, turn_records())
    lifecycle._prepare(state)
    with lifecycle._coordinator(state):
        child = start(
            "-m",
            "core.cli",
            "hook",
            "codex",
            "stop",
            "PRIVATE_UNKNOWN_ARG_SENTINEL",
            stdin=json.dumps({**hint(path), "api_key": "PRIVATE_CREDENTIAL_SENTINEL"}),
        )
        stdout, stderr = child.communicate(timeout=5)
        assert child.returncode == 0
        assert stdout == b""
        assert b"PRIVATE_" not in stderr
        diagnostics = (state.parent / "hook.log").read_text()
        assert "PRIVATE_" not in diagnostics
        assert "queue-must-not-retain" not in diagnostics
        assert not list((state / "sessions").glob("*.json"))
        pending = list((state / "intake").glob("*.json"))
        assert len(pending) == 1
        assert "PRIVATE_" not in pending[0].read_text()
    worker = start("-m", "core.cli", "hook", "codex", "reconcile")
    assert received.get(timeout=5)
    stdout, stderr = worker.communicate(timeout=5)
    assert worker.returncode == 0, stderr.decode()
    assert stdout == b""
    again = start("-m", "core.cli", "hook", "codex", "reconcile")
    assert again.wait(timeout=5) == 0
    with pytest.raises(queue.Empty):
        received.get(timeout=0.2)


def test_real_invalid_lifecycle_input_has_private_diagnostic_and_no_state(processes):
    state, _, received, _, start = processes
    child = start(
        "-m",
        "core.cli",
        "hook",
        "codex",
        "stop",
        "PRIVATE_UNKNOWN_ARG_SENTINEL",
        stdin='{"prompt":"PRIVATE_PROMPT_SENTINEL","api_key":"PRIVATE_CREDENTIAL_SENTINEL",BROKEN',
    )
    stdout, stderr = child.communicate(timeout=5)
    assert child.returncode == 0  # Lifecycle hooks fail open for the harness.
    assert stdout == b""
    assert b"PRIVATE_" not in stderr
    assert "PRIVATE_" not in (state.parent / "hook.log").read_text()
    assert not list(state.rglob("*.json"))
    with pytest.raises(queue.Empty):
        received.get(timeout=0.2)


def test_real_hook_detaches_and_waits_for_complete_delayed_terminal(processes):
    state, path, received, _, start = processes
    rows = turn_records(terminal=False)
    write_rollout(path, rows)
    child = start("-m", "tracing.codex.hooks.lifecycle", stdin=json.dumps(hint(path)))
    stdout, stderr = child.communicate(timeout=5)
    assert child.returncode == 0
    assert stdout == b""
    assert b"distinctive-private" not in stderr
    with pytest.raises(queue.Empty):
        received.get(timeout=0.2)
    terminal = json.dumps(turn_records()[-1])
    with path.open("a") as stream:
        stream.write(terminal)
    with pytest.raises(queue.Empty):
        received.get(timeout=0.2)
    with path.open("a") as stream:
        stream.write("\n")
    assert received.get(timeout=5)
    for _ in range(2):
        child = start("-m", "tracing.codex.hooks.lifecycle", stdin=json.dumps(hint(path)))
        assert child.wait(timeout=5) == 0
    with pytest.raises(queue.Empty):
        received.get(timeout=0.3)
    assert list((state / "turns").rglob("*.json"))


def test_real_concurrent_workers_export_one_terminal_batch(processes):
    _, path, received, release, start = processes
    write_rollout(path, turn_records())
    enqueue_process(start, path)
    release.clear()
    workers = [start("-m", "tracing.codex.hooks.lifecycle", "--worker") for _ in range(8)]
    assert received.get(timeout=5)
    with pytest.raises(queue.Empty):
        received.get(timeout=0.2)
    release.set()
    for worker in workers:
        stdout, stderr = worker.communicate(timeout=5)
        assert worker.returncode == 0, stderr.decode()
        assert stdout == b""
    with pytest.raises(queue.Empty):
        received.get(timeout=0.2)


def test_real_crash_after_enqueue_is_recovered_without_a_new_stop(processes):
    _, path, received, _, start = processes
    write_rollout(path, turn_records())
    enqueue_process(start, path, crash=True)
    worker = start("-m", "tracing.codex.hooks.lifecycle", "--worker")
    assert received.get(timeout=5)
    assert worker.wait(timeout=5) == 0
    with pytest.raises(queue.Empty):
        received.get(timeout=0.2)


def test_real_crash_after_remote_accept_retries_same_otlp_ids(processes):
    state, path, received, release, start = processes
    write_rollout(path, turn_records())
    enqueue_process(start, path)
    release.clear()
    first = start("-m", "tracing.codex.hooks.lifecycle", "--worker")
    accepted = received.get(timeout=5)
    assert any(json.loads(file.read_text()).get("status") == "pending" for file in (state / "turns").rglob("*.json"))
    first.kill()
    first.wait(timeout=5)
    release.set()
    second = start("-m", "tracing.codex.hooks.lifecycle", "--worker")
    assert received.get(timeout=5) == accepted
    assert second.wait(timeout=5) == 0
    third = start("-m", "tracing.codex.hooks.lifecycle", "--worker")
    assert third.wait(timeout=5) == 0
    with pytest.raises(queue.Empty):
        received.get(timeout=0.2)


def test_real_disable_waits_for_inflight_send_then_blocks_new_exports(processes):
    state, path, received, release, start = processes
    rows = turn_records()
    write_rollout(path, rows)
    enqueue_process(start, path)
    release.clear()
    worker = start("-m", "tracing.codex.hooks.lifecycle", "--worker")
    assert received.get(timeout=5)
    disable = start(
        "-c", "from tracing.codex.hooks.lifecycle import set_installation_enabled; set_installation_enabled(False)"
    )
    time.sleep(0.2)
    assert disable.poll() is None
    release.set()
    assert disable.wait(timeout=5) == 0
    assert worker.wait(timeout=5) == 0
    assert json.loads((state / "control.json").read_text())["installation_enabled"] is False
    write_rollout(path, [*rows, *turn_records("t2")])
    enqueue_process(start, path, turn_id="t2")
    retry = start("-m", "tracing.codex.hooks.lifecycle", "--worker")
    assert retry.wait(timeout=5) == 0
    with pytest.raises(queue.Empty):
        received.get(timeout=0.3)


def test_real_hook_invalid_json_does_not_echo_sensitive_values(processes):
    _, _, _, _, start = processes
    secret = "distinctive-private-unknown-credential-prompt"
    child = start("-m", "tracing.codex.hooks.lifecycle", stdin='{"' + secret)
    stdout, stderr = child.communicate(timeout=5)
    assert child.returncode == 0
    assert stdout == b""
    assert secret.encode() not in stderr


def test_65_settled_sessions_exit_after_one_cycle_retaining_receipts(runtime, monkeypatch):
    state, path, sent = runtime
    for index in range(65):
        session_id = f"session-{index}"
        rollout = path.with_name(f"rollout-{index}.jsonl")
        write_rollout(rollout, turn_records(), session_id=session_id)
        lifecycle.handle_lifecycle_event(hint(rollout, session_id=session_id))
    for _ in range(12):
        reconcile(state)
    assert len(sent) == 65
    roots = [spans(payload)[0] for payload in sent]
    assert len({span["traceId"] for span in roots}) == 65
    for payload in sent:
        parent, child = spans(payload)
        assert child["parentSpanId"] == parent["spanId"]
        assert child["traceId"] == parent["traceId"]
    receipts = {file: file.read_bytes() for file in (state / "turns").rglob("*.json")}
    assert len(receipts) == 65
    assert all(json.loads(data)["status"] == "sent" for data in receipts.values())
    visited = []
    original = lifecycle._reconcile_session

    def observe(root, entry, environment, budget):
        visited.append(entry["session_id"])
        return original(root, entry, environment, budget)

    clock = [0.0]
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(lifecycle.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(lifecycle, "_reconcile_session", observe)
    lifecycle.reconcile_pending(state_root=state, timeout_seconds=1)
    assert len(visited) == len(set(visited)) == 65
    assert clock[0] < 1
    assert len(sent) == 65
    assert all(file.read_bytes() == data for file, data in receipts.items())


@pytest.mark.parametrize("source", ["delayed", "rotate", "truncate"])
def test_oversized_active_terminal_uses_exact_timestamp_on_adoption_fallback(runtime, monkeypatch, source):
    state, path, sent = runtime
    monkeypatch.setattr(lifecycle, "_SCAN_BYTES", 2048)
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 512)
    cutoff = handlers._iso_to_ms("2026-12-21T00:00:10.000Z") / 1000
    monkeypatch.setattr(lifecycle.time, "time", lambda: cutoff)
    if source != "delayed":
        write_rollout(path, turn_records("pre-adoption-padding"))
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    rows = turn_records("active")
    rows[-1]["timestamp"] = "2026-12-21T00:00:11.000Z"
    rows[-1]["payload"]["last_agent_message"] = "large-response" * 500
    if source == "rotate":
        replacement = path.with_suffix(".replacement")
        write_rollout(replacement, rows)
        replacement.replace(path)
    else:
        write_rollout(path, rows)
    for _ in range(10):
        reconcile(state)
    assert len(sent) == 1
    assert "large-response" in json.dumps(sent)
    assert "terminal_event_ms" not in json.dumps(sent)


@pytest.mark.parametrize("timestamp", [None, "invalid", "2026-12-21T00:00:06.000Z"])
def test_unrelated_oversized_fresh_record_cannot_claim_old_or_unknown_terminal(runtime, monkeypatch, timestamp):
    state, path, sent = runtime
    monkeypatch.setattr(lifecycle, "_SCAN_BYTES", 2048)
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 512)
    cutoff = handlers._iso_to_ms("2026-12-21T00:00:10.000Z") / 1000
    monkeypatch.setattr(lifecycle.time, "time", lambda: cutoff)
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    rows = turn_records("history")
    # Deliberately make fallback completed_at fresh. It is not event evidence.
    rows[-1]["payload"]["completed_at"] = int(cutoff + 1)
    rows[-1]["payload"]["last_agent_message"] = "large-response" * 500
    if timestamp is None:
        rows[-1].pop("timestamp")
    else:
        rows[-1]["timestamp"] = timestamp
    unrelated = event("agent_message", message="unrelated-large-message" * 500)
    unrelated["timestamp"] = "2026-12-21T00:00:11.000Z"
    write_rollout(path, [*rows, unrelated])
    for _ in range(10):
        reconcile(state)
    assert sent == []
    assert not list((state / "turns").rglob("*.json"))


@pytest.mark.parametrize("timestamp", [None, "invalid", "2026-12-21T00:00:11.000Z"])
def test_extractor_keeps_terminal_event_timestamp_separate_from_span_fallback(runtime, timestamp):
    _, path, _ = runtime
    rows = turn_records()
    if timestamp is None:
        rows[-1].pop("timestamp")
    else:
        rows[-1]["timestamp"] = timestamp
    write_rollout(path, rows)
    turn = handlers._extract_turn_from_rollout(path, "t1", completed_only=True, session_id="s1")
    assert turn is not None
    assert turn["terminal_event_ms"] == (handlers._iso_to_ms(timestamp) or None)
    assert turn["turn_end_ms"] > 0


def test_pre_adoption_oversized_tool_output_does_not_hide_later_oversized_terminal(runtime, monkeypatch):
    state, path, sent = runtime
    monkeypatch.setattr(lifecycle, "_SCAN_BYTES", 2048)
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 512)
    rows = turn_records("active", terminal=False)
    rows[4]["payload"]["output"] = "large-tool-output" * 500
    write_rollout(path, rows)
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    terminal = turn_records("active")[-1]
    terminal["payload"]["last_agent_message"] = "large-final-response" * 500
    with path.open("a") as stream:
        stream.write(json.dumps(terminal) + "\n")
    for _ in range(20):
        reconcile(state)
    assert len(sent) == 1
    assert "large-final-response" in json.dumps(sent)


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_terminal_ownership_offset_counts_binary_unicode_bytes(runtime, newline):
    _, path, _ = runtime
    rows = [record("session_meta", {"id": "s1"}), *turn_records()]
    rows[3]["payload"]["message"] = "multibyte: 中文 😀"
    initial = json.dumps(rows[0]).encode() + newline
    path.write_bytes(initial)
    boundary = lifecycle._adoption_boundary(path)
    terminal_bytes = newline.join(json.dumps(row, ensure_ascii=False).encode() for row in rows) + newline
    trailing = json.dumps(event("agent_message", message="unrelated trailing row")).encode() + newline
    path.write_bytes(terminal_bytes + trailing)
    turn = handlers._extract_turn_from_rollout(
        path, "t1", completed_only=True, session_id="s1", ownership_boundary=boundary
    )
    assert turn["terminal_end_offset"] == len(terminal_bytes)
    assert turn["ownership_prefix_matches"] is True
    assert turn["terminal_end_offset"] > boundary["offset"]
    assert len(terminal_bytes) > len(terminal_bytes.decode())


def test_historical_oversized_terminal_and_later_unrelated_oversize_do_not_gain_ownership(runtime, monkeypatch):
    state, path, sent = runtime
    monkeypatch.setattr(lifecycle, "_SCAN_BYTES", 2048)
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 512)
    rows = turn_records("history")
    rows[-1]["payload"]["last_agent_message"] = "large-history-response" * 500
    write_rollout(path, rows)
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    with path.open("a") as stream:
        stream.write(json.dumps(event("agent_message", message="unrelated" * 1000)) + "\n")
    for _ in range(20):
        reconcile(state)
    assert sent == []
    assert not list((state / "turns").rglob("*.json"))


@pytest.mark.parametrize("incomplete_history", [False, True])
def test_fallback_terminal_checks_are_fair_and_cache_rejected_history(runtime, monkeypatch, incomplete_history):
    state, path, sent = runtime
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 512)
    cutoff = handlers._iso_to_ms("2026-12-21T00:00:10.000Z") / 1000
    monkeypatch.setattr(lifecycle.time, "time", lambda: cutoff)
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=""))
    old = turn_records("a-history", terminal=not incomplete_history)
    old[4]["payload"]["output"] = "large-history-tool" * 500
    fresh = turn_records("z-new")
    for row in fresh:
        row["timestamp"] = "2026-12-21T00:00:11.000Z"
    write_rollout(path, [*old, *fresh])
    original = handlers._extract_turn_from_rollout
    clock = [0.0]
    calls = []
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(lifecycle.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def slow_extract(path, turn_id, **kwargs):
        calls.append(turn_id)
        clock[0] += 0.25
        return original(path, turn_id, **kwargs)

    monkeypatch.setattr(handlers, "_extract_turn_from_rollout", slow_extract)
    for _ in range(3):
        lifecycle.reconcile_pending(state_root=state, timeout_seconds=0.2)
    assert len(sent) == 1
    assert "z-new" in json.dumps(sent)
    assert calls.count("z-new") == 1
    if not incomplete_history:
        assert calls.count("a-history") == 1
        # A later explicit lifecycle hint must override the discovery rejection.
        lifecycle.handle_lifecycle_event(hint(path, turn_id="a-history"))
        reconcile(state)
        assert len(sent) == 2
        assert "a-history" in json.dumps(sent[-1])
