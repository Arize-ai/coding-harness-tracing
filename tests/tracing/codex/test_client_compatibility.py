"""Refuse lifecycle migration before touching an unsupported client's files."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.setup import NotRegistered
from tracing.codex import install


@pytest.fixture
def client_on_path(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "codex")


@pytest.mark.parametrize(
    "result",
    [
        subprocess.CompletedProcess([], 0, "codex-cli 0.167.0\n"),
        subprocess.CompletedProcess([], 0, "codex-cli 0.179.0-alpha.1\n"),
        subprocess.CompletedProcess([], 0, "unknown secret-probe-value\n"),
        subprocess.CompletedProcess([], 0, ""),
        subprocess.CompletedProcess([], 1, "codex-cli 0.179.0\n"),
        FileNotFoundError("secret-probe-value"),
        subprocess.TimeoutExpired("secret-probe-value", 5),
        subprocess.CompletedProcess([], 0, "codex-cli " + "9" * 5000 + ".0.0\n"),
        UnicodeError("secret-probe-value"),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_unsupported_client_preserves_every_file(tmp_path, monkeypatch, capsys, result, dry_run, client_on_path):
    home = tmp_path / "codex"
    home.mkdir()
    config = home / "config.toml"
    config.write_text('notify = ["arize-harness", "hook", "codex", "notify"]\nmodel = "keep"\n')
    hooks = home / "hooks.json"
    hooks.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "foreign-hook"}]}]}}))
    shared = tmp_path / "shared" / "config.json"
    shared.parent.mkdir()
    shared.write_text('{"unrelated": "keep"}')
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(install, "CONFIG_FILE", shared)
    monkeypatch.setattr(install, "dry_run", lambda: dry_run)
    monkeypatch.setattr(install, "preflight_backend_replacement", lambda *_: None)
    probe = Mock(side_effect=result) if isinstance(result, BaseException) else Mock(return_value=result)
    monkeypatch.setattr(subprocess, "run", probe)
    with pytest.raises(NotRegistered, match="Upgrade Codex") as caught:
        install.install()
    assert "secret-probe-value" not in str(caught.value)
    assert "secret-probe-value" not in "".join(capsys.readouterr())
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    probe.assert_called_once_with(["codex", "--version"], capture_output=True, text=True, timeout=5, check=False)


@pytest.mark.parametrize("version", ["0.179.0", "0.180.0", "1.0.0"])
def test_supported_client_passes_preflight(monkeypatch, version, client_on_path):
    monkeypatch.setattr(
        subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, f"codex-cli {version}\n"))
    )
    install.preflight_client_compatibility()


@pytest.mark.parametrize("client", [None, r"C:\Program Files\nodejs\codex.cmd"])
def test_preflight_uses_resolved_client_path(monkeypatch, client):
    monkeypatch.setattr(shutil, "which", lambda name: client)
    probe = Mock(return_value=subprocess.CompletedProcess([], 0, "codex-cli 0.179.0\n"))
    monkeypatch.setattr(subprocess, "run", probe)
    if client is None:
        with pytest.raises(NotRegistered, match="Upgrade Codex"):
            install.preflight_client_compatibility()
        probe.assert_not_called()
    else:
        install.preflight_client_compatibility()
        probe.assert_called_once_with([client, "--version"], capture_output=True, text=True, timeout=5, check=False)


@pytest.mark.parametrize("sync", [False, True])
def test_managed_client_preflight_precedes_personal_migration(monkeypatch, sync):
    from core.setup import commands, managed

    monkeypatch.setattr(commands, "require_setup_writes", lambda: None)
    monkeypatch.setattr(commands.system_config, "is_root", lambda: False)
    monkeypatch.setattr(commands.system_config, "system_scope_supported", lambda: True)
    monkeypatch.setattr(commands, "uses_system_config", lambda: True)
    monkeypatch.setattr(commands, "set_config_scope", lambda *_: None)
    monkeypatch.setattr(commands, "_system_harnesses", lambda: ["codex"])
    migration = Mock(side_effect=AssertionError("must not migrate unsupported client"))
    monkeypatch.setattr(commands, "migrate_personal_config", migration)
    monkeypatch.setattr(managed, "synchronize", Mock(side_effect=AssertionError("must preflight before sync")))
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, "codex-cli 0.167.0\n")))
    args = SimpleNamespace(
        non_interactive=True,
        backend=None,
        sync=sync,
        scope="system",
        harness=None if sync else "codex",
        harnesses=None,
        with_skills=False,
    )
    assert commands.cmd_setup(args, Mock()) == 1
    migration.assert_not_called()


def test_root_policy_only_setup_does_not_require_local_client(monkeypatch):
    from core.setup import commands

    monkeypatch.setattr(commands, "require_setup_writes", lambda: None)
    monkeypatch.setattr(commands.system_config, "is_root", lambda: True)
    monkeypatch.setattr(commands.system_config, "system_scope_supported", lambda: True)
    provision = Mock(return_value=0)
    monkeypatch.setattr(commands, "_setup_system_config", provision)
    probe = Mock(side_effect=AssertionError("policy does not install local hooks"))
    monkeypatch.setattr(install, "preflight_client_compatibility", probe)
    args = SimpleNamespace(
        non_interactive=True, backend=None, sync=False, scope="system", harness=None, harnesses="codex"
    )
    assert commands.cmd_setup(args, Mock()) == 0
    provision.assert_called_once()
    probe.assert_not_called()


@pytest.mark.parametrize("version", ["0.167.0", "unknown-secret-probe-value"])
@pytest.mark.parametrize("entrypoint", ["module", "cli"])
def test_real_setup_entrypoint_rejects_unsupported_client_without_mutation(tmp_path, version, entrypoint):
    from tests._codex_client import fake_codex_client
    from tests.core.test_cli_commands import _env, _home

    home = _home(tmp_path)
    client_bin = fake_codex_client(tmp_path / "old-client", version)
    config = home / ".codex" / "config.toml"
    config.write_text('notify = ["arize-harness", "hook", "codex", "notify"]\nmodel = "keep"\n')
    hooks = home / ".codex" / "hooks.json"
    hooks.write_text('{"hooks":{"Stop":[{"hooks":[{"command":"foreign-hook"}]}]}}')
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    env = _env(home, PATH=f"{client_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    args = (
        ["tracing.codex.install", "install"]
        if entrypoint == "module"
        else ["core.cli", "setup", "codex", "--non-interactive"]
    )
    result = subprocess.run(
        [sys.executable, "-m", *args], env=env, cwd=home, capture_output=True, text=True, timeout=20, check=False
    )
    assert result.returncode != 0
    assert "Upgrade Codex" in result.stderr
    assert "secret-probe-value" not in result.stdout + result.stderr
    assert before == {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
