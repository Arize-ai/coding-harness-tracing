"""Rejected complete terminals must not block later owned turns."""

import json

import pytest

from tests.tracing.codex.test_notify_free_parity import event, hint, spans, turn_records, write_rollout
from tests.tracing.codex.test_session_watcher import session
from tracing.codex.hooks import lifecycle


@pytest.mark.parametrize("orphan_started", [False, True])
def test_rejected_complete_terminal_advances_before_later_owned_turns(watcher, tmp_path, monkeypatch, orphan_started):
    path = write_rollout(tmp_path / "rollout.jsonl", [])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    first = turn_records("first")
    second = turn_records("second")
    if orphan_started:
        rows = [event("task_started", turn_id="orphan"), first[0], event("task_complete", turn_id="orphan"), *first[1:]]
    else:
        rows = [event("task_complete", turn_id="orphan"), *first]
    rows.extend(second)
    rejected_end = path.stat().st_size + sum(
        len((json.dumps(row) + "\n").encode()) for row in rows[: 3 if orphan_started else 1]
    )
    with path.open("a") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")
    lifecycle.handle_lifecycle_event(hint(path, "SessionEnd", turn_id=None))
    namespace = session(watcher)
    sent = []
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    rejected = lifecycle._read(watcher / "sessions" / f"{namespace}.watcher.json")
    assert rejected["cursor"]["offset"] == rejected_end
    assert sent == []
    for _ in range(2):
        lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    assert len(sent) == 2
    assert [
        next(
            attribute["value"]["stringValue"]
            for attribute in spans(payload)[0]["attributes"]
            if attribute["key"] == "codex.turn_id"
        )
        for payload in sent
    ] == ["first", "second"]
    for payload in sent:
        root, tool = spans(payload)
        assert tool["parentSpanId"] == root["spanId"]
        attributes = {attribute["key"]: attribute["value"] for attribute in root["attributes"]}
        assert attributes["input.value"] == {"stringValue": "distinctive-private-prompt"}
        assert attributes["output.value"] == {"stringValue": "distinctive-private-response"}
        assert attributes["llm.token_count.total"] == {"intValue": 13}
    state = lifecycle._read(watcher / "sessions" / f"{namespace}.watcher.json")
    assert state["cursor"]["offset"] == path.stat().st_size
    assert state["last_attempt"] == "second"
    lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    assert len(sent) == 2
