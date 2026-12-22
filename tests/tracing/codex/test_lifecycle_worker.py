"""Deterministic scan-cycle, enqueue generation, and worker exit checks."""

from __future__ import annotations

from collections import Counter

import pytest

from tracing.codex.hooks import lifecycle


@pytest.fixture
def worker(tmp_path, monkeypatch):
    root = tmp_path / "state"
    lifecycle._prepare(root)
    for index in range(65):
        lifecycle._write(root / "sessions" / f"{index:03}.json", {"session_id": str(index)})
    clock = [0.0]
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(lifecycle.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    return root, clock


def test_full_cycle_of_65_settled_sessions_exits_without_deadline_scanning(worker, monkeypatch):
    root, clock = worker
    visited = []
    monkeypatch.setattr(
        lifecycle, "_reconcile_session", lambda root, entry, env, budget: visited.append(entry["session_id"]) or False
    )
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=1)
    assert Counter(visited) == Counter(str(index) for index in range(65))
    assert clock[0] < 1
    assert len(list((root / "sessions").glob("*.json"))) == 65


@pytest.mark.parametrize("pending_index", [0, 33, 64])
def test_unresolved_work_on_each_page_prevents_false_quiet_exit(worker, monkeypatch, pending_index):
    root, clock = worker
    visited = []

    def reconcile(root, entry, environment, budget):
        visited.append(int(entry["session_id"]))
        # Pending once, then settled on the second complete cycle.
        return int(entry["session_id"]) == pending_index and visited.count(pending_index) == 1

    monkeypatch.setattr(lifecycle, "_reconcile_session", reconcile)
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=2)
    assert Counter(visited) == Counter({index: 2 for index in range(65)})
    assert clock[0] < 2


def test_generation_change_invalidates_quiet_cycle_and_visits_new_session(worker, monkeypatch):
    root, clock = worker
    visited = []

    def reconcile(root, entry, environment, budget):
        visited.append(entry["session_id"])
        if len(visited) == 40:
            with lifecycle._coordinator(root):
                lifecycle._write(root / "sessions" / "new.json", {"session_id": "new"})
                lifecycle._write(root / "control.json", {"generation": 1})
        return False

    monkeypatch.setattr(lifecycle, "_reconcile_session", reconcile)
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=2)
    assert "new" in visited
    # A stable generation must cover every entry, including entries before the change.
    assert all(visited.count(str(index)) >= 2 for index in range(32))
    assert clock[0] < 2
    assert len(visited) <= 130


def test_budget_exhaustion_preserves_unvisited_session_fairness(worker, monkeypatch):
    root, clock = worker
    visited = []

    def reconcile(root, entry, environment, budget):
        visited.append(int(entry["session_id"]))
        if len(visited) <= 16:
            assert budget.claim_export()
            return True
        return False

    monkeypatch.setattr(lifecycle, "_reconcile_session", reconcile)
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=2)
    assert set(visited) == set(range(65))
    assert visited[:16] == list(range(16))
    assert clock[0] < 2


def test_deadline_hands_off_only_unvisited_concurrent_generation(worker, monkeypatch):
    root, clock = worker
    requested = []

    def reconcile(root, entry, environment, budget):
        # An enqueue races after the worker loaded this session's old state.
        with lifecycle._coordinator(root):
            control = lifecycle._read(root / "control.json")
            control["generation"] = control.get("generation", 0) + 1
            lifecycle._write(root / "control.json", control)
        clock[0] = 2
        return True

    def successor(root):
        # Lifetime is already released, coordinator is still held.
        with lifecycle._lifetime(root):
            requested.append(lifecycle._generation(root))
        with pytest.raises(TimeoutError):
            with lifecycle._coordinator(root):
                pass

    monkeypatch.setattr(lifecycle, "_reconcile_session", reconcile)
    monkeypatch.setattr(lifecycle, "_start_worker", successor)
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=1)
    assert requested == [1]


@pytest.mark.parametrize("disabled", [False, True])
def test_deadline_does_not_chain_preexisting_pending_or_disabled_work(worker, monkeypatch, disabled):
    root, clock = worker
    requested = []
    lifecycle._write(root / "control.json", {"generation": 1, "installation_enabled": not disabled})

    def reconcile(root, entry, environment, budget):
        clock[0] = 2
        return True

    monkeypatch.setattr(lifecycle, "_reconcile_session", reconcile)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: requested.append(True))
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=1)
    assert requested == []


@pytest.mark.parametrize("fully_visited", [False, True])
def test_deadline_handoff_tracks_new_generation_session_coverage(worker, monkeypatch, fully_visited):
    root, clock = worker
    requested = []
    sessions = {str(index) for index in range(65)}
    visited = {0: [], 1: []}

    def between_pages(seconds):
        # Enqueue after the old page, before the next generation's snapshot.
        with lifecycle._coordinator(root):
            lifecycle._write(root / "control.json", {**lifecycle._read(root / "control.json"), "generation": 1})
        clock[0] += 0.001  # Bound a broken worker without depending on its page size.

    def reconcile(root, entry, environment, budget):
        generation = lifecycle._generation(root)
        visited[generation].append(entry["session_id"])
        if generation == 1 and (not fully_visited or set(visited[1]) == sessions):
            clock[0] = 2
        return True  # Every visited session still needs a retry.

    monkeypatch.setattr(lifecycle.time, "sleep", between_pages)
    monkeypatch.setattr(lifecycle, "_reconcile_session", reconcile)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: requested.append(True))
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=1)
    assert visited[0]
    assert clock[0] == 2
    if fully_visited:
        assert Counter(visited[1]) == Counter(sessions)
        assert requested == []
    else:
        assert len(visited[1]) == 1
        assert set(visited[1]) < sessions
        assert requested == [True]


def test_disabled_concurrent_generation_has_no_successor(worker, monkeypatch):
    root, clock = worker
    requested = []

    def reconcile(root, entry, environment, budget):
        with lifecycle._coordinator(root):
            lifecycle._write(root / "control.json", {"generation": 1, "installation_enabled": False})
        clock[0] = 2
        return True

    monkeypatch.setattr(lifecycle, "_reconcile_session", reconcile)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: requested.append(True))
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=1)
    assert requested == []


def test_failed_existing_work_does_not_chain_workers(worker, monkeypatch):
    root, clock = worker
    requested = []

    def reconcile(root, entry, environment, budget):
        clock[0] = 2
        raise OSError("unavailable")

    monkeypatch.setattr(lifecycle, "_reconcile_session", reconcile)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: requested.append(True))
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=1)
    assert requested == []


@pytest.mark.parametrize("next_setting", [None, "false"])
def test_deadline_successor_does_not_inherit_removed_privacy_overrides(worker, monkeypatch, next_setting):
    root, clock = worker
    settings = {"ARIZE_LOG_PROMPTS": "true"}
    successor_values = []
    monkeypatch.setenv("ARIZE_LOG_PROMPTS", "false")
    monkeypatch.setattr(lifecycle, "harness_env", lambda harness: (dict(settings), None, None))
    monkeypatch.setattr(lifecycle, "apply_harness_env", lambda harness: lifecycle.os.environ.update(settings))

    def reconcile(root, entry, environment, budget):
        environment.refresh()
        assert lifecycle.os.environ["ARIZE_LOG_PROMPTS"] == "true"
        settings.clear()
        if next_setting is not None:
            settings["ARIZE_LOG_PROMPTS"] = next_setting
        with lifecycle._coordinator(root):
            lifecycle._write(root / "control.json", {"generation": 1})
        clock[0] = 2
        return True

    def successor(root):
        child_environment = lifecycle._Environment()
        child_environment.refresh()
        successor_values.append(lifecycle.os.environ["ARIZE_LOG_PROMPTS"])

    monkeypatch.setattr(lifecycle, "_reconcile_session", reconcile)
    monkeypatch.setattr(lifecycle, "_start_worker", successor)
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=1)
    assert successor_values == ["false"]
    assert lifecycle.os.environ["ARIZE_LOG_PROMPTS"] == "false"


def queue_intake(root, count):
    lifecycle._prepare(root)
    for index in range(count):
        lifecycle._write(
            root / "intake" / f"{index:04}.json",
            {
                "codex_home": str(root / "home"),
                "session_id": str(index),
                "turn_ids": ["t1"],
                "scan_session": False,
                "adoption": {"observed_at_ms": 0},
            },
        )


def test_hook_bounds_intake_merges_and_retains_remainder(tmp_path, monkeypatch):
    root = tmp_path / "state"
    queue_intake(root, 100)
    monkeypatch.setattr(lifecycle, "_state_root", lambda: root)
    requested = []
    merged = []
    original_write = lifecycle._write

    def observe(path, data):
        if path.parent == root / "sessions":
            merged.append(data["session_id"])
        original_write(path, data)

    monkeypatch.setattr(lifecycle, "_write", observe)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: requested.append(True))
    lifecycle.handle_lifecycle_event({"hook_event_name": "Stop", "session_id": "new", "turn_id": "t1"})
    assert 0 < len(merged) <= 32
    assert len(list((root / "intake").glob("*.json"))) == 101 - len(merged)
    assert requested == [True]


def test_worker_drain_obeys_deadline_and_hands_off_retained_intake(tmp_path, monkeypatch):
    from pathlib import Path

    root = tmp_path / "state"
    queue_intake(root, 100)
    clock = [0.0]
    removed = []
    successors = []
    original_unlink = Path.unlink
    visited = []

    def slow_removal(path, *args, **kwargs):
        original_unlink(path, *args, **kwargs)
        if path.parent == root / "intake" and path.suffix == ".json":
            removed.append(path.name)
            clock[0] += 0.25  # Time advances only after a committed hint leaves the spool.

    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(Path, "unlink", slow_removal)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: successors.append(True))
    monkeypatch.setattr(
        lifecycle, "_reconcile_session", lambda root, entry, *args: visited.append(entry["session_id"]) or False
    )
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=0.5)
    assert len(removed) == 2
    assert clock[0] == 0.5
    assert len(list((root / "intake").glob("*.json"))) == 98
    assert successors == [True]
    monkeypatch.setattr(Path, "unlink", original_unlink)
    monkeypatch.setattr(lifecycle.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=5)
    assert set(visited) == {str(index) for index in range(100)}
    assert not list((root / "intake").glob("*.json"))
    assert successors == [True]


def test_worker_intake_is_bounded_per_pass_then_settles_without_a_successor(tmp_path, monkeypatch):
    root = tmp_path / "state"
    queue_intake(root, 100)
    clock = [0.0]
    merged = []
    passes = []
    visited = []
    successors = []
    original_write = lifecycle._write

    def observe(path, data):
        if path.parent == root / "sessions":
            merged.append(data["session_id"])
        original_write(path, data)

    def next_pass(seconds):
        passes.append(len(merged))
        clock[0] += seconds

    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(lifecycle.time, "sleep", next_pass)
    monkeypatch.setattr(lifecycle, "_write", observe)
    monkeypatch.setattr(
        lifecycle, "_reconcile_session", lambda root, entry, *args: visited.append(entry["session_id"]) or False
    )
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: successors.append(True))
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=5)
    assert passes
    assert all(after - before <= 32 for before, after in zip([0, *passes], passes))
    assert len(merged) == 100
    assert set(visited) == {str(index) for index in range(100)}
    assert not list((root / "intake").glob("*.json"))
    assert successors == []


def test_expired_drain_does_not_merge_any_retained_hint(tmp_path, monkeypatch):
    root = tmp_path / "state"
    queue_intake(root, 3)
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: 1.0)
    with lifecycle._coordinator(root):
        lifecycle._drain_intake(root, deadline=1.0)
    assert len(list((root / "intake").glob("*.json"))) == 3
    assert not list((root / "sessions").glob("*.json"))


def test_residual_intake_without_generation_change_requests_deadline_successor(worker, monkeypatch):
    root, clock = worker
    successors = []
    visited = []

    def enqueue_between_drain_and_exit(root, entry, environment, budget):
        visited.append(entry["session_id"])
        if len(visited) == 1:
            queue_intake(root, 1)
            clock[0] = 2
        return False

    monkeypatch.setattr(lifecycle, "_reconcile_session", enqueue_between_drain_and_exit)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root: successors.append(True))
    lifecycle.reconcile_pending(state_root=root, timeout_seconds=1)
    assert lifecycle._generation(root) == 0
    assert len(list((root / "intake").glob("*.json"))) == 1
    assert successors == [True]
