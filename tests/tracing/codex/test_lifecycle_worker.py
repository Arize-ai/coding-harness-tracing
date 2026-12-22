"""Per-session watcher coordination, privacy boundaries and cooperative deadlines."""

import json

from tests.tracing.codex.test_notify_free_parity import hint, turn_records, write_rollout
from tests.tracing.codex.test_session_watcher import session, watch
from tracing.codex.hooks import handlers, lifecycle


def test_completed_requested_turn_exits_without_idle_poll(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records())
    lifecycle.handle_lifecycle_event(hint(path))
    sent = []
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    monkeypatch.setattr(lifecycle.time, "sleep", lambda seconds: (_ for _ in ()).throw(AssertionError("idle poll")))
    watch(watcher, session(watcher))
    assert len(sent) == 1


def test_deadline_expires_after_actual_delivery_without_successor(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", [])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    with path.open("a") as stream:
        for name in ("t1", "t2"):
            for row in turn_records(name):
                stream.write(json.dumps(row) + "\n")
    clock = [0.0]
    sent = []
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])

    def send(payload):
        sent.append(payload)
        clock[0] += 10
        return True

    monkeypatch.setattr(lifecycle, "send_span_to_backend", send)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda *args: (_ for _ in ()).throw(AssertionError("successor")))
    watch(watcher, session(watcher))
    assert len(sent) == 1
    watch(watcher, session(watcher))
    assert len(sent) == 2


def test_newer_hint_during_send_is_observed_before_quiet_exit(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records())
    lifecycle.handle_lifecycle_event(hint(path))
    sent = []

    def send(payload):
        sent.append(payload)
        if len(sent) == 1:
            with path.open("a") as stream:
                for row in turn_records("t2"):
                    stream.write(json.dumps(row) + "\n")
            lifecycle.handle_lifecycle_event(hint(path, turn_id="t2"))
        return True

    monkeypatch.setattr(lifecycle, "send_span_to_backend", send)
    watch(watcher, session(watcher))
    assert len(sent) == 2
    assert "t1" in json.dumps(sent[0])
    assert "t2" in json.dumps(sent[1])


def test_parse_and_transport_do_not_hold_session_state_lock(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records())
    lifecycle.handle_lifecycle_event(hint(path))
    namespace = session(watcher)
    original = handlers._extract_turn_from_rollout
    checked = []

    def extract(*args, **kwargs):
        with lifecycle._coordinator(watcher, namespace):
            checked.append("parse")
        return original(*args, **kwargs)

    def send(payload):
        with lifecycle._coordinator(watcher, namespace):
            state = lifecycle._read(watcher / "sessions" / f"{namespace}.watcher.json")
            assert state["last_attempt"] == "t1"
            checked.append("send")
        return True

    monkeypatch.setattr(handlers, "_extract_turn_from_rollout", extract)
    monkeypatch.setattr(lifecycle, "send_span_to_backend", send)
    watch(watcher, namespace)
    assert checked == ["parse", "send"]


def test_active_same_session_watcher_excludes_another_worker(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records())
    lifecycle.handle_lifecycle_event(hint(path))
    namespace = session(watcher)
    sent = []
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    with lifecycle._lifetime(watcher, namespace):
        watch(watcher, namespace)
    assert sent == []
    watch(watcher, namespace)
    assert len(sent) == 1


def test_disabled_hook_does_not_spawn_or_write_session(watcher, tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "_tracing_enabled", lambda: False)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda *args: (_ for _ in ()).throw(AssertionError("spawn")))
    lifecycle.handle_lifecycle_event(hint(tmp_path / "absent.jsonl"))
    assert not watcher.exists()


def test_worker_stops_before_scan_when_tracing_becomes_disabled(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records(terminal=False))
    lifecycle.handle_lifecycle_event(hint(path))
    namespace = session(watcher)
    original = lifecycle._watch_pass
    observed = []

    def observe(*args):
        result = original(*args)
        observed.append(True)
        monkeypatch.setattr(lifecycle.env, "trace_enabled", lambda harness: False)
        return result

    monkeypatch.setattr(lifecycle, "_watch_pass", observe)
    watch(watcher, namespace)
    assert observed == [True]


def test_transport_guard_refreshes_trace_and_prompt_policy(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records())
    lifecycle.handle_lifecycle_event(hint(path))
    original = lifecycle._transport

    class DisableAtBoundary:
        def __enter__(self):
            self.lock = original(watcher)
            self.lock.__enter__()
            monkeypatch.setattr(lifecycle.env, "trace_enabled", lambda harness: False)

        def __exit__(self, *args):
            return self.lock.__exit__(*args)

    monkeypatch.setattr(lifecycle, "_transport", lambda root: DisableAtBoundary())
    monkeypatch.setattr(
        lifecycle, "send_span_to_backend", lambda payload: (_ for _ in ()).throw(AssertionError("disabled send"))
    )
    watch(watcher, session(watcher))
