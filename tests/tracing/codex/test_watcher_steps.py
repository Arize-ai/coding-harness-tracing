"""Record framing, terminal eligibility, state commits and quiet-session decisions."""

import io

import pytest

from tracing.codex.hooks import lifecycle


@pytest.mark.parametrize(
    "data,initial,records,final",
    [
        (b"one\ntwo\n", {}, [(0, b"one\n"), (4, b"two\n")], {"offset": 8}),
        (b"one\npartial", {}, [(0, b"one\n")], {"offset": 4}),
        (b"abcdefgh\n", {}, [(8, b"abcdefgh\n")], {"offset": 9, "skipping": False}),
        (b"abcdefgh", {}, [], {"offset": 8, "skipping": True, "record_start": 0}),
        (
            b"abcdefgh\nok\n",
            {"offset": 8, "skipping": True},
            [(9, b"ok\n")],
            {"offset": 12, "skipping": False},
        ),
        (
            b"abcdefgh\nok\n",
            {"offset": 8, "skipping": True, "record_start": 0},
            [(8, b"abcdefgh\n"), (9, b"ok\n")],
            {"offset": 12, "skipping": False},
        ),
    ],
)
def test_read_records_retains_partial_bytes_and_reassembles_only_known_records(
    monkeypatch, data, initial, records, final
):
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 8)
    monkeypatch.setattr(lifecycle, "_SCAN_BYTES", 32)
    cursor = dict(initial)
    assert list(lifecycle._read_records(io.BytesIO(data), cursor)) == records
    assert cursor == final


def test_read_records_stops_at_scan_budget_without_consuming_partial_record(monkeypatch):
    monkeypatch.setattr(lifecycle, "_SCAN_LINE_BYTES", 8)
    monkeypatch.setattr(lifecycle, "_SCAN_BYTES", 6)
    stream = io.BytesIO(b"one\ntwo\n")
    cursor = {}
    assert list(lifecycle._read_records(stream, cursor)) == [(0, b"one\n")]
    assert cursor == {"offset": 4}
    assert list(lifecycle._read_records(stream, cursor)) == [(4, b"two\n")]
    assert cursor == {"offset": 8}


@pytest.mark.parametrize(
    "turn_id,offset,same_history,timestamp,expected",
    [
        ("requested", 1, True, None, "requested"),
        ("next", 100, True, None, ""),
        ("next", 101, True, None, "next"),
        ("next", 101, False, "2025-12-31T23:59:59Z", ""),
        ("next", 101, False, "2026-01-01T00:00:00Z", "next"),
        ("next", 101, False, None, ""),
        ("next", 101, False, 1767225600000, ""),
        ("sent", 101, True, None, ""),
    ],
)
def test_candidate_turn_applies_attempt_and_adoption_gates(turn_id, offset, same_history, timestamp, expected):
    entry = {
        "turn_id": "requested",
        "last_attempt": "sent",
        "adoption": {"offset": 100, "observed_at_ms": 1767225600000},
    }
    row = {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn_id}, "timestamp": timestamp}
    assert lifecycle._candidate_turn(row, {"offset": offset}, entry, same_history) == expected


def test_candidate_turn_tracks_start_without_selecting_it():
    cursor = {}
    row = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "active"}}
    assert lifecycle._candidate_turn(row, cursor, {}, True) == ""
    assert cursor == {"current_turn": "active"}


@pytest.mark.parametrize(
    "changes,quiet",
    [
        ({}, True),
        ({"turn_id": ""}, True),
        ({"turn_id": "next"}, False),
        ({"last_attempt": ""}, False),
        ({"cursor": {"offset": 8, "current_turn": "active"}}, False),
        ({"cursor": {"offset": 7}}, False),
        ({"rollout_path": ""}, False),
    ],
)
def test_session_quiet_requires_attempted_turn_and_rollout_eof(tmp_path, changes, quiet):
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(b"one\ntwo\n")
    entry = {"turn_id": "done", "last_attempt": "done", "cursor": {"offset": 8}, "rollout_path": str(path)}
    entry.update(changes)
    assert lifecycle._session_quiet(entry) is quiet


@pytest.mark.parametrize("changed_path", [False, True])
def test_commit_scan_preserves_newer_hint_and_rejects_changed_rollout(tmp_path, changed_path):
    namespace = "a" * 64
    lifecycle._prepare(tmp_path)
    state_path = tmp_path / "sessions" / f"{namespace}.watcher.json"
    path = tmp_path / "rollout.jsonl"
    entry = {"rollout_path": str(path), "turn_id": "first", "cursor": {"offset": 0}}
    current = dict(entry, turn_id="second")
    if changed_path:
        current["rollout_path"] = str(tmp_path / "replacement.jsonl")
    lifecycle._write(state_path, current)
    cursor = {"offset": 42}
    assert lifecycle._commit_scan(tmp_path, namespace, path, entry, cursor, "first") is not changed_path
    expected = current if changed_path else dict(current, cursor=cursor, last_attempt="first")
    assert lifecycle._read(state_path) == expected
