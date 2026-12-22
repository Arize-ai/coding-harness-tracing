"""Codex lifecycle CLI dispatch without loading setup dependencies."""

from __future__ import annotations

import io
import sys
import types

import pytest

from core import cli
from core.setup.runner import hook_argv
from tests.core.test_cli import _modules_loaded_by, _other_harness_modules


@pytest.mark.parametrize(
    ("event", "function"),
    [
        ("session-start", "main"),
        ("user-prompt-submit", "main"),
        ("stop", "main"),
        ("interrupt", "main"),
        ("session-end", "main"),
        ("reconcile", "reconcile_main"),
        ("worker", "worker_main"),
    ],
)
def test_codex_lifecycle_dispatch_preserves_stdin_and_arguments(monkeypatch, event, function):
    calls = []
    module = types.ModuleType("tracing.codex.hooks.lifecycle")

    def handler():
        calls.append((sys.argv[:], sys.stdin.read()))
        return 0

    setattr(module, function, handler)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    payload = '{"hook_event_name":"Stop","session_id":"synthetic","turn_id":"t1"}'
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    monkeypatch.setattr(sys, "argv", ["arize-harness"])
    assert cli.main(["hook", "codex", event]) == 0
    assert calls == [([f"arize-hook-codex-{event}"], payload)]
    assert hook_argv("codex", event)[1:] == ["hook", "codex", event]


@pytest.mark.parametrize("payload", ["{}", '{"prompt":"PRIVATE_PROMPT_SENTINEL",BROKEN'])
def test_real_lifecycle_entry_point_is_stdlib_only_and_keeps_diagnostics_private(tmp_path, payload):
    modules = _modules_loaded_by(["hook", "codex", "stop", "PRIVATE_UNKNOWN_ARG_SENTINEL"], payload, tmp_path)
    assert "tracing.codex.hooks.lifecycle" in modules
    assert "core.setup" not in modules
    assert "json5" not in modules
    assert _other_harness_modules(modules, "codex") == set()
    for path in tmp_path.rglob("*.log"):
        content = path.read_text()
        assert "PRIVATE_PROMPT_SENTINEL" not in content
        assert "PRIVATE_UNKNOWN_ARG_SENTINEL" not in content
