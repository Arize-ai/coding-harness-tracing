"""History containment and process-restart limits of best-effort watchers."""

import json

import pytest

from tests.tracing.codex.test_notify_free_parity import processes  # noqa: F401
from tests.tracing.codex.test_notify_free_parity import enqueue_process, hint, turn_records, write_rollout
from tests.tracing.codex.test_session_watcher import session, watch
from tracing.codex.hooks import handlers, lifecycle


def test_old_scheduler_metadata_is_preserved_but_not_adopted(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records("old"))
    lifecycle._prepare(watcher)
    namespace = lifecycle._key(str(lifecycle.get_codex_home().resolve()) + "\0s1")
    old = watcher / "sessions" / f"{namespace}.json"
    old.write_text(json.dumps({"session_id": "s1", "adoption": {"offset": 0}, "turn_ids": ["old"]}))
    before = old.read_bytes()
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: pytest.fail("historical send"))
    watch(watcher, namespace)
    assert old.read_bytes() == before
    assert (watcher / "sessions" / f"{namespace}.watcher.json").is_file()


def test_resumed_history_is_skipped_without_full_turn_extraction(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", [row for n in range(100) for row in turn_records(f"old-{n}")])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    monkeypatch.setattr(handlers, "_extract_turn_from_rollout", lambda *args, **kwargs: pytest.fail("historical parse"))
    watch(watcher, session(watcher))


@pytest.mark.parametrize("replace_path", [False, True])
def test_replaced_file_does_not_resend_earlier_attempts(watcher, tmp_path, monkeypatch, replace_path):
    rows = [*turn_records("t1"), *turn_records("t2")]
    path = write_rollout(tmp_path / "rollout.jsonl", [])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    with path.open("a") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")
    sent = []
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    namespace = session(watcher)
    watch(watcher, namespace)
    assert len(sent) == 2
    if replace_path:
        alternate = write_rollout(path.with_suffix(".replacement"), rows)
        alternate.replace(path)
    else:
        write_rollout(path, [*rows, *turn_records("uncertain")])
        # Change the observed prefix, not only its unscanned suffix.
        path.write_text(path.read_text().replace("distinctive-private-prompt", "rewritten-prompt"))
    watch(watcher, namespace)
    assert len(sent) == 2
    with path.open("a") as stream:
        for row in turn_records("fresh"):
            stream.write(json.dumps(row) + "\n")
    watch(watcher, namespace)
    assert len(sent) == 3


def test_failed_attempt_is_not_replayed_after_process_restart(processes):  # noqa: F811
    state, path, received, _, start = processes
    write_rollout(path, turn_records())
    enqueue_process(start, path)
    namespace = next((state / "sessions").glob("*.watcher.json")).name.removesuffix(".watcher.json")
    attempts = state / "attempts.txt"
    code = (
        "from pathlib import Path; from tracing.codex.hooks import lifecycle as l; "
        f"p=Path({str(attempts)!r}); "
        "l.send_span_to_backend=lambda payload: p.open('a').write('attempt\\n') and False; "
        f"l.watch_session({namespace!r}, timeout_seconds=0.2)"
    )
    for _ in range(2):
        child = start("-c", code)
        _, stderr = child.communicate(timeout=5)
        assert child.returncode == 0, stderr.decode()
        enqueue_process(start, path)
    assert attempts.read_text().splitlines() == ["attempt"]
    assert received.empty()


@pytest.mark.parametrize(
    "arguments,exit_status", [(["worker"], 2), (["worker", "PRIVATE_BAD_KEY"], 1), (["reconcile"], 0)]
)
def test_real_worker_cli_rejects_invalid_arguments_privately(processes, arguments, exit_status):  # noqa: F811
    state, _, received, _, start = processes
    child = start("-m", "core.cli", "hook", "codex", *arguments)
    stdout, stderr = child.communicate(timeout=5)
    assert child.returncode == exit_status
    assert stdout == b""
    assert b"PRIVATE_BAD_KEY" not in stderr
    if arguments == ["reconcile"]:
        assert b"unknown event '<9-character argument>' for harness 'codex'" in stderr
    assert not list(state.rglob("*.watcher.json"))
    assert received.empty()


def test_duplicate_terminal_after_a_later_turn_does_not_rewind_cursor(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", [])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    with path.open("a") as stream:
        for name in ("t1", "t2"):
            for row in turn_records(name):
                stream.write(json.dumps(row) + "\n")
    sent = []
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    namespace = session(watcher)
    watch(watcher, namespace)
    with path.open("a") as stream:
        stream.write(json.dumps(turn_records("t1")[-1]) + "\n")
    lifecycle.handle_lifecycle_event(hint(path, turn_id="t1"))
    watch(watcher, namespace)
    assert len(sent) == 2


def test_first_session_end_does_not_import_pre_adoption_history(watcher, tmp_path, monkeypatch):
    path = write_rollout(tmp_path / "rollout.jsonl", [*turn_records("old1"), *turn_records("old2")])
    lifecycle.handle_lifecycle_event(hint(path, "SessionEnd", turn_id=None))
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: pytest.fail("historical send"))
    watch(watcher, session(watcher))
