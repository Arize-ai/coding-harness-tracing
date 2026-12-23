"""Best-effort per-session delivery, without persisted payloads or retry queues."""

import json
from pathlib import Path

import pytest

from tests.tracing.codex.test_notify_free_parity import hint, turn_records, write_rollout
from tracing.codex.hooks import lifecycle


def session(root, session_id="s1"):
    return next(
        path.name.removesuffix(".watcher.json")
        for path in (root / "sessions").glob("*.json")
        if lifecycle._read(path)["session_id"] == session_id
    )


def watch(root, namespace):
    lifecycle.watch_session(namespace, state_root=root, timeout_seconds=0.3)


@pytest.mark.parametrize("failure", [False, True, "raise"])
def test_attempt_is_not_retried_after_repeated_hook_or_new_worker(watcher, tmp_path, monkeypatch, failure):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records())
    attempts = []

    def send(payload):
        attempts.append(payload)
        if failure == "raise":
            raise OSError("transport failed")
        return not failure

    monkeypatch.setattr(lifecycle, "send_span_to_backend", send)
    lifecycle.handle_lifecycle_event(hint(path))
    namespace = session(watcher)
    watch(watcher, namespace)
    lifecycle.handle_lifecycle_event(hint(path))
    watch(watcher, namespace)
    watch(watcher, namespace)
    assert len(attempts) == 1
    assert {p.name for p in watcher.iterdir()} <= {
        "sessions",
        "locks",
        "control.json",
        "transport.lock",
        "control.lock",
    }
    metadata = "".join(p.read_text() for p in (watcher / "sessions").glob("*.json"))
    assert "resourceSpans" not in metadata
    assert "distinctive-private" not in metadata


def test_watcher_reads_only_requested_session_and_does_not_walk_state(watcher, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    for name in ("s1", "s2"):
        path = write_rollout(tmp_path / f"{name}.jsonl", turn_records(), session_id=name)
        lifecycle.handle_lifecycle_event(hint(path, session_id=name))
    first, second = session(watcher, "s1"), session(watcher, "s2")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "glob", lambda *args, **kwargs: pytest.fail("global directory walk"))
        patch.setattr(lifecycle.os, "scandir", lambda *args, **kwargs: pytest.fail("global directory walk"))
        watch(watcher, first)
        assert len(sent) == 1
        watch(watcher, second)
    assert len(sent) == 2


@pytest.mark.parametrize("event_name,turn_id", [("Stop", "third"), ("SessionEnd", None)])
def test_newer_hint_does_not_filter_intervening_owned_turns(watcher, tmp_path, monkeypatch, event_name, turn_id):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records("old"))
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    with path.open("a") as stream:
        for turn in ("first", "second", "third"):
            for row in turn_records(turn):
                stream.write(json.dumps(row) + "\n")
    lifecycle.handle_lifecycle_event(hint(path, event_name, turn_id=turn_id))
    sent = []
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    watch(watcher, session(watcher))
    assert len(sent) == 3


def test_timeout_does_not_start_successor(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records(terminal=False))
    lifecycle.handle_lifecycle_event(hint(path))
    monkeypatch.setattr(lifecycle, "_start_worker", lambda *args: pytest.fail("successor worker"))
    watch(watcher, session(watcher))
