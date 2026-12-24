"""Focused tests for the OpenCode V2 harness target."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from core import hook_table, install_table
from core.setup.assets import plugin_ts
from tracing.opencode2 import constants as const


def test_opencode2_is_a_separate_install_and_hook_target():
    assert install_table.resolve("opencode2") == "opencode2"
    assert hook_table.SINGLE_HOOKS["opencode2"] == "tracing.opencode2.hooks.handlers:main"
    assert const.HARNESS_NAME == "opencode2"
    assert const.PLUGIN_DIR.name == "plugins"
    assert const.PLUGIN_SOURCE.is_file()


def test_opencode2_plugin_is_v2_and_rewrites_hook_command():
    source = const.PLUGIN_SOURCE.read_text(encoding="utf-8")
    generated = plugin_ts("opencode2", source)
    assert generated.startswith("// Arize opencode tracing plugin (shim).")
    assert "export default {" in generated
    assert 'spawn(binaryPath(), ["hook", "opencode2"],' in generated
    assert '"hook", "opencode2"' in generated
    assert "ctx.event.subscribe" in generated
    assert "ctx.session.context" in generated
    assert "export const ArizeTracing" not in generated


def test_opencode2_wrapper_selects_separate_state_and_config():
    root = Path(__file__).resolve().parents[3]
    # Conflicting inherited env must be ignored: harness selection is explicit.
    env = {**os.environ, "PYTHONPATH": str(root), "ARIZE_OPENCODE_HARNESS": "bogus"}
    code = (
        "import io, sys; import tracing.opencode.hooks.handlers; "
        "import tracing.opencode.hooks.adapter as a; "
        "print(a.SERVICE_NAME); "
        "from tracing.opencode2.hooks import handlers as v2; "
        "sys.stdin = io.StringIO(''); v2.main(); "
        "print(a.SERVICE_NAME, a.STATE_DIR.name); "
        "import tracing.opencode.hooks.handlers as v1; v1.run_harness('opencode'); "
        "print(a.SERVICE_NAME)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == ["opencode", "opencode2 opencode2", "opencode"]


def test_opencode2_adapter_configures_separate_namespace():
    root = Path(__file__).resolve().parents[3]
    env = {**os.environ, "PYTHONPATH": str(root)}
    code = (
        "from tracing.opencode2.hooks import adapter; "
        "from tracing.opencode.hooks import adapter as shared; "
        "adapter.configure_harness(); "
        "print(shared.SERVICE_NAME, shared.STATE_DIR.name)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "opencode2 opencode2"


def test_configure_harness_rejects_unknown_name():
    import pytest

    from tracing.opencode.hooks import adapter

    with pytest.raises(ValueError, match="unknown OpenCode harness"):
        adapter.configure_harness("bogus")
