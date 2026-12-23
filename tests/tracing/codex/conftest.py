"""Isolated Codex watcher runtime and observable fake clock."""

import pytest

from tracing.codex.hooks import lifecycle


@pytest.fixture
def watcher(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setattr(lifecycle, "_state_root", lambda: root)
    monkeypatch.setattr(lifecycle, "_start_worker", lambda root, namespace: None)
    monkeypatch.setattr(lifecycle, "_tracing_enabled", lambda: True)
    monkeypatch.setenv("ARIZE_TRACE_ENABLED", "true")
    clock = [0.0]
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(lifecycle.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    return root
