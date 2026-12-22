#!/usr/bin/env python3
"""Tests for codex-tracing install/uninstall module (v2 hooks layout)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import tracing.codex._toml as codex_toml
import tracing.codex.install as codex_install
from core.common import trace_settings_path
from tracing.codex.constants import NOTIFY_BIN_NAME

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _harness_env():
    return json.loads(trace_settings_path("codex").read_text())["env"]


PHOENIX_BACKEND = ("phoenix", {"endpoint": "http://localhost:6006", "api_key": ""})
ARIZE_BACKEND = (
    "arize",
    {"endpoint": "otlp.arize.com:443", "api_key": "ak-xxx", "space_id": "U3Bh"},
)


@pytest.fixture()
def fake_home(tmp_path, monkeypatch):
    """Redirect all paths to a temp directory."""
    install_dir = tmp_path / ".arize" / "harness"
    install_dir.mkdir(parents=True)
    config_file = install_dir / "config.json"
    venv_bin_dir = install_dir / "venv" / "bin"
    venv_bin_dir.mkdir(parents=True)

    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    monkeypatch.setattr("core.setup.INSTALL_DIR", install_dir)
    monkeypatch.setattr("core.setup.CONFIG_FILE", config_file)
    monkeypatch.setattr("core.setup.VENV_DIR", install_dir / "venv")
    monkeypatch.setattr("core.setup.BIN_DIR", install_dir / "bin")
    monkeypatch.setattr("core.setup.RUN_DIR", install_dir / "run")
    monkeypatch.setattr("core.setup.LOG_DIR", install_dir / "logs")
    monkeypatch.setattr("core.setup.STATE_DIR", install_dir / "state")
    monkeypatch.setattr("core.constants.STATE_BASE_DIR", install_dir / "state")

    monkeypatch.setattr("core.constants.CONFIG_FILE", config_file)
    monkeypatch.setattr("core.config.CONFIG_FILE", config_file)

    monkeypatch.setattr(codex_install, "CONFIG_FILE", config_file)
    monkeypatch.delenv("CODEX_HOME", raising=False)

    return tmp_path


@pytest.fixture(autouse=True)
def _stub_logging_prompts(monkeypatch):
    """Auto-stub the content-logging wizard so tests don't block on stdin."""
    monkeypatch.setattr(
        codex_install,
        "prompt_content_logging",
        lambda: {"prompts": True, "tool_details": True, "tool_content": True},
    )
    monkeypatch.setattr(codex_install, "write_logging_config", lambda block, config_path=None: None)
    monkeypatch.setattr(codex_install, "preflight_client_compatibility", lambda: None)


@pytest.fixture()
def mock_prompts(monkeypatch):
    """Mock interactive prompts to return phoenix defaults."""
    monkeypatch.setattr("core.setup.prompt_project_name", lambda name, target, config, user_id="": name)
    monkeypatch.setattr("core.setup.prompt_user_id", lambda: "")
    monkeypatch.setattr(
        "core.setup.prompt_backend",
        lambda existing_harnesses=None: PHOENIX_BACKEND,
    )


def _mock_prompts_arize(monkeypatch):
    """Mock interactive prompts to return arize defaults."""
    monkeypatch.setattr("core.setup.prompt_project_name", lambda name, target, config, user_id="": name)
    monkeypatch.setattr("core.setup.prompt_user_id", lambda: "")
    monkeypatch.setattr(
        "core.setup.prompt_backend",
        lambda existing_harnesses=None: ARIZE_BACKEND,
    )


def _expected_notify_cmd(fake_home: Path) -> str:
    """The old venv notify command."""
    return str(fake_home / ".arize" / "harness" / "venv" / "bin" / NOTIFY_BIN_NAME)


def _expected_notify_argv() -> list:
    """The ``notify`` argv install writes."""
    from core.setup.runner import hook_argv

    return hook_argv("codex", "notify")


def _hook_commands(toml_data: dict, event: str) -> list[str]:
    """Extract the inner command strings from all [[hooks.<event>]] entries."""
    entries = toml_data.get("hooks", {}).get(event, [])
    cmds: list[str] = []
    for entry in entries:
        for h in entry.get("hooks", []):
            cmd = h.get("command")
            if isinstance(cmd, str):
                cmds.append(cmd)
    return cmds


# ---------------------------------------------------------------------------
# TOML helper tests
# ---------------------------------------------------------------------------


class TestTomlHelpers:
    """Tests for the TOML read/write helpers."""

    def test_roundtrip_simple(self, tmp_path):
        data = {
            "notify": ["/usr/bin/hook"],
            "model": {"name": "gpt-4"},
        }
        p = tmp_path / "config.toml"
        codex_toml._toml_write(data, p)
        parsed = codex_toml._toml_load_strict(p)
        assert parsed["notify"] == ["/usr/bin/hook"]
        assert parsed["model"]["name"] == "gpt-4"

    def test_roundtrip_array_of_tables(self, tmp_path):
        """Array-of-tables ([[a.b]]) round-trips via tomllib."""
        tomllib = pytest.importorskip("tomllib")
        data = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "/x", "timeout": 30}]}]}}
        p = tmp_path / "config.toml"
        codex_toml._toml_write(data, p)
        text = p.read_text()
        assert "[[hooks.SessionStart]]" in text
        parsed = tomllib.loads(text)
        assert parsed == data

    def test_roundtrip_windows_path_with_backslashes(self, tmp_path):
        win_path = r"C:\Users\foo\.arize\harness\venv\Scripts\arize-hook-codex-notify.exe"
        data = {"notify": [win_path]}
        p = tmp_path / "config.toml"
        codex_toml._toml_write(data, p)

        raw = p.read_text()
        assert f"'{win_path}'" in raw
        assert "\\\\" not in raw

        parsed = codex_toml._toml_load_strict(p)
        assert parsed["notify"] == [win_path]

    def test_roundtrip_value_with_single_quote_falls_back_to_basic(self, tmp_path):
        data = {"desc": "it's a value"}
        p = tmp_path / "config.toml"
        codex_toml._toml_write(data, p)

        raw = p.read_text()
        assert 'desc = "it\'s a value"' in raw

    def test_roundtrip_float(self, tmp_path):
        """A float value round-trips as a float, not a string."""
        data = {"otel_x": 1.5}
        p = tmp_path / "config.toml"
        codex_toml._toml_write(data, p)

        raw = p.read_text()
        assert "otel_x = 1.5" in raw

        parsed = codex_toml._toml_load_strict(p)
        assert parsed["otel_x"] == 1.5
        assert isinstance(parsed["otel_x"], float)


class TestTomlLoadStrict:
    """Unit tests for _toml_load_strict's own contract, independent of install()."""

    def test_missing_file_returns_empty_dict(self, tmp_path):
        p = tmp_path / "does-not-exist.toml"
        assert codex_toml._toml_load_strict(p) == {}

    def test_malformed_toml_raises_value_error(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text("[otel\nendpoint = 'broken'\n")

        with pytest.raises(ValueError, match="Malformed TOML"):
            codex_toml._toml_load_strict(p)

    def test_missing_tomllib_raises_value_error(self, tmp_path, monkeypatch):
        """The parser reports a domain error when its TOML reader is unavailable."""
        monkeypatch.setattr(codex_toml, "_tomllib", None)
        p = tmp_path / "config.toml"
        p.write_text('notify = ["/usr/bin/hook"]\n')

        with pytest.raises(ValueError, match="Cannot validate TOML without a TOML parser"):
            codex_toml._toml_load_strict(p)


# ---------------------------------------------------------------------------
# Install tests — v2 hooks layout
# ---------------------------------------------------------------------------


class TestInstall:
    """Tests for install() under the v2 hooks layout."""

    def test_install_fresh_writes_flat_phoenix_entry(self, fake_home, mock_prompts):
        codex_install.install()

        config_file = fake_home / ".arize" / "harness" / "config.json"
        config = json.loads(config_file.read_text())
        entry = config["harnesses"]["codex"]
        assert entry["target"] == "phoenix"
        assert entry["endpoint"] == "http://localhost:6006"
        assert entry["api_key"] == ""
        assert entry["project_name"] == "codex"
        assert "backend" not in config
        assert "collector" not in config

    def test_install_fresh_writes_flat_arize_entry(self, fake_home, monkeypatch):
        _mock_prompts_arize(monkeypatch)
        codex_install.install()

        config_file = fake_home / ".arize" / "harness" / "config.json"
        config = json.loads(config_file.read_text())
        entry = config["harnesses"]["codex"]
        assert entry["target"] == "arize"
        assert entry["endpoint"] == "otlp.arize.com:443"
        assert entry["api_key"] == "ak-xxx"
        assert entry["space_id"] == "U3Bh"
        assert entry["project_name"] == "codex"

    def test_install_uses_custom_codex_home(self, fake_home, mock_prompts, monkeypatch):
        custom_home = fake_home / "alternate-codex"
        custom_home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(custom_home))

        codex_install.install()

        assert (custom_home / "hooks.json").is_file()
        assert trace_settings_path("codex").is_file()
        assert not (fake_home / ".codex").exists()

    @pytest.mark.parametrize("raw_home", ["~/.codex", "$HOME/.codex"], ids=["tilde", "env-var"])
    def test_codex_home_expands_tilde_and_env_vars(self, fake_home, mock_prompts, monkeypatch, raw_home):
        """Shell-style ``~`` and ``$VAR`` in CODEX_HOME should expand to the real home."""
        default_home = fake_home / ".codex"
        default_home.mkdir()
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("CODEX_HOME", raw_home)

        codex_install.install()

        assert (default_home / "hooks.json").is_file()
        assert trace_settings_path("codex").is_file()

    def test_empty_codex_home_uses_default(self, fake_home, mock_prompts, monkeypatch):
        monkeypatch.setenv("CODEX_HOME", "")

        codex_install.install()

        assert (fake_home / ".codex" / "hooks.json").is_file()
        assert trace_settings_path("codex").is_file()

    def test_install_writes_lifecycle_layout(self, fake_home, mock_prompts):
        codex_install.install()
        home = fake_home / ".codex"
        data = json.loads((home / "hooks.json").read_text())
        assert set(data["hooks"]) == set(codex_install.LIFECYCLE_EVENTS)
        for event in codex_install.LIFECYCLE_EVENTS:
            assert len(_hook_commands(data, event)) == 1
        assert codex_toml._toml_load_strict(home / "config.toml") == {}

    def test_install_writes_env_file(self, fake_home, mock_prompts):
        codex_install.install()

        assert _harness_env() == {"ARIZE_TRACE_ENABLED": "true"}
        assert not (fake_home / ".codex" / "arize-env.sh").exists()

    def test_reinstall_keeps_trace_disabled(self, fake_home, mock_prompts):
        codex_install.install()
        trace_settings_path("codex").write_text(json.dumps({"env": {"ARIZE_TRACE_ENABLED": "false"}}))
        codex_install.install()
        assert _harness_env()["ARIZE_TRACE_ENABLED"] == "false"

    def test_install_migrates_arize_env_sh(self, fake_home, mock_prompts, monkeypatch):
        legacy = fake_home / ".codex" / "arize-env.sh"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("export ARIZE_TRACE_ENABLED=false\nexport ARIZE_VERBOSE=true\n")
        monkeypatch.setattr("core.common._codex_env_file", lambda: legacy)
        codex_install.install()
        assert _harness_env() == {"ARIZE_TRACE_ENABLED": "false", "ARIZE_VERBOSE": "true"}
        assert not legacy.exists()

    def test_install_existing_codex_entry_only_updates_project_name(self, fake_home, monkeypatch):
        config_file = fake_home / ".arize" / "harness" / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "harnesses": {
                        "codex": {
                            "project_name": "old-name",
                            "target": "arize",
                            "endpoint": "otlp.arize.com:443",
                            "api_key": "ak-existing",
                            "space_id": "S123",
                        }
                    }
                },
                indent=2,
            )
        )

        monkeypatch.setattr("core.setup.prompt_project_name", lambda name, target, config, user_id="": "new-name")
        monkeypatch.setattr("core.setup.prompt_user_id", lambda: "")

        codex_install.install()

        config = json.loads(config_file.read_text())
        entry = config["harnesses"]["codex"]
        assert entry["project_name"] == "new-name"
        assert entry["target"] == "arize"
        assert entry["api_key"] == "ak-existing"
        assert entry["space_id"] == "S123"

    def test_reinstall_preserves_saved_project_with_new_identity(self, fake_home, monkeypatch):
        from core.setup import prompt_project_name

        config_file = fake_home / ".arize" / "harness" / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "user_id": "new@example.com",
                    "harnesses": {
                        "codex": {
                            "project_name": "saved-codex-project",
                            "target": "arize",
                            "endpoint": "otlp.arize.com:443",
                            "api_key": "ak-existing",
                            "space_id": "S123",
                        },
                        "cursor": {"project_name": "keep-cursor", "target": "phoenix"},
                    },
                }
            )
        )
        monkeypatch.setattr("core.setup.prompt_project_name", prompt_project_name)
        monkeypatch.setenv("ARIZE_NONINTERACTIVE", "1")
        monkeypatch.setenv("ARIZE_BACKEND", "arize")
        monkeypatch.setenv("ARIZE_API_KEY", "ak-existing")
        monkeypatch.setenv("ARIZE_SPACE_ID", "S123")
        monkeypatch.delenv("ARIZE_PROJECT_NAME", raising=False)

        codex_install.install()

        config = json.loads(config_file.read_text())
        assert config["harnesses"]["codex"]["project_name"] == "saved-codex-project"
        assert config["harnesses"]["cursor"] == {"project_name": "keep-cursor", "target": "phoenix"}

    def test_install_offers_copy_from_existing_arize_harness(self, fake_home, monkeypatch):
        config_file = fake_home / ".arize" / "harness" / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "harnesses": {
                        "claude-code": {
                            "project_name": "claude-code",
                            "target": "arize",
                            "endpoint": "otlp.arize.com:443",
                            "api_key": "ak-shared",
                            "space_id": "S-shared",
                        }
                    }
                },
                indent=2,
            )
        )

        captured_kwargs = {}

        def fake_prompt_backend(existing_harnesses=None):
            captured_kwargs["existing_harnesses"] = existing_harnesses
            return (
                "arize",
                {
                    "endpoint": "otlp.arize.com:443",
                    "api_key": "ak-shared",
                    "space_id": "S-shared",
                },
            )

        monkeypatch.setattr("core.setup.prompt_project_name", lambda name, target, config, user_id="": name)
        monkeypatch.setattr("core.setup.prompt_user_id", lambda: "")
        monkeypatch.setattr("core.setup.prompt_backend", fake_prompt_backend)

        codex_install.install()

        assert "claude-code" in captured_kwargs["existing_harnesses"]

        config = json.loads(config_file.read_text())
        codex_entry = config["harnesses"]["codex"]
        assert codex_entry["target"] == "arize"
        assert codex_entry["api_key"] == "ak-shared"
        assert codex_entry["space_id"] == "S-shared"

    def test_reinstall_is_idempotent(self, fake_home, mock_prompts):
        """Reinstall preserves hooks bytes and does not duplicate registrations."""
        codex_install.install()
        hooks_path = fake_home / ".codex" / "hooks.json"
        first = hooks_path.read_bytes()
        first_stat = hooks_path.stat()
        codex_install.install()
        assert hooks_path.read_bytes() == first
        assert hooks_path.stat().st_mtime_ns == first_stat.st_mtime_ns
        data = json.loads(first)
        for event in codex_install.LIFECYCLE_EVENTS:
            assert len(_hook_commands(data, event)) == 1

    def test_install_with_user_id(self, fake_home, monkeypatch):
        monkeypatch.setattr("core.setup.prompt_project_name", lambda name, target, config, user_id="": name)
        monkeypatch.setattr("core.setup.prompt_user_id", lambda: "test-user")
        monkeypatch.setattr(
            "core.setup.prompt_backend",
            lambda existing_harnesses=None: PHOENIX_BACKEND,
        )

        codex_install.install()

        assert _harness_env()["ARIZE_USER_ID"] == "test-user"

    def test_install_with_skills_copies_skills(self, fake_home, mock_prompts):
        with patch.object(codex_install, "install_skills") as m_install_skills:
            codex_install.install(with_skills=True)
            m_install_skills.assert_called_once_with("codex")

    def test_install_prints_completion_message(self, fake_home, mock_prompts, capsys):
        """Install prints a brief success confirmation."""
        codex_install.install()
        out = capsys.readouterr().out
        assert "Codex tracing registered" in out

    def test_install_preserves_unrelated_toml_sections(self, fake_home, mock_prompts):
        """A pre-existing [model] block survives install."""
        toml_path = fake_home / ".codex" / "config.toml"
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        toml_path.write_text('[model]\nname = "gpt-4"\n')

        codex_install.install()
        data = codex_toml._toml_load_strict(toml_path)
        assert data.get("model", {}).get("name") == "gpt-4"
        assert "notify" not in data

    def test_install_rejects_invalid_codex_home_without_touching_default(self, fake_home, mock_prompts, monkeypatch):
        default_home = fake_home / ".codex"
        default_home.mkdir()
        default_toml = default_home / "config.toml"
        default_toml.write_text('[model]\nname = "default-profile"\n')
        missing_home = fake_home / "missing-codex"
        monkeypatch.setenv("CODEX_HOME", str(missing_home))

        with pytest.raises(ValueError, match="CODEX_HOME"):
            codex_install.install()

        assert default_toml.read_text() == '[model]\nname = "default-profile"\n'
        assert not (fake_home / ".arize" / "harness" / "config.json").exists()

    def test_install_rejects_malformed_shared_config_without_overwriting(self, fake_home, mock_prompts, monkeypatch):
        config_file = fake_home / ".arize" / "harness" / "config.json"
        original = '{"harnesses": '
        config_file.write_text(original)
        custom_home = fake_home / "alternate-codex"
        custom_home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(custom_home))

        with pytest.raises(ValueError, match="Malformed JSON"):
            codex_install.install()

        assert config_file.read_text() == original
        assert not (custom_home / "config.toml").exists()
        assert not (custom_home / "arize-env.sh").exists()

    def test_install_rejects_malformed_codex_toml_without_overwriting(self, fake_home, mock_prompts, monkeypatch):
        custom_home = fake_home / "alternate-codex"
        custom_home.mkdir()
        toml_file = custom_home / "config.toml"
        original = "[otel\nendpoint = 'broken'\n"
        toml_file.write_text(original)
        monkeypatch.setenv("CODEX_HOME", str(custom_home))

        with pytest.raises(ValueError, match="Malformed TOML"):
            codex_install.install()

        assert toml_file.read_text() == original
        assert not (custom_home / "arize-env.sh").exists()

    def test_uninstall_uses_custom_codex_home(self, fake_home, mock_prompts, monkeypatch):
        custom_home = fake_home / "alternate-codex"
        custom_home.mkdir()
        notify_cmd = _expected_notify_cmd(fake_home)
        (custom_home / "config.toml").write_text(f"notify = ['{notify_cmd}']\n")
        (custom_home / "arize-env.sh").write_text("export ARIZE_TRACE_ENABLED=true\n")
        default_home = fake_home / ".codex"
        default_home.mkdir()
        default_toml = default_home / "config.toml"
        default_toml.write_text('notify = ["foreign-default"]\n')
        monkeypatch.setenv("CODEX_HOME", str(custom_home))

        codex_install.uninstall()

        assert codex_toml._toml_load_strict(custom_home / "config.toml") == {}
        assert not (custom_home / "arize-env.sh").exists()
        assert default_toml.read_text() == 'notify = ["foreign-default"]\n'


# ---------------------------------------------------------------------------
# Uninstall tests
# ---------------------------------------------------------------------------


class TestUninstall:
    """Tests for uninstall()."""

    def test_uninstall_removes_codex_entry(self, fake_home, mock_prompts):
        codex_install.install()
        codex_install.uninstall()

        config_file = fake_home / ".arize" / "harness" / "config.json"
        config = json.loads(config_file.read_text())
        assert "codex" not in config.get("harnesses", {})

    def test_uninstall_keeps_unrelated_tracing_settings(self, fake_home, mock_prompts):
        from core.common import set_harness_tracing

        codex_install.install()
        path = trace_settings_path("codex")
        data = json.loads(path.read_text())
        data["env"]["ARIZE_VERBOSE"] = "true"
        data["custom"] = {"keep": True}
        path.write_text(json.dumps(data))
        set_harness_tracing("codex", False)

        codex_install.uninstall()

        assert json.loads(path.read_text()) == {"env": {"ARIZE_VERBOSE": "true"}, "custom": {"keep": True}}

    def test_uninstall_removes_our_toml_entries_preserves_unrelated(self, fake_home, mock_prompts):
        codex_install.install()

        toml_path = fake_home / ".codex" / "config.toml"
        data = codex_toml._toml_load_strict(toml_path)
        data["model"] = {"name": "gpt-4"}
        codex_toml._toml_write(data, toml_path)

        codex_install.uninstall()

        assert toml_path.is_file()
        remaining = codex_toml._toml_load_strict(toml_path)
        assert remaining.get("model", {}).get("name") == "gpt-4"
        assert "notify" not in remaining
        assert "hooks" not in remaining

        assert not trace_settings_path("codex").exists()

    def test_uninstall_preserves_foreign_notify(self, fake_home, mock_prompts):
        toml_path = fake_home / ".codex" / "config.toml"
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        toml_path.write_text('notify = ["/usr/local/bin/my-custom-hook", "--flag"]\n')
        codex_install.install()
        assert trace_settings_path("codex").is_file()
        assert codex_toml._toml_load_strict(toml_path)["notify"] == ["/usr/local/bin/my-custom-hook", "--flag"]

        codex_install.uninstall()

        remaining = codex_toml._toml_load_strict(toml_path)
        assert remaining["notify"] == ["/usr/local/bin/my-custom-hook", "--flag"]

    def test_uninstall_preserves_old_command_argument_in_foreign_notify(self, fake_home, mock_prompts):
        toml_path = fake_home / ".codex" / "config.toml"
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        toml_path.write_text(f'notify = ["/usr/local/bin/my-custom-hook", "{_expected_notify_cmd(fake_home)}"]\n')

        codex_install.uninstall()

        assert codex_toml._toml_load_strict(toml_path)["notify"] == [
            "/usr/local/bin/my-custom-hook",
            _expected_notify_cmd(fake_home),
        ]

    def test_uninstall_preserves_foreign_hook_entries(self, fake_home, mock_prompts):
        """A non-arize hook entry under [[hooks.PreToolUse]] survives uninstall."""
        codex_install.install()

        # Manually add a foreign hook entry (current install layout has no hooks).
        toml_path = fake_home / ".codex" / "config.toml"
        data = codex_toml._toml_load_strict(toml_path)
        data.setdefault("hooks", {}).setdefault("PreToolUse", []).append(
            {"hooks": [{"type": "command", "command": "/usr/local/bin/their-hook"}]}
        )
        codex_toml._toml_write(data, toml_path)

        codex_install.uninstall()

        remaining = codex_toml._toml_load_strict(toml_path)
        # Only the foreign hook survives.
        remaining_cmds = _hook_commands(remaining, "PreToolUse")
        assert remaining_cmds == ["/usr/local/bin/their-hook"]

    def test_uninstall_no_op_when_not_installed(self, fake_home):
        # Should not raise; nothing to do.
        codex_install.uninstall()

    def test_uninstall_is_idempotent(self, fake_home, mock_prompts):
        codex_install.install()

        codex_install.uninstall()
        # Second uninstall should not raise.
        codex_install.uninstall()

        config_file = fake_home / ".arize" / "harness" / "config.json"
        if config_file.is_file():
            config = json.loads(config_file.read_text())
            assert "codex" not in config.get("harnesses", {})


# ---------------------------------------------------------------------------
# Dry-run tests
# ---------------------------------------------------------------------------


class TestDryRun:
    """Tests for dry-run mode."""

    def test_install_dry_run_writes_nothing(self, fake_home, mock_prompts, monkeypatch):
        monkeypatch.setenv("ARIZE_DRY_RUN", "true")

        codex_install.install()

        codex_dir = fake_home / ".codex"
        assert not (codex_dir / "config.toml").exists()
        assert not (codex_dir / "arize-env.sh").exists()

        config_file = fake_home / ".arize" / "harness" / "config.json"
        assert not config_file.exists()

    def test_dry_run_uninstall_preserves_files(self, fake_home, mock_prompts, monkeypatch):
        codex_install.install()

        toml_path = fake_home / ".codex" / "hooks.json"
        env_path = trace_settings_path("codex")
        assert toml_path.is_file()
        assert env_path.is_file()

        monkeypatch.setenv("ARIZE_DRY_RUN", "true")
        codex_install.uninstall()

        assert toml_path.is_file()
        assert env_path.is_file()


# ---------------------------------------------------------------------------
# Legacy [otel.exporter.otlp-http] cleanup — third-party preservation
# ---------------------------------------------------------------------------

_THIRD_PARTY_OTEL_FIXTURE = (
    "[otel]\n"
    "log_user_prompt = true\n"
    'metrics_exporter = "none"\n'
    "\n"
    "[otel.exporter.otlp-http]\n"
    'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
    'protocol = "binary"\n'
    'headers = { Authorization = "Bearer example-redacted" }\n'
    "\n"
    "[otel.trace_exporter.otlp-http]\n"
    'endpoint = "http://127.0.0.1:4318/v1/traces"\n'
    'protocol = "binary"\n'
)


class TestLegacyOtelCleanup:
    """Regression coverage for issue #94."""

    def test_third_party_fixture_untouched_on_install_path(self, tmp_path):
        """Simulates the cleanup call install() makes at startup."""
        config_path = tmp_path / "config.toml"
        config_path.write_text(_THIRD_PARTY_OTEL_FIXTURE)

        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == _THIRD_PARTY_OTEL_FIXTURE

    def test_third_party_fixture_untouched_on_uninstall_path(self, tmp_path):
        """uninstall() calls the identical cleanup — running it again must still no-op."""
        config_path = tmp_path / "config.toml"
        config_path.write_text(_THIRD_PARTY_OTEL_FIXTURE)

        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)  # simulated install-path cleanup
        _strip_v1_otel_block(config_path)  # simulated uninstall-path cleanup

        assert config_path.read_text() == _THIRD_PARTY_OTEL_FIXTURE

    def test_arize_owned_block_is_removed_other_otel_entries_survive(self, tmp_path):
        """An Arize-owned exporter is removed; sibling [otel] content survives."""
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            "[otel]\n"
            "log_user_prompt = true\n"
            "\n"
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
            "\n"
            "[otel.trace_exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/traces"\n'
            'protocol = "binary"\n'
        )
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        content = config_path.read_text()
        assert "[otel.exporter.otlp-http]" not in content
        assert "http://127.0.0.1:4318/v1/logs" not in content
        assert "log_user_prompt = true" in content
        assert "[otel.trace_exporter.otlp-http]" in content
        assert 'endpoint = "http://127.0.0.1:4318/v1/traces"' in content

    def test_v1_fixture_with_comment_and_bare_otel_header_becomes_empty(self, tmp_path):
        """The exact five-line block v1 wrote (plus its leading blank) is removed whole."""
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            "\n"
            "# Arize shared collector — captures Codex events for rich span trees\n"
            "[otel]\n"
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
        )
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == ""

    def test_v1_fixture_cleanup_restores_existing_config(self, tmp_path):
        """Removing the old writer's block restores preceding config bytes."""
        config_path = tmp_path / "config.toml"
        original = '[general]\nname = "x"\n'
        config_path.write_text(
            original
            + "\n# Arize shared collector — captures Codex events for rich span trees\n"
            + "[otel]\n[otel.exporter.otlp-http]\n"
            + 'endpoint = "http://127.0.0.1:4318/v1/logs"\nprotocol = "json"\n'
        )
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == original

    def test_populated_otel_header_and_foreign_comment_survive(self, tmp_path):
        """A [otel] table with its own keys and a comment that is not Arize's literal stay."""
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            "# my own otel notes\n"
            "[otel]\n"
            "log_user_prompt = true\n"
            "\n"
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
        )
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == "# my own otel notes\n[otel]\nlog_user_prompt = true\n"

    def test_bare_otel_header_under_foreign_comment_keeps_both(self, tmp_path):
        """A bare [otel] header under a comment that is not ours stays with its comment."""
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            "# not the Arize comment\n"
            "[otel]\n"
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
        )
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == "# not the Arize comment\n[otel]\n"

    @pytest.mark.xfail(
        strict=True,
        reason="A user's own loopback otlp-http/json logs exporter is indistinguishable from the v1 shape by value",
    )
    def test_user_owned_loopback_json_exporter_is_a_known_false_positive(self, tmp_path):
        """Documents the accepted limitation: by-value ownership inference removes this table."""
        config_path = tmp_path / "config.toml"
        original = (
            "# my local otel collector\n"
            "[otel]\n"
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
        )
        config_path.write_text(original)
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == original

    def test_owned_looking_block_with_extra_key_is_preserved(self, tmp_path):
        """A block shaped like Arize's but carrying an extra key (headers) is
        third-party and must survive byte-for-byte."""
        config_path = tmp_path / "config.toml"
        original = (
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
            'headers = { Authorization = "Bearer secret" }\n'
        )
        config_path.write_text(original)
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == original

    def test_dry_run_changes_nothing(self, tmp_path, monkeypatch):
        """ARIZE_DRY_RUN=true must not touch the file even when the block is owned."""
        config_path = tmp_path / "config.toml"
        original = (
            "[otel]\nlog_user_prompt = true\n\n"
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
        )
        config_path.write_text(original)
        monkeypatch.setenv("ARIZE_DRY_RUN", "true")

        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == original

    def test_cleanup_is_idempotent(self, tmp_path):
        """Running the cleanup twice removes the owned block once, then no-ops."""
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            "[otel]\nlog_user_prompt = true\n\n"
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
        )
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)
        once = config_path.read_text()
        assert "[otel.exporter.otlp-http]" not in once

        _strip_v1_otel_block(config_path)
        twice = config_path.read_text()
        assert twice == once

    def test_inline_table_syntax_is_left_untouched(self, tmp_path):
        """An Arize-shaped exporter written as an inline table has no literal
        ``[otel.exporter.otlp-http]`` header line to locate — leave it alone
        rather than falling back to a dict rewrite that could touch the wrong
        text"""
        config_path = tmp_path / "config.toml"
        original = '[otel.exporter]\notlp-http = { endpoint = "http://127.0.0.1:4318/v1/logs", protocol = "json" }\n'
        config_path.write_text(original)
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == original

    def test_quoted_key_header_is_left_untouched(self, tmp_path):
        """A quoted-key header (``[otel.exporter."otlp-http"]``) is not the
        literal bare header Arize writes, so it must be left alone too."""
        config_path = tmp_path / "config.toml"
        original = '[otel.exporter."otlp-http"]\nendpoint = "http://127.0.0.1:4318/v1/logs"\nprotocol = "json"\n'
        config_path.write_text(original)
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        assert config_path.read_text() == original

    def test_header_inside_multiline_string_is_not_matched(self, tmp_path):
        """A line that merely *looks like* the header inside a multi-line
        string must not be treated as the table to remove; the real table
        elsewhere in the file is still removed, and the string survives."""
        config_path = tmp_path / "config.toml"
        original = (
            "[otel]\n"
            'note = """\n'
            "[otel.exporter.otlp-http]\n"
            '"""\n'
            "\n"
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
        )
        config_path.write_text(original)
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        content = config_path.read_text()
        # The string is untouched, including the fake header line inside it.
        assert '"""\n[otel.exporter.otlp-http]\n"""' in content
        # The real table is gone.
        assert content.count("[otel.exporter.otlp-http]") == 1
        assert "http://127.0.0.1:4318/v1/logs" not in content
        # And the file is valid TOML again through the project's parser helper.
        codex_toml._toml_load_strict(config_path)

    def test_trailing_comment_before_next_table_is_preserved(self, tmp_path):
        """A comment that belongs to the table *after* the removed one must
        survive the removal (issue #94 review)."""
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            "[otel.exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/logs"\n'
            'protocol = "json"\n'
            "\n"
            "# my own trace exporter, do not touch\n"
            "[otel.trace_exporter.otlp-http]\n"
            'endpoint = "http://127.0.0.1:4318/v1/traces"\n'
            'protocol = "binary"\n'
        )
        from tracing.codex.install_legacy import _strip_v1_otel_block

        _strip_v1_otel_block(config_path)

        content = config_path.read_text()
        assert "[otel.exporter.otlp-http]" not in content
        assert "# my own trace exporter, do not touch" in content
        assert "[otel.trace_exporter.otlp-http]" in content


class TestEndToEndThirdPartyOtelPreservation:
    """End-to-end regression for issue #94, driven through the real
    install()/uninstall() entry points (not just the isolated
    _strip_v1_otel_block() unit above), covering the exact issue fixture.

    install()/uninstall() rewrite config.toml through _codex_toml_apply()/
    _codex_toml_remove() to add/remove one ``notify`` entry. A separate,
    pre-existing limitation (drops comments, restructures inline tables)
    called out as out of scope in the issue #94 review. So, this asserts
    on parsed TOML values, not raw bytes.
    """

    def test_install_then_uninstall_preserves_third_party_otel(self, fake_home, mock_prompts):
        toml_path = fake_home / ".codex" / "config.toml"
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        toml_path.write_text(_THIRD_PARTY_OTEL_FIXTURE)

        def _assert_third_party_otel_intact():
            data = codex_toml._toml_load_strict(toml_path)
            otel = data["otel"]
            assert otel["log_user_prompt"] is True
            assert otel["metrics_exporter"] == "none"
            exporter = otel["exporter"]["otlp-http"]
            assert exporter["endpoint"] == "http://127.0.0.1:4318/v1/logs"
            assert exporter["protocol"] == "binary"
            assert exporter["headers"] == {"Authorization": "Bearer example-redacted"}
            trace_exporter = otel["trace_exporter"]["otlp-http"]
            assert trace_exporter["endpoint"] == "http://127.0.0.1:4318/v1/traces"
            assert trace_exporter["protocol"] == "binary"

        codex_install.install()
        _assert_third_party_otel_intact()

        codex_install.uninstall()
        _assert_third_party_otel_intact()


# ---------------------------------------------------------------------------
# Env file heuristic tests
# ---------------------------------------------------------------------------


class TestEnvFileHeuristic:
    """Tests for _is_our_env_file()."""

    def test_recognizes_our_file(self, tmp_path):
        p = tmp_path / "arize-env.sh"
        p.write_text("export ARIZE_TRACE_ENABLED=true\nexport ARIZE_CODEX_BUFFER_PORT=4318\n")
        assert codex_install._is_our_env_file(p) is True

    def test_rejects_foreign_file(self, tmp_path):
        p = tmp_path / "arize-env.sh"
        p.write_text("#!/bin/bash\necho hello\nexport SOMETHING=else\n")
        assert codex_install._is_our_env_file(p) is False

    def test_rejects_large_file(self, tmp_path):
        p = tmp_path / "arize-env.sh"
        lines = [f"export ARIZE_VAR_{i}=val" for i in range(20)]
        p.write_text("\n".join(lines) + "\n")
        assert codex_install._is_our_env_file(p) is False

    def test_missing_file(self, tmp_path):
        p = tmp_path / "nonexistent"
        assert codex_install._is_our_env_file(p) is False


# ---------------------------------------------------------------------------
# _codex_toml_apply / _codex_toml_remove unit tests
# ---------------------------------------------------------------------------


OURS = ["/x/arize-harness", "hook", "codex", "notify"]


class TestTomlApplyRemove:
    """Tests for the notify-only TOML helpers."""

    @pytest.fixture
    def old_hook(self, fake_home):
        """The old venv's ``arize-hook-codex-<name>`` path."""
        return lambda name: (fake_home / ".arize" / "harness" / "venv" / "bin" / f"arize-hook-codex-{name}").as_posix()

    def _write_mixed_group(self, p: Path, old_hook) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            "[[hooks.PreToolUse]]\n"
            'matcher = "Bash"\n'
            f"hooks = [{{ type = 'command', command = '{old_hook('tool')}' }}, "
            "{ type = 'command', command = '/usr/local/bin/my-audit-hook' }]\n"
            "[[hooks.Stop]]\n"
            "hooks = [{ type = 'command', command = '/home/me/bin/my-arize-hook-codex-wrapper.sh' }]\n"
        )

    def _assert_only_users_hooks(self, data: dict) -> None:
        assert data["hooks"]["PreToolUse"] == [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/local/bin/my-audit-hook"}]}
        ]
        assert _hook_commands(data, "Stop") == ["/home/me/bin/my-arize-hook-codex-wrapper.sh"]

    def test_apply_keeps_the_users_hooks_in_a_group_with_ours(self, fake_home, old_hook):
        p = fake_home / ".codex" / "config.toml"
        self._write_mixed_group(p, old_hook)
        self._apply(p)
        first = p.read_text()
        data = codex_toml._toml_load_strict(p)
        assert "notify" not in data
        self._assert_only_users_hooks(data)
        self._apply(p)
        assert p.read_text() == first

    @pytest.mark.parametrize("apply", [True, False], ids=["setup", "uninstall"])
    def test_flat_command_entries(self, fake_home, old_hook, monkeypatch, apply):
        """Entries with their own ``command``, absolute or ``~/``, are ours; the user's are kept."""
        monkeypatch.setenv("HOME", str(fake_home))
        p = fake_home / ".codex" / "config.toml"
        p.parent.mkdir(parents=True)
        p.write_text(
            f'[[hooks.Stop]]\ncommand = ["{old_hook("stop")}"]\n'
            '[[hooks.SessionStart]]\ncommand = ["~/.arize/harness/venv/bin/arize-hook-codex-session"]\n'
            '[[hooks.PreToolUse]]\ncommand = ["/x/arize-harness", "hook", "codex", "notify"]\n'
            '[[hooks.Stop]]\ncommand = ["/usr/local/bin/my-stop"]\n'
            '[[hooks.Stop]]\ncommand = "/home/me/bin/my-arize-hook-codex-wrapper.sh"\n'
        )
        if apply:
            self._apply(p)
        else:
            codex_install._codex_toml_remove(p)
        assert codex_toml._toml_load_strict(p)["hooks"] == {
            "Stop": [
                {"command": ["/usr/local/bin/my-stop"]},
                {"command": "/home/me/bin/my-arize-hook-codex-wrapper.sh"},
            ]
        }

    def test_remove_keeps_the_users_hooks_in_a_group_with_ours(self, fake_home, old_hook):
        p = fake_home / ".codex" / "config.toml"
        self._write_mixed_group(p, old_hook)
        codex_install._codex_toml_remove(p)
        self._assert_only_users_hooks(codex_toml._toml_load_strict(p))

    def _apply(self, p: Path, argv=OURS) -> bool:
        return codex_install._codex_toml_apply(p, argv)

    def test_apply_to_absent_file(self, tmp_path):
        p = tmp_path / "config.toml"
        assert self._apply(p) is True
        assert not p.exists()

    def test_apply_idempotent(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('notify = ["/x/arize-harness", "hook", "codex", "notify"]\n')
        self._apply(p)
        first = p.read_text()
        self._apply(p)
        assert p.read_text() == first
        assert "notify" not in codex_toml._toml_load_strict(p)

    def test_apply_replaces_another_arize_harness(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('notify = ["/old/arize-harness", "hook", "codex", "notify"]\n')
        self._apply(p)
        assert "notify" not in codex_toml._toml_load_strict(p)

    def test_apply_replaces_the_old_venv_command(self, fake_home):
        p = fake_home / ".codex" / "config.toml"
        p.parent.mkdir(parents=True)
        p.write_text(f'notify = ["{_expected_notify_cmd(fake_home)}"]\n')
        self._apply(p)
        assert "notify" not in codex_toml._toml_load_strict(p)

    def test_apply_preserves_old_command_argument_in_foreign_notify(self, fake_home):
        p = fake_home / ".codex" / "config.toml"
        p.parent.mkdir(parents=True)
        p.write_text(f'notify = ["/usr/bin/other-hook", "{_expected_notify_cmd(fake_home)}"]\n')
        before = p.read_bytes()
        assert self._apply(p) is True
        assert p.read_bytes() == before

    def test_apply_leaves_a_users_notify_alone(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('notify = ["/usr/bin/other-hook"]\n')
        before = p.read_text()
        assert self._apply(p) is True
        assert p.read_text() == before

    def test_apply_preserves_unrelated_sections(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('[model]\nname = "gpt-4"\n')
        self._apply(p)
        data = codex_toml._toml_load_strict(p)
        assert data["model"]["name"] == "gpt-4"
        assert "notify" not in data

    def test_apply_removes_our_old_hook_entries_and_keeps_others(self, tmp_path, old_hook):
        """apply drops our legacy ``[[hooks.<Event>]]`` entries and keeps the user's."""
        p = tmp_path / "config.toml"
        p.write_text(
            f"[[hooks.PreToolUse]]\nhooks = [{{ type = 'command', command = '{old_hook('tool')}' }}]\n"
            "[[hooks.PreToolUse]]\nhooks = [{ type = 'command', command = '/usr/local/bin/their-hook' }]\n"
        )
        self._apply(p)
        data = codex_toml._toml_load_strict(p)
        assert "notify" not in data
        assert _hook_commands(data, "PreToolUse") == ["/usr/local/bin/their-hook"]

    def test_apply_with_a_users_notify_still_removes_our_old_hook_entries(self, tmp_path, old_hook):
        p = tmp_path / "config.toml"
        p.write_text(
            'notify = ["/usr/bin/other-hook"]\n'
            f"[[hooks.Stop]]\nhooks = [{{ type = 'command', command = '{old_hook('stop')}' }}]\n"
        )
        assert self._apply(p) is True
        data = codex_toml._toml_load_strict(p)
        assert data == {"notify": ["/usr/bin/other-hook"]}

    def test_old_install_retires_owned_notify_and_legacy_hooks(self, fake_home):
        """Lifecycle registration replaces owned TOML callbacks, not foreign callbacks."""
        venv_bin = fake_home / ".arize" / "harness" / "venv" / "bin"
        p = fake_home / ".codex" / "config.toml"
        p.parent.mkdir(parents=True)
        p.write_text(
            'model = "gpt-5"\n'
            f'notify = ["{venv_bin / "arize-hook-codex-notify"}"]\n'
            f"[[hooks.SessionStart]]\nhooks = [{{ type = 'command', command = '{venv_bin / 'arize-hook-codex-session'}' }}]\n"
            f"[[hooks.PreToolUse]]\nhooks = [{{ type = 'command', command = '{venv_bin / 'arize-hook-codex-tool'}' }}]\n"
            f"[[hooks.Stop]]\nhooks = [{{ type = 'command', command = '{venv_bin / 'arize-hook-codex-stop'}' }}]\n"
        )
        self._apply(p)
        first = p.read_text()
        assert codex_toml._toml_load_strict(p) == {"model": "gpt-5"}
        self._apply(p)
        assert p.read_text() == first

    def test_apply_dry_run_no_write(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ARIZE_DRY_RUN", "true")
        p = tmp_path / "config.toml"
        self._apply(p)
        assert not p.exists()

    def test_remove_only_our_notify(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('model = "m"\nnotify = ["/x/arize-harness", "hook", "codex", "notify"]\n')
        codex_install._codex_toml_remove(p)
        remaining = codex_toml._toml_load_strict(p)
        assert remaining == {"model": "m"}

    def test_remove_leaves_a_users_notify(self, tmp_path):
        p = tmp_path / "config.toml"
        p.write_text('notify = ["/usr/bin/other"]\n')
        codex_install._codex_toml_remove(p)
        assert codex_toml._toml_load_strict(p)["notify"] == ["/usr/bin/other"]

    def test_remove_strips_legacy_hook_entries(self, tmp_path, old_hook):
        """remove strips both our notify entry and any leftover arize-managed hooks."""
        p = tmp_path / "config.toml"
        p.write_text(
            'notify = ["/x/arize-harness", "hook", "codex", "notify"]\n'
            "[[hooks.PreToolUse]]\n"
            f"hooks = [{{ type = 'command', command = '{old_hook('tool')}' }}]\n"
            "[[hooks.SessionStart]]\n"
            f"hooks = [{{ type = 'command', command = '{old_hook('session')}' }}]\n"
        )
        codex_install._codex_toml_remove(p)
        remaining = codex_toml._toml_load_strict(p)
        assert "notify" not in remaining
        assert "hooks" not in remaining

    def test_remove_nonexistent_file_is_noop(self, tmp_path):
        p = tmp_path / "nonexistent.toml"
        codex_install._codex_toml_remove(p)
        assert not p.exists()

    def test_remove_dry_run_no_write(self, tmp_path, monkeypatch):
        p = tmp_path / "config.toml"
        p.write_text('notify = ["/x/arize-harness", "hook", "codex", "notify"]\n')
        original = p.read_text()
        monkeypatch.setenv("ARIZE_DRY_RUN", "true")
        codex_install._codex_toml_remove(p)
        assert p.read_text() == original


# ---------------------------------------------------------------------------
# TOML edge case tests
# ---------------------------------------------------------------------------


class TestTomlEdgeCases:
    """Edge cases for TOML parser/writer."""

    def test_boolean_roundtrip(self, tmp_path):
        p = tmp_path / "test.toml"
        codex_toml._toml_write({"flag": True, "other": False}, p)
        data = codex_toml._toml_load_strict(p)
        assert data["flag"] is True
        assert data["other"] is False

    def test_integer_roundtrip(self, tmp_path):
        p = tmp_path / "test.toml"
        codex_toml._toml_write({"port": 4318}, p)
        data = codex_toml._toml_load_strict(p)
        assert data["port"] == 4318

    def test_empty_array(self, tmp_path):
        p = tmp_path / "test.toml"
        codex_toml._toml_write({"notify": []}, p)
        text = p.read_text()
        assert "notify = []" in text
        data = codex_toml._toml_load_strict(p)
        assert data["notify"] == []


# ---------------------------------------------------------------------------
# Write env file tests
# ---------------------------------------------------------------------------


class TestWriteEnvFile:
    """Tests for _write_env_file (settings/codex.json)."""

    def test_permissions(self):
        codex_install._write_env_file()
        assert oct(trace_settings_path("codex").stat().st_mode & 0o777) == "0o600"

    def test_without_user_id(self):
        codex_install._write_env_file()
        assert _harness_env() == {"ARIZE_TRACE_ENABLED": "true"}

    def test_with_user_id(self):
        codex_install._write_env_file(user_id="alice")
        assert _harness_env() == {"ARIZE_TRACE_ENABLED": "true", "ARIZE_USER_ID": "alice"}

    def test_without_user_id_drops_old_one(self):
        codex_install._write_env_file(user_id="alice")
        codex_install._write_env_file()
        assert _harness_env() == {"ARIZE_TRACE_ENABLED": "true"}

    def test_dry_run(self, monkeypatch):
        monkeypatch.setenv("ARIZE_DRY_RUN", "true")
        codex_install._write_env_file()
        assert not trace_settings_path("codex").exists()


# ---------------------------------------------------------------------------
# CLI dispatch tests
# ---------------------------------------------------------------------------


class TestCLIDispatch:
    """Tests for cli_main() dispatch logic."""

    def test_cli_install(self, fake_home, mock_prompts):
        with patch.object(codex_install, "install") as m:
            codex_install.cli_main(["install.py", "install"])
            m.assert_called_once_with(with_skills=False)

    def test_cli_install_with_skills(self, fake_home, mock_prompts):
        with patch.object(codex_install, "install") as m:
            codex_install.cli_main(["install.py", "install", "--with-skills"])
            m.assert_called_once_with(with_skills=True)

    def test_cli_uninstall(self, fake_home):
        with patch.object(codex_install, "uninstall") as m:
            codex_install.cli_main(["install.py", "uninstall"])
            m.assert_called_once()

    def test_cli_invalid_action_exits(self):
        with pytest.raises(SystemExit) as exc_info:
            codex_install.cli_main(["install.py", "bogus"])
        assert exc_info.value.code == 1

    def test_cli_no_args_exits(self):
        with pytest.raises(SystemExit) as exc_info:
            codex_install.cli_main(["install.py"])
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# TOML quoting tests
# ---------------------------------------------------------------------------


class TestTomlQuoting:
    """Tests for quote-aware TOML key encoding and path splitting."""

    def test_unkey_roundtrips_through_key(self):
        inputs = [
            "plain",
            "with.dot",
            "with@at",
            "with/slash",
            'with"quote',
            "with\\backslash",
            "@scope/server",
        ]
        for s in inputs:
            assert codex_toml._toml_unkey(codex_toml._toml_key(s)) == s, f"roundtrip failed for {s!r}"

    def test_split_key_path_respects_quotes(self):
        cases = [
            ("a.b.c", ["a", "b", "c"]),
            ('mcp_servers."@scope/server"', ["mcp_servers", "@scope/server"]),
            ('plugins."browser-use@openai-bundled"', ["plugins", "browser-use@openai-bundled"]),
            ('mcp_servers."a.b.c"', ["mcp_servers", "a.b.c"]),
            ('  outer . "inner.path"  ', ["outer", "inner.path"]),
        ]
        for path, expected in cases:
            assert codex_toml._toml_split_key_path(path) == expected, f"split failed for {path!r}"

    def test_split_key_path_leading_and_trailing_dots(self):
        assert codex_toml._toml_split_key_path("a.") == ["a", ""]
        assert codex_toml._toml_split_key_path(".b") == ["", "b"]
        assert codex_toml._toml_split_key_path(".") == ["", ""]

    def test_split_key_path_empty_string(self):
        assert codex_toml._toml_split_key_path("") == [""]

    def test_split_key_path_single_bare_key(self):
        assert codex_toml._toml_split_key_path("server") == ["server"]

    def test_split_key_path_single_quoted_key(self):
        assert codex_toml._toml_split_key_path('"@scope/server"') == ["@scope/server"]

    def test_unkey_roundtrip_backslash_and_quote(self):
        s = 'back\\and"quote'
        assert codex_toml._toml_unkey(codex_toml._toml_key(s)) == s

    def test_unkey_bare_key_passthrough(self):
        assert codex_toml._toml_unkey("simple-key_0") == "simple-key_0"

    def test_toml_key_idempotent_for_bare_keys(self):
        for bare in ["simple", "with-dash", "with_under", "CamelCase", "num123"]:
            assert codex_toml._toml_key(bare) == bare

    def test_toml_key_quotes_special_chars(self):
        assert codex_toml._toml_key("a.b") == '"a.b"'
        assert codex_toml._toml_key("@scope") == '"@scope"'
        assert codex_toml._toml_key("a/b") == '"a/b"'

    def test_written_toml_valid_for_strict_parser(self, tmp_path):
        tomllib = pytest.importorskip("tomllib")

        data = {
            "mcp_servers": {
                "@anthropic/server": {"command": "run", "args": ["--flag"]},
                "normal-server": {"command": "exec"},
            },
            "projects": {
                "/Users/someone/proj": {"enabled": True},
            },
        }
        p = tmp_path / "out.toml"
        codex_toml._toml_write(data, p)
        text = p.read_text()
        parsed = tomllib.loads(text)
        assert parsed == data


class TestLifecycleInstallation:
    EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "Interrupt", "SessionEnd")

    def test_installs_lifecycle_with_foreign_notify_unchanged(self, fake_home, mock_prompts):
        home = fake_home / ".codex"
        home.mkdir()
        notify = ["computer-use", "--token", "private-placeholder", "/x/arize-harness", "hook", "codex", "notify"]
        codex_toml._toml_write({"notify": notify, "model": "custom"}, home / "config.toml")
        before = (home / "config.toml").read_bytes()
        codex_install.install()
        assert (home / "config.toml").read_bytes() == before
        hooks = json.loads((home / "hooks.json").read_text())["hooks"]
        from core.setup import command_words

        for event in self.EVENTS:
            commands = _hook_commands({"hooks": hooks}, event)
            assert len(commands) == 1
            assert command_words(commands[0])[1:] == [
                "hook",
                "codex",
                "".join(("-" + c.lower()) if c.isupper() else c for c in event).lstrip("-"),
            ]
        codex_install.uninstall()
        assert (home / "config.toml").read_bytes() == before

    def test_upgrade_removes_only_owned_notify(self, fake_home, mock_prompts):
        home = fake_home / ".codex"
        home.mkdir()
        codex_toml._toml_write({"notify": _expected_notify_argv(), "model": "custom"}, home / "config.toml")
        codex_install.install()
        assert codex_toml._toml_load_strict(home / "config.toml") == {"model": "custom"}
        assert (home / "hooks.json").is_file()

    @pytest.mark.parametrize("bad", ["{", "[]", '{"hooks": []}', '{"hooks": {"Stop": {}}}'])
    def test_malformed_hooks_preflight_has_no_config_writes(self, fake_home, mock_prompts, bad):
        home = fake_home / ".codex"
        home.mkdir()
        (home / "hooks.json").write_text(bad)
        (home / "config.toml").write_text('notify = ["computer-use"]\n')
        before = (home / "config.toml").read_bytes()
        with patch.object(codex_install, "cleanup_legacy_install") as cleanup:
            with pytest.raises(ValueError, match="hooks"):
                codex_install.install()
        cleanup.assert_not_called()
        assert (home / "config.toml").read_bytes() == before
        assert (home / "hooks.json").read_text() == bad
        assert not codex_install.CONFIG_FILE.exists()
        assert not trace_settings_path("codex").exists()

    @pytest.mark.parametrize(
        "bad",
        [
            '{"hooks": {}, "hooks": {"Stop": []}}',
            '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "x", "timeout": "bad"}]}]}}',
        ],
    )
    def test_rejects_invalid_schema_and_duplicate_keys(self, fake_home, mock_prompts, bad):
        home = fake_home / ".codex"
        home.mkdir()
        (home / "hooks.json").write_text(bad)
        with pytest.raises(ValueError, match="hooks"):
            codex_install.install()
        assert not codex_install.CONFIG_FILE.exists()
        assert (home / "hooks.json").read_text() == bad

    def test_preserves_user_modified_legacy_commands(self, fake_home, mock_prompts):
        home = fake_home / ".codex"
        home.mkdir()
        value = {
            "notify": ["/x/arize-harness", "hook", "codex", "notify", "--user-option"],
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "/x/arize-harness hook codex stop --user-option"}]}]
            },
        }
        codex_toml._toml_write(value, home / "config.toml")
        before = (home / "config.toml").read_bytes()
        codex_install.install()
        assert (home / "config.toml").read_bytes() == before
        codex_install.uninstall()
        assert (home / "config.toml").read_bytes() == before

    @pytest.mark.parametrize("failure", ["hooks", "toml", "late"])
    def test_failed_upgrade_restores_working_registration(self, fake_home, mock_prompts, monkeypatch, failure):
        home = fake_home / ".codex"
        home.mkdir()
        codex_toml._toml_write({"notify": _expected_notify_argv(), "model": "custom"}, home / "config.toml")
        codex_install.CONFIG_FILE.write_text(
            json.dumps(
                {
                    "unrelated": True,
                    "harnesses": {
                        "codex": {"target": "phoenix", "endpoint": "http://old", "api_key": "", "project_name": "old"}
                    },
                }
            )
        )
        settings = trace_settings_path("codex")
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text('{"env": {"ARIZE_TRACE_ENABLED": "false"}, "unrelated": 1}')
        paths = [home / "config.toml", home / "hooks.json", codex_install.CONFIG_FILE, settings]
        before = {p: p.read_bytes() if p.exists() else None for p in paths}
        if failure == "hooks":
            real_write = codex_install._atomic_write

            def fail_hooks(path, *args):
                if path.name == "hooks.json":
                    raise OSError("injected hook replacement failure")
                return real_write(path, *args)

            monkeypatch.setattr(codex_install, "_atomic_write", fail_hooks)
        elif failure == "toml":

            def fail_toml(data, path):
                path.write_text("partial")
                raise OSError("injected TOML replacement failure")

            monkeypatch.setattr(codex_install, "_toml_write", fail_toml)
        else:

            def fail_cleanup(path):
                raise OSError("injected late failure")

            monkeypatch.setattr(codex_install, "cleanup_legacy_install", fail_cleanup)
        with pytest.raises(OSError, match="injected"):
            codex_install.install()
        assert {p: p.read_bytes() if p.exists() else None for p in paths} == before

    def test_mixed_groups_and_changed_managed_entries(self, fake_home, mock_prompts):
        from core.setup.runner import hook_command

        home = fake_home / ".codex"
        home.mkdir()
        ours = {"type": "command", "command": hook_command("codex", "stop")}
        changed = {**ours, "timeout": 7}
        user = {"type": "command", "command": "computer-use --observe"}
        original = {
            "custom": True,
            "hooks": {
                "Stop": [{"matcher": "custom", "hooks": [ours, user]}, {"hooks": [changed]}],
                "FutureEvent": [{"hooks": [user]}],
            },
        }
        (home / "hooks.json").write_text(json.dumps(original))
        codex_install.install()
        codex_install.uninstall()
        assert json.loads((home / "hooks.json").read_text()) == {
            **original,
            "hooks": {
                "Stop": [{"matcher": "custom", "hooks": [user]}, {"hooks": [changed]}],
                "FutureEvent": [{"hooks": [user]}],
            },
        }

    @pytest.mark.parametrize(
        ("operations", "final_operation"),
        [
            pytest.param(["install"] * 4, None, id="all-install"),
            pytest.param(["uninstall"] * 4, None, id="all-uninstall"),
            pytest.param(["install", "uninstall"] * 3, "install", id="mixed-final-install"),
            pytest.param(["install", "uninstall"] * 3, "uninstall", id="mixed-final-uninstall"),
        ],
    )
    def test_concurrent_operations_preserve_registration_and_user_entries(
        self, fake_home, mock_prompts, operations, final_operation
    ):
        import multiprocessing

        from core.setup.runner import hook_command

        if "fork" not in multiprocessing.get_all_start_methods():
            pytest.skip("fork-based fixture isolation requires POSIX")
        home = fake_home / ".codex"
        home.mkdir()
        (home / "config.toml").write_text('notify = ["computer-use", "--user-arg"]\n')
        user = {"type": "command", "command": "echo user-hook"}
        user_hooks = {
            "Stop": [{"hooks": [user]}],
            "FutureEvent": [{"matcher": "custom", "hooks": [user]}],
        }
        (home / "hooks.json").write_text(json.dumps({"custom": True, "hooks": user_hooks}))
        cursor = {"target": "phoenix", "endpoint": "http://keep", "project_name": "keep"}
        codex_install.CONFIG_FILE.write_text(json.dumps({"unrelated": True, "harnesses": {"cursor": cursor}}))

        def assert_registration(installed):
            config = json.loads(codex_install.CONFIG_FILE.read_text())
            assert config["unrelated"] is True
            assert config["harnesses"]["cursor"] == cursor
            expected_hooks = {event: list(groups) for event, groups in user_hooks.items()}
            if installed:
                codex = config["harnesses"]["codex"]
                assert codex["target"] == "phoenix"
                assert codex["endpoint"] == "http://localhost:6006"
                assert codex["project_name"] == "codex"
                cli_events = ("session-start", "user-prompt-submit", "stop", "interrupt", "session-end")
                for event, cli_event in zip(self.EVENTS, cli_events, strict=True):
                    expected_hooks.setdefault(event, []).append(
                        {"hooks": [{"type": "command", "command": hook_command("codex", cli_event)}]}
                    )
            else:
                assert "codex" not in config["harnesses"]
            assert json.loads((home / "hooks.json").read_text()) == {"custom": True, "hooks": expected_hooks}
            assert codex_toml._toml_load_strict(home / "config.toml")["notify"] == ["computer-use", "--user-arg"]

        if operations == ["uninstall"] * len(operations):
            codex_install.install()
            assert_registration(True)
        context = multiprocessing.get_context("fork")
        processes = [context.Process(target=getattr(codex_install, op)) for op in operations]
        for process in processes:
            process.start()
        for process in processes:
            process.join(20)
            if process.is_alive():
                process.terminate()
                process.join(5)
            assert process.exitcode == 0
        if final_operation is not None:
            getattr(codex_install, final_operation)()
        assert_registration((final_operation or operations[0]) == "install")

    def test_uninstall_keeps_legacy_state_and_lock_inodes(self, fake_home, mock_prompts):
        codex_install.install()
        state = fake_home / ".arize/harness/state/codex/lifecycle"
        state.mkdir(parents=True, exist_ok=True)
        legacy_state = state / "pending.json"
        legacy_state.write_text('{"pending": true}')
        lock = state / "worker.lock"
        lock.touch()
        inode = lock.stat().st_ino
        codex_install.uninstall()
        assert legacy_state.read_text() == '{"pending": true}'
        assert lock.stat().st_ino == inode

    def test_failed_setup_rollback_preserves_concurrent_other_harness(self, fake_home, mock_prompts, monkeypatch):
        original = {"harnesses": {"codex": {"target": "phoenix", "endpoint": "http://old", "project_name": "old"}}}
        codex_install.CONFIG_FILE.write_text(json.dumps(original))

        def external_write_then_fail(path):
            config = json.loads(codex_install.CONFIG_FILE.read_text())
            config["harnesses"]["claude-code"] = {"target": "phoenix", "project_name": "concurrent"}
            config["unrelated"] = "concurrent-value"
            codex_install.CONFIG_FILE.write_text(json.dumps(config))
            raise OSError("injected after concurrent writer")

        monkeypatch.setattr(codex_install, "cleanup_legacy_install", external_write_then_fail)
        with pytest.raises(OSError, match="injected"):
            codex_install.install()
        config = json.loads(codex_install.CONFIG_FILE.read_text())
        assert config["harnesses"]["codex"] == original["harnesses"]["codex"]
        assert config["harnesses"]["claude-code"]["project_name"] == "concurrent"
        assert config["unrelated"] == "concurrent-value"

    @pytest.mark.parametrize("existing_config", [False, True])
    @pytest.mark.parametrize("foreign_write_before_checkpoint", [False, True])
    def test_failed_setup_preserves_foreign_changes_in_checkpoint(
        self, fake_home, mock_prompts, monkeypatch, existing_config, foreign_write_before_checkpoint
    ):
        original = {"harnesses": {"codex": {"target": "phoenix", "endpoint": "http://old", "project_name": "old"}}}
        if existing_config:
            codex_install.CONFIG_FILE.write_text(json.dumps(original))
            codex_install.CONFIG_FILE.chmod(0o640)

        def foreign_write():
            config = json.loads(codex_install.CONFIG_FILE.read_text()) if codex_install.CONFIG_FILE.exists() else {}
            config.setdefault("harnesses", {})["claude-code"] = {"target": "phoenix", "project_name": "concurrent"}
            config["unrelated"] = {"preserve": ["foreign", 42]}
            codex_install.CONFIG_FILE.write_text(json.dumps(config))

        ensure_shared_runtime = codex_install.ensure_shared_runtime

        def runtime_then_foreign_write():
            ensure_shared_runtime()
            foreign_write()

        def fail_skills(harness):
            if not foreign_write_before_checkpoint:
                foreign_write()
            raise OSError("injected skill installation failure")

        if foreign_write_before_checkpoint:
            monkeypatch.setattr(codex_install, "ensure_shared_runtime", runtime_then_foreign_write)
        monkeypatch.setattr(codex_install, "install_skills", fail_skills)
        with pytest.raises(OSError, match="injected skill installation failure"):
            codex_install.install(with_skills=True)

        config = json.loads(codex_install.CONFIG_FILE.read_text())
        assert config["harnesses"]["claude-code"] == {"target": "phoenix", "project_name": "concurrent"}
        assert config["unrelated"] == {"preserve": ["foreign", 42]}
        if existing_config:
            assert config["harnesses"]["codex"] == original["harnesses"]["codex"]
            assert codex_install.CONFIG_FILE.stat().st_mode & 0o777 == 0o640
        else:
            assert "codex" not in config["harnesses"]

    def test_modified_legacy_hook_metadata_is_preserved(self, fake_home, mock_prompts):
        home = fake_home / ".codex"
        home.mkdir()
        value = {
            "hooks": {
                "Stop": [
                    {
                        "matcher": "custom",
                        "hooks": [
                            {"type": "command", "command": "/x/arize-harness hook codex stop", "timeout": 7},
                            {"type": "command", "command": "echo user"},
                        ],
                    }
                ]
            }
        }
        codex_toml._toml_write(value, home / "config.toml")
        before = (home / "config.toml").read_bytes()
        codex_install.install()
        codex_install.uninstall()
        assert (home / "config.toml").read_bytes() == before

    def test_installation_boundary_and_failed_reinstall(self, fake_home, mock_prompts, monkeypatch):
        from tracing.codex.hooks import lifecycle

        codex_install.install()
        root = lifecycle._state_root()
        assert json.loads((root / "control.json").read_text())["installation_enabled"] is True
        codex_install.uninstall()
        assert json.loads((root / "control.json").read_text())["installation_enabled"] is False

        def fail(path):
            raise OSError("injected failed reinstall")

        monkeypatch.setattr(codex_install, "cleanup_legacy_install", fail)
        with pytest.raises(OSError, match="injected"):
            codex_install.install()
        assert json.loads((root / "control.json").read_text())["installation_enabled"] is False

    def test_failed_uninstall_restores_installation_boundary(self, fake_home, mock_prompts, monkeypatch):
        from tracing.codex.hooks import lifecycle

        codex_install.install()

        def fail(checkpoint):
            assert json.loads((lifecycle._state_root() / "control.json").read_text())["installation_enabled"] is False
            raise OSError("injected failed uninstall")

        monkeypatch.setattr(codex_install, "_uninstall", fail)
        with pytest.raises(OSError, match="injected"):
            codex_install.uninstall()
        assert json.loads((lifecycle._state_root() / "control.json").read_text())["installation_enabled"] is True
