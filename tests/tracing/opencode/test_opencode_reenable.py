"""Tests for turning OpenCode tracing off and back on: off-period activity is never sent."""

from __future__ import annotations

import json
from unittest import mock

import pytest

from core.common import StateManager, set_harness_tracing, trace_settings_path
from tracing.opencode.hooks import handlers

SID = "ses_test"
OFF_AT = 2500  # get_timestamp_ms() during tracing-off calls; (a) is before it, (c) after.


@pytest.fixture(autouse=True)
def isolate_state_dir(tmp_path, monkeypatch):
    state_dir = tmp_path / "opencode-state"
    monkeypatch.setattr("tracing.opencode.hooks.adapter.STATE_DIR", state_dir)
    monkeypatch.setattr("tracing.opencode.hooks.handlers.STATE_DIR", state_dir)


@pytest.fixture
def state(tmp_path):
    sm = StateManager(
        state_dir=tmp_path / "opencode-state",
        state_file=tmp_path / "opencode-state" / f"state_{SID}.json",
        lock_path=tmp_path / "opencode-state" / f".lock_{SID}",
    )
    sm.init_state()
    sm.set("session_id", SID)
    sm.set("project_name", "proj")
    return sm


@pytest.fixture
def spans(state):
    sent = []
    with (
        mock.patch("tracing.opencode.hooks.handlers._send_span_async", side_effect=sent.append),
        mock.patch("tracing.opencode.hooks.handlers.resolve_session", side_effect=lambda *_a, **_k: state),
    ):
        yield sent


def _tool(call_id, message_id, session_id=SID, tool="bash", start=0, status="completed"):
    return {
        "type": "tool",
        "callID": call_id,
        "tool": tool,
        "sessionID": session_id,
        "messageID": message_id,
        "state": {
            "status": status,
            "input": {"command": "ls"},
            "output": "out",
            "time": {"start": start, "end": start},
        },
    }


def _user(uid, created, text, session_id=SID):
    return {
        "info": {"id": uid, "sessionID": session_id, "role": "user", "time": {"created": created}},
        "parts": [{"type": "text", "text": text, "sessionID": session_id, "messageID": uid}],
    }


def _assistant(mid, parent, created, text, tools=(), completed=True, session_id=SID):
    time_block = {"created": created}
    if completed:
        time_block["completed"] = created + 10
    return {
        "info": {
            "id": mid,
            "sessionID": session_id,
            "role": "assistant",
            "parentID": parent,
            "modelID": "m",
            "providerID": "p",
            "time": time_block,
            "tokens": {"input": 1, "output": 1, "cache": {}},
        },
        "parts": [{"type": "text", "text": text, "sessionID": session_id, "messageID": mid}, *tools],
    }


def _payload(kind, messages, children=()):
    return {"type": kind, "sessionID": SID, "messages": messages, "childSessions": list(children)}


def _set_tracing(enabled, via):
    if via == "cli":
        set_harness_tracing("opencode", enabled)
        return
    path = trace_settings_path("opencode")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": {"ARIZE_TRACE_ENABLED": "true" if enabled else "false"}}))


def _run(payload, now=None):
    """Run main() on *payload*; *now* pins get_timestamp_ms() for the call."""
    clock = {} if now is None else {"get_timestamp_ms": mock.Mock(return_value=now)}
    with mock.patch.multiple("tracing.opencode.hooks.handlers", _read_stdin=mock.Mock(return_value=payload), **clock):
        handlers.main()


def _summary(sent):
    out = []
    for payload in sent:
        span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        attrs = {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}
        out.append((span["name"], attrs.get("input.value"), attrs.get("llm.message_id") or attrs.get("tool.call_id")))
    return out


def _texts(sent):
    return json.dumps(sent)


A = [_user("u1", 1000, "prompt-a"), _assistant("a1", "u1", 1100, "reply-a", [_tool("t1", "a1", start=1150)])]
B = [_user("u2", 2000, "prompt-b"), _assistant("a2", "u2", 2100, "reply-b", [_tool("t2", "a2", start=2150)])]
C = [_user("u3", 3000, "prompt-c"), _assistant("a3", "u3", 3100, "reply-c", [_tool("t3", "a3", start=3150)])]


class TestOnOffOn:
    @pytest.mark.parametrize("via", ["file", "cli"])
    def test_off_period_is_never_sent(self, spans, via):
        _set_tracing(True, via)
        _run(_payload("close", A))
        assert sorted(s[0] for s in _summary(spans)) == ["LLM: m", "Turn", "bash"]
        spans.clear()

        _set_tracing(False, via)
        _run(_payload("reconcile", A + B), now=OFF_AT)
        _run(_payload("close", A + B), now=OFF_AT)
        assert spans == []

        _set_tracing(True, via)
        _run(_payload("reconcile", A + B + C))
        _run(_payload("close", A + B + C))
        summary = _summary(spans)
        assert sorted(s[0] for s in summary) == ["LLM: m", "Turn", "bash"]
        assert {s[2] for s in summary} == {None, "a3", "t3"}
        assert "prompt-b" not in _texts(spans) and "reply-b" not in _texts(spans)
        assert "prompt-a" not in _texts(spans)

    def test_off_from_session_start(self, spans):
        _set_tracing(False, "file")
        _run(_payload("close", B), now=OFF_AT)
        _set_tracing(True, "file")
        _run(_payload("close", B + C))
        assert {s[2] for s in _summary(spans)} == {None, "a3", "t3"}
        assert "prompt-b" not in _texts(spans)

    def test_on_throughout_writes_no_watermark(self, spans, state):
        _run(_payload("close", A))
        _run(_payload("close", A + C))
        assert state.get("tracing_off_seen_ms") is None
        assert len(spans) == 6


class TestOffMidTurn:
    def test_open_turn_is_closed_without_a_span(self, spans, state):
        streaming = [A[0], _assistant("a1", "u1", 1100, "reply-a", completed=False)]
        _run(_payload("reconcile", [A[0], _assistant("a0", "u1", 1050, "early")]))
        assert state.get("current_trace_id")
        spans.clear()

        _set_tracing(False, "file")
        _run(_payload("close", streaming), now=OFF_AT)
        assert spans == []
        assert state.get("current_trace_id") is None
        assert state.get("closed_user_u1") == "1"

        _set_tracing(True, "file")
        _run(_payload("close", [A[0], _assistant("a1", "u1", 1100, "reply-a")] + C))
        summary = _summary(spans)
        assert [s for s in summary if s[0] == "Turn"] == [("Turn", "prompt-c", None)]
        assert "a1" not in {s[2] for s in summary}

    def test_message_streaming_at_reenable_is_not_sent(self, spans):
        _set_tracing(False, "file")
        _run(_payload("reconcile", [B[0], _assistant("a2", "u2", 2100, "reply-b", completed=False)]), now=OFF_AT)
        _set_tracing(True, "file")
        _run(_payload("close", B + C))
        assert "reply-b" not in _texts(spans)


class TestWatermark:
    def test_failed_off_walk_is_covered_by_watermark(self, spans, state):
        _set_tracing(False, "file")
        with mock.patch("tracing.opencode.hooks.handlers._mark_message", side_effect=RuntimeError("boom")):
            _run(_payload("close", B), now=OFF_AT)
        assert state.get("tracing_off_seen_ms") == str(OFF_AT)
        assert state.get("emitted_msg_a2") is None

        _set_tracing(True, "file")
        _run(_payload("close", B + C))
        assert {s[2] for s in _summary(spans)} == {None, "a3", "t3"}
        assert "prompt-b" not in _texts(spans)

    def test_missing_timestamp_is_still_sent(self, spans, state):
        state.set("tracing_off_seen_ms", str(OFF_AT))
        undated = _assistant("a9", "u3", 0, "undated")
        undated["info"]["time"] = {"completed": 3200}
        _run(_payload("close", [C[0], undated]))
        assert "a9" in {s[2] for s in _summary(spans)}

    def test_invalid_watermark_filters_nothing(self, spans, state):
        state.set("tracing_off_seen_ms", "not-a-number")
        _run(_payload("close", B))
        assert {s[2] for s in _summary(spans)} == {None, "a2", "t2"}


def _child(messages, created=1200, updated=1300):
    return {
        "sessionID": "ses_child",
        "parentSessionID": SID,
        "parentCallID": "task1",
        "info": {
            "id": "ses_child",
            "parentID": SID,
            "agent": "general",
            "time": {"created": created, "updated": updated},
        },
        "messages": messages,
    }


class TestSubagent:
    def test_subagent_running_across_off_period_sends_no_agent_span(self, spans, state):
        task_msg = _assistant("a1", "u1", 1100, "delegating", [_tool("task1", "a1", tool="task", start=1150)])
        child_a = [
            _user("cu1", 1200, "child-prompt", session_id="ses_child"),
            _assistant("ca1", "cu1", 1210, "child-a", session_id="ses_child"),
        ]
        child_b = child_a + [_assistant("ca2", "cu1", 2200, "child-b", session_id="ses_child")]

        _run(_payload("reconcile", [A[0], task_msg], [_child(child_a)]))
        assert "ca1" in {s[2] for s in _summary(spans)}
        assert state.get("pending_child_finalizers")
        spans.clear()

        _set_tracing(False, "file")
        _run(_payload("close", [A[0], task_msg], [_child(child_b, updated=2300)]), now=OFF_AT)
        assert spans == []
        assert state.get("pending_child_finalizers") is None

        _set_tracing(True, "file")
        _run(_payload("close", [A[0], task_msg] + C, [_child(child_b, updated=2300)]))
        names = {s[0] for s in _summary(spans)}
        assert "Agent: general" not in names
        assert "child-b" not in _texts(spans)
        assert {s[2] for s in _summary(spans)} == {None, "a3", "t3"}


class TestReviewFollowups:
    def test_late_reply_to_off_period_turn_is_dropped(self, spans):
        _set_tracing(False, "file")
        _run(_payload("reconcile", [B[0], _assistant("a2", "u2", 2100, "reply-b", completed=False)]), now=OFF_AT)

        _set_tracing(True, "file")
        late = _assistant("a2b", "u2", 2600, "late-b", [_tool("t2b", "a2b", start=2650)])
        _run(_payload("reconcile", [B[0], late, C[0]]))
        _run(_payload("close", [B[0], late] + C))

        assert "late-b" not in _texts(spans)
        assert {s[2] for s in _summary(spans)} == {None, "a3", "t3"}
        assert all(s[1] == "prompt-c" for s in _summary(spans) if s[0] in ("Turn", "LLM: m"))

    def test_late_reply_to_turn_closed_while_on_keeps_current_behaviour(self, spans, state):
        # Only turns closed while tracing was off are checked; others behave as on main.
        state.set("tracing_off_seen_ms", "0")
        _run(_payload("close", A))
        spans.clear()
        late = _assistant("a1b", "u1", 1500, "late-a")
        _run(_payload("reconcile", A + [late, C[0]]))
        _run(_payload("close", A + [late] + C))
        assert "a1b" in {s[2] for s in _summary(spans)}

    def test_watermark_uses_time_tracing_was_seen_off(self, spans, state):
        clock = {"now": OFF_AT}
        real_lock = handlers.FileLock

        class SlowLock(real_lock):
            def __enter__(self):
                clock["now"] = 9999  # tracing resumes while this hook waits for the lock
                return super().__enter__()

        _set_tracing(False, "file")
        with mock.patch.multiple(
            "tracing.opencode.hooks.handlers",
            _read_stdin=mock.Mock(return_value=_payload("close", B)),
            get_timestamp_ms=lambda: clock["now"],
            FileLock=SlowLock,
        ):
            handlers.main()
        assert state.get("tracing_off_seen_ms") == str(OFF_AT)

        _set_tracing(True, "file")
        _run(_payload("close", B + C))
        assert {s[2] for s in _summary(spans)} == {None, "a3", "t3"}

    def test_watermark_never_moves_back(self, spans, state):
        state.set("tracing_off_seen_ms", "5000")
        _set_tracing(False, "file")
        _run(_payload("close", B), now=OFF_AT)
        assert state.get("tracing_off_seen_ms") == "5000"

    @pytest.mark.parametrize("turns", [10, 200])
    def test_off_pass_reads_and_writes_state_a_fixed_number_of_times(self, spans, state, turns):
        history = []
        for i in range(turns):
            history.append(_user(f"u{i}", 1000 + i, "p"))
            history.append(_assistant(f"a{i}", f"u{i}", 1000 + i, "r", [_tool(f"t{i}", f"a{i}")]))
        _set_tracing(False, "file")
        with (
            mock.patch.object(StateManager, "_read", autospec=True, side_effect=StateManager._read) as reads,
            mock.patch.object(StateManager, "_write", autospec=True, side_effect=StateManager._write) as writes,
        ):
            _run(_payload("close", history), now=OFF_AT)
        assert writes.call_count <= 3
        assert reads.call_count <= 8
        assert state.get(f"emitted_tool_t{turns - 1}") == "1"


class TestOffPassFailureWithOpenTurn:
    def _fail_batch_write(self):
        real_write = StateManager._write
        calls = {"n": 0}

        def write(self, data):
            calls["n"] += 1
            if calls["n"] > 1:
                raise OSError("disk full")
            real_write(self, data)

        return mock.patch.object(StateManager, "_write", autospec=True, side_effect=write)

    def _fail_walk(self):
        return mock.patch("tracing.opencode.hooks.handlers._mark_message", side_effect=[None, RuntimeError("boom")])

    @pytest.mark.parametrize("failure", ["_fail_batch_write", "_fail_walk"])
    def test_off_period_reply_is_never_sent(self, spans, state, failure):
        _run(_payload("reconcile", [A[0], _assistant("a0", "u1", 1050, "early")]))
        assert state.get("current_trace_id")
        spans.clear()

        off_reply = _assistant("a1", "u1", 1100, "off-period-reply")
        snapshot = [A[0], _assistant("a0", "u1", 1050, "early"), off_reply]
        _set_tracing(False, "file")
        with getattr(self, failure)():
            _run(_payload("close", snapshot), now=OFF_AT)
        assert state.get("tracing_off_seen_ms") == str(OFF_AT)
        assert state.get("current_trace_id") is None

        _set_tracing(True, "file")
        _run(_payload("close", snapshot))
        _run(_payload("close", snapshot + C))
        assert "off-period-reply" not in _texts(spans)
        assert [s for s in _summary(spans) if s[0] == "Turn"] == [("Turn", "prompt-c", None)]
