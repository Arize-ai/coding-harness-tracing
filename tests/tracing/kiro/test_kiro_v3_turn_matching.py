"""Kiro CLI 3.x turn matching regardless of outbox worker timing."""

from __future__ import annotations

import json
import sys
from io import StringIO
from pathlib import Path
from unittest import mock

import pytest

from tracing.kiro.hooks import adapter, handlers

SESSION = "00000000-0000-0000-0000-0000000000v3"


@pytest.fixture(autouse=True)
def _kiro_env(tmp_path, monkeypatch):
    state_dir = tmp_path / "state" / "kiro"
    state_dir.mkdir(parents=True)
    monkeypatch.setattr(adapter, "STATE_DIR", state_dir)
    monkeypatch.setattr(adapter, "KIRO_SESSIONS_DIR", tmp_path / "sessions" / "cli")
    monkeypatch.setattr(adapter, "KIRO_V3_SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(adapter, "_SIDECAR_RETRY_SECS", 0.0)
    monkeypatch.setattr(handlers, "_V3_FLUSH_GRACE_SECS", 0.0)
    monkeypatch.setattr(handlers, "_schedule_outbox_worker", lambda: False)
    for var in ("KIRO_SESSION_ID", "ARIZE_PROJECT_NAME", "ARIZE_USER_ID", "ARIZE_DISABLE_FORK"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ARIZE_TRACE_ENABLED", "true")
    monkeypatch.setenv("ARIZE_LOG_PROMPTS", "true")


@pytest.fixture
def v3_session(tmp_path) -> Path:
    session_dir = tmp_path / "sessions" / "workspacehash" / SESSION
    session_dir.mkdir(parents=True)
    (session_dir / "session.json").write_text(json.dumps({"id": SESSION, "modelId": "auto"}))
    (session_dir / "messages.jsonl").write_text("")
    return session_dir


@pytest.fixture
def sent():
    outputs: list[str] = []

    def _send(span):
        attrs = span["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
        values = {a["key"]: next(iter(a["value"].values())) for a in attrs}
        outputs.append(values.get("output.value", ""))
        return True

    with mock.patch.object(handlers, "send_span", side_effect=_send):
        yield outputs


def _write_turn(session_dir: Path, turn_id: str, answer: str) -> None:
    rows = [
        {"type": "assistant", "operationType": "Say", "turnId": turn_id, "content": answer},
        {
            "type": "usage_summary",
            "turnId": turn_id,
            "elapsedTime": 1200,
            "promptTurnSummaries": [{"usage": 1.0, "unit": "credit", "unitPlural": "credits"}],
        },
        {"type": "turn_end", "turnId": turn_id},
    ]
    with (session_dir / "messages.jsonl").open("a") as f:
        for row in rows:
            f.write(json.dumps({"payload": row}) + "\n")


def _hook(event: str, **fields) -> None:
    payload = {"hook_event_name": event, "session_id": SESSION, "cwd": "/tmp/p", **fields}
    with mock.patch.object(sys, "stdin", StringIO(json.dumps(payload))):
        handlers.main()


def test_resumed_session_does_not_reuse_old_turn(v3_session, sent):
    _write_turn(v3_session, "T0", "answer from before resume")

    _hook("SessionStart")
    _hook("UserPromptSubmit", prompt="one")
    _hook("Stop")
    _write_turn(v3_session, "T1", "answer one")
    handlers._drain_outbox()

    assert sent == ["answer one"]


def test_refreshes_stale_start_baseline_before_next_prompt(v3_session, sent):
    _hook("UserPromptSubmit", prompt="one")
    _hook("Stop")

    # SessionStart may run before Kiro has flushed the prior turn to disk.
    _hook("SessionStart")
    _write_turn(v3_session, "T1", "answer one")
    handlers._drain_outbox()

    _hook("UserPromptSubmit", prompt="two")
    _hook("Stop")
    _write_turn(v3_session, "T2", "answer two")
    handlers._drain_outbox()

    assert sent == ["answer one", "answer two"]


def test_second_stop_before_first_worker_runs(v3_session, sent):
    for prompt in ("one", "two"):
        _hook("UserPromptSubmit", prompt=prompt)
        _hook("Stop")
    _write_turn(v3_session, "T1", "answer one")
    _write_turn(v3_session, "T2", "answer two")
    handlers._drain_outbox()

    assert sorted(sent) == ["answer one", "answer two"]


def test_second_stop_before_first_worker_runs_mid_session(v3_session, sent):
    _hook("UserPromptSubmit", prompt="zero")
    _hook("Stop")
    _write_turn(v3_session, "T0", "answer zero")
    handlers._drain_outbox()

    for prompt in ("one", "two"):
        _hook("UserPromptSubmit", prompt=prompt)
        _hook("Stop")
    _write_turn(v3_session, "T1", "answer one")
    _write_turn(v3_session, "T2", "answer two")
    handlers._drain_outbox()

    assert sorted(sent) == ["answer one", "answer two", "answer zero"]


def test_sequential_turns_with_late_writes(v3_session, sent):
    for n, prompt in ((1, "one"), (2, "two")):
        _hook("UserPromptSubmit", prompt=prompt)
        _hook("Stop")
        _write_turn(v3_session, f"T{n}", f"answer {prompt}")
        handlers._drain_outbox()

    assert sent == ["answer one", "answer two"]


def test_failed_send_retry_keeps_original_turn(v3_session, monkeypatch):
    outputs: list[str] = []
    results = iter([False, True])

    def _send(span):
        ok = next(results)
        if ok:
            attrs = span["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
            outputs.append({a["key"]: next(iter(a["value"].values())) for a in attrs}.get("output.value", ""))
        return ok

    monkeypatch.setattr(handlers, "send_span", _send)
    _hook("UserPromptSubmit", prompt="one")
    _hook("Stop")
    _write_turn(v3_session, "T1", "answer one")
    handlers._drain_outbox()

    _write_turn(v3_session, "T2", "answer two")
    for path in handlers.outbox.pending_paths():
        job = json.loads(path.read_text())
        job["next_attempt_at"] = 0
        path.write_text(json.dumps(job))
    handlers._drain_outbox()

    assert outputs == ["answer one"]
