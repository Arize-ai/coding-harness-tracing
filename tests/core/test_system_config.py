"""The macOS system config: hooks read one file, and ``--scope`` picks the file setup and uninstall act on."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from core.common import env, harness_settings, resolve_backend
from tests.core.test_cli_commands import POSIX_ONLY, _home, _run, creds_env

ARIZE = creds_env("ARIZE_BACKEND=arize\nARIZE_API_KEY=sys-key\nARIZE_SPACE_ID=sys-space\n")

# Runs the CLI with the system config at argv[1], as root (argv[2] == "root") or not, on a "Mac".
_CLI = """
import os, sys
from pathlib import Path
import core.config
core.config.SYSTEM_CONFIG_FILE = Path(sys.argv[1])
import core.setup.system_config as sc
sc.system_scope_supported = lambda: True
sc.is_root = lambda: sys.argv[2] == "root"
sc._set_reader = lambda path, reader: (Path(path).parent / "reader").write_text(reader)
os.chown = lambda *a: None
sc.pwd.getpwnam = lambda name: None
from core import cli
sys.exit(cli.main(sys.argv[3:]))
"""


def _cli(home: Path, system: Path, who: str, *args: str, stdin: str = "", **env_vars: str):
    return _run(home, [sys.executable, "-c", _CLI, str(system), who, *args], stdin, **env_vars)


def _span(service: str) -> dict:
    attr = {"key": "service.name", "value": {"stringValue": service}}
    return {"resourceSpans": [{"resource": {"attributes": [attr]}, "scopeSpans": []}]}


@pytest.fixture
def system(tmp_path) -> Path:
    return tmp_path / "Library" / "Application Support" / "Arize" / "harness" / "config.json"


def _write(path: Path, config: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config))


# ---------------------------------------------------------------------------
# Runtime: one file, top-level keys as harness defaults
# ---------------------------------------------------------------------------


class TestEffectiveConfig:
    @pytest.fixture(autouse=True)
    def _paths(self, tmp_path, monkeypatch):
        self.user = tmp_path / "user" / "config.json"
        self.system = tmp_path / "system" / "config.json"
        monkeypatch.setattr("core.config.CONFIG_FILE", self.user)
        monkeypatch.setattr("core.config.SYSTEM_CONFIG_FILE", self.system)
        env.invalidate_caches()
        yield
        env.invalidate_caches()

    def test_system_config_used_without_a_user_config(self):
        _write(self.system, {"target": "arize", "api_key": "k", "space_id": "s", "user_id": "sys@example.com"})
        backend = resolve_backend(_span("claude-code"))
        assert (backend["target"], backend["api_key"], backend["space_id"]) == ("arize", "k", "s")
        assert backend["endpoint"] == "otlp.arize.com:443"
        assert env.get_user_id("claude-code") == "sys@example.com"

    def test_user_config_hides_the_system_config_entirely(self):
        _write(self.system, {"target": "arize", "api_key": "k", "space_id": "s", "user_id": "sys@example.com"})
        _write(self.user, {"logging": {"prompts": False}})
        assert resolve_backend(_span("claude-code"))["target"] == "none"
        assert env.get_user_id("claude-code") == ""
        assert env.log_prompts is False

    def test_neither_file_is_empty(self):
        from core.config import load_effective_config

        assert load_effective_config() == {}

    def test_system_logging_block_applies(self):
        _write(self.system, {"logging": {"prompts": False, "tool_details": True, "tool_content": False}})
        assert (env.log_prompts, env.log_tool_details, env.log_tool_content) == (False, True, False)

    def test_env_still_beats_the_file(self, monkeypatch):
        _write(self.system, {"target": "arize", "api_key": "k", "space_id": "s"})
        monkeypatch.setenv("ARIZE_API_KEY", "env-key")
        assert resolve_backend(_span("codex"))["api_key"] == "env-key"

    def test_harness_entry_overrides_top_level(self):
        cfg = {
            "target": "arize",
            "endpoint": "top:443",
            "project_name": "shared",
            "harnesses": {"codex": {"endpoint": "codex:443"}},
        }
        assert harness_settings(cfg, "codex") == {"target": "arize", "endpoint": "codex:443", "project_name": "shared"}
        assert harness_settings(cfg, "cursor")["endpoint"] == "top:443"
        _write(self.system, {**cfg, "api_key": "k", "space_id": "s"})
        backend = resolve_backend(_span("codex"))
        assert (backend["endpoint"], backend["project_name"]) == ("codex:443", "shared")


# ---------------------------------------------------------------------------
# setup / uninstall --scope system
# ---------------------------------------------------------------------------


@POSIX_ONLY
class TestRootSetup:
    def test_writes_the_system_config_and_nothing_else(self, tmp_path, system):
        home = _home(tmp_path)
        result = _cli(
            home, system, "root", "setup", "claude", "-y", "--scope", "system", "--reader", "dev",
            **ARIZE, ARIZE_USER_ID="dev@example.com", ARIZE_LOG_PROMPTS="true",
        )  # fmt: skip
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(system.read_text()) == {
            "target": "arize",
            "endpoint": "otlp.arize.com:443",
            "api_key": "sys-key",
            "space_id": "sys-space",
            "user_id": "dev@example.com",
            "logging": {"prompts": True, "tool_details": False, "tool_content": False},
            "harnesses": {"claude-code": {"project_name": "claude-code/dev@example.com"}},
        }
        assert (system.stat().st_mode & 0o777) == 0o400
        assert (system.parent / "reader").read_text() == "dev"
        assert not (home / ".arize").exists()
        assert not (home / ".claude" / "settings.json").exists()
        assert "sys-key" not in result.stdout + result.stderr

    def test_second_harness_keeps_the_first_and_rotates_the_key(self, tmp_path, system):
        home = _home(tmp_path)
        args = ("-y", "--scope", "system", "--reader", "dev")
        assert _cli(home, system, "root", "setup", "claude", *args, **ARIZE).returncode == 0
        rotated = {**ARIZE, "ARIZE_API_KEY": "new-key"}
        result = _cli(home, system, "root", "setup", "codex", *args, **rotated)
        assert result.returncode == 0, result.stdout + result.stderr
        config = json.loads(system.read_text())
        assert set(config["harnesses"]) == {"claude-code", "codex"}
        assert config["api_key"] == "new-key"

    def test_needs_a_reader(self, tmp_path, system):
        result = _cli(_home(tmp_path), system, "root", "setup", "claude", "-y", "--scope", "system", **ARIZE)
        assert result.returncode == 2
        assert "--reader" in result.stderr
        assert not system.exists()

    def test_missing_credentials_write_nothing(self, tmp_path, system):
        result = _cli(_home(tmp_path), system, "root", "setup", "claude", "-y", "--scope", "system", "--reader", "dev")
        assert result.returncode == 1
        assert not system.exists()


@POSIX_ONLY
class TestUserSetupAgainstSystemConfig:
    def test_registers_hooks_and_writes_no_config(self, tmp_path, system):
        home = _home(tmp_path)
        _write(system, {"target": "arize", "api_key": "k", "space_id": "s", "user_id": "dev@example.com"})
        result = _cli(home, system, "dev", "setup", "claude", "-y", "--scope", "system")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Using the system config" in result.stdout
        assert "arize-harness" in (home / ".claude" / "settings.json").read_text()
        assert not (home / ".arize" / "harness" / "config.json").exists()

    def test_missing_system_config_fails(self, tmp_path, system):
        result = _cli(_home(tmp_path), system, "dev", "setup", "claude", "-y", "--scope", "system")
        assert result.returncode == 1
        assert "No system config" in result.stderr

    def test_warns_when_a_user_config_hides_it(self, tmp_path, system):
        home = _home(tmp_path)
        _write(system, {"target": "arize", "api_key": "k", "space_id": "s"})
        _write(home / ".arize" / "harness" / "config.json", {"harnesses": {}})
        result = _cli(home, system, "dev", "setup", "claude", "-y", "--scope", "system")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "hooks ignore the system config" in result.stderr
        assert json.loads((home / ".arize" / "harness" / "config.json").read_text()) == {"harnesses": {}}

    def test_reader_and_backend_are_refused(self, tmp_path, system):
        home = _home(tmp_path)
        assert _cli(home, system, "dev", "setup", "claude", "--scope", "system", "--reader", "x").returncode == 2
        assert _cli(home, system, "dev", "setup", "claude", "--scope", "system", "--backend", "arize").returncode == 2
        assert _cli(home, system, "dev", "setup", "claude", "--reader", "x").returncode == 2


@POSIX_ONLY
class TestUserScopeOverSystemConfig:
    def test_non_interactive_warns_and_writes(self, tmp_path, system):
        home = _home(tmp_path)
        _write(system, {"target": "arize"})
        result = _cli(home, system, "dev", "setup", "claude", "-y", **ARIZE)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ignore the system config" in result.stderr
        assert (home / ".arize" / "harness" / "config.json").exists()

    def test_interactive_no_changes_nothing(self, tmp_path, system):
        home = _home(tmp_path)
        _write(system, {"target": "arize"})
        result = _cli(home, system, "dev", "setup", "claude", stdin="n\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Nothing was changed." in result.stdout
        assert not (home / ".arize").exists()
        assert json.loads(system.read_text()) == {"target": "arize"}


@POSIX_ONLY
class TestUninstallScope:
    def test_root_removes_the_system_config_and_empty_folders(self, tmp_path, system):
        _write(system, {"target": "arize"})
        result = _cli(_home(tmp_path), system, "root", "uninstall", "--scope", "system")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not system.parent.exists()
        assert not system.parent.parent.exists()

    def test_user_cannot_remove_it(self, tmp_path, system):
        _write(system, {"target": "arize"})
        result = _cli(_home(tmp_path), system, "dev", "uninstall", "--scope", "system")
        assert result.returncode == 2
        assert system.exists()

    def test_root_cannot_remove_hooks_with_it(self, tmp_path, system):
        assert _cli(_home(tmp_path), system, "root", "uninstall", "--all", "--scope", "system").returncode == 2

    def test_all_removes_hooks_and_keeps_the_user_config(self, tmp_path, system):
        home = _home(tmp_path)
        _write(system, {"target": "arize", "api_key": "k", "space_id": "s", "harnesses": {"claude-code": {}}})
        assert _cli(home, system, "dev", "setup", "claude", "-y", "--scope", "system").returncode == 0
        user_config = home / ".arize" / "harness" / "config.json"
        _write(user_config, {"user_id": "mine"})
        result = _cli(home, system, "dev", "uninstall", "--all", "--scope", "system")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "arize-harness" not in (home / ".claude" / "settings.json").read_text()
        assert json.loads(user_config.read_text()) == {"user_id": "mine"}
        assert sorted(p.name for p in user_config.parent.iterdir()) == ["config.json"]
        assert system.exists()

    def test_all_without_a_user_config_removes_the_folder(self, tmp_path, system):
        home = _home(tmp_path)
        _write(system, {"target": "arize", "api_key": "k", "space_id": "s", "harnesses": {"claude-code": {}}})
        assert _cli(home, system, "dev", "setup", "claude", "-y", "--scope", "system").returncode == 0
        result = _cli(home, system, "dev", "uninstall", "--all", "--scope", "system")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (home / ".arize" / "harness").exists()


def test_system_scope_is_macos_only(tmp_path, monkeypatch, capsys):
    import core.setup.system_config as sc
    from core import cli

    monkeypatch.setattr(sc, "system_scope_supported", lambda: False)
    assert cli.main(["uninstall", "--scope", "system"]) == 2
    assert "macOS-only" in capsys.readouterr().err


@POSIX_ONLY
def test_status_names_the_config_in_use(tmp_path, system):
    home = _home(tmp_path)
    _write(system, {"target": "arize", "api_key": "k", "space_id": "s", "harnesses": {"codex": {"project_name": "p"}}})
    result = _cli(home, system, "dev", "status", "--json")
    payload = json.loads(result.stdout)
    assert payload["config_in_use"] == str(system)
    (item,) = payload["harnesses"]
    assert (item["name"], item["target"], item["project_name"], item["api_key_present"]) == (
        "codex",
        "arize",
        "p",
        True,
    )

    _write(home / ".arize" / "harness" / "config.json", {})
    result = _cli(home, system, "dev", "status")
    assert "(ignored)" in result.stdout
