"""Report complete Codex lifecycle registration separately from runtime trust."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.setup import status

EVENTS = {
    "SessionStart": "session-start",
    "UserPromptSubmit": "user-prompt-submit",
    "Stop": "stop",
    "Interrupt": "interrupt",
    "SessionEnd": "session-end",
}


@pytest.fixture
def registration(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    binary = tmp_path / "arize-harness"
    binary.touch()
    monkeypatch.setattr(status, "_registration_paths", lambda harness: [home])
    return home, binary


def write_hooks(home: Path, binary: Path, events=EVENTS):
    hooks = {
        event: [{"hooks": [{"type": "command", "command": f"'{binary}' hook codex {EVENTS[event]}"}]}]
        for event in events
    }
    path = home / "hooks.json"
    path.write_text(json.dumps({"hooks": hooks}))
    return path


def test_partial_lifecycle_registration_is_not_reported_ready(registration):
    home, binary = registration
    path = write_hooks(home, binary, ["Stop"])
    assert status._registration_state("codex") == (False, str(path), None)


def test_all_lifecycle_commands_must_be_available(registration):
    home, binary = registration
    path = write_hooks(home, binary)
    assert status._registration_state("codex") == (True, str(path), None)
    binary.unlink()
    assert status._registration_state("codex") == (False, str(path), str(binary))


def test_wrong_event_command_is_not_registration(registration):
    home, binary = registration
    path = write_hooks(home, binary)
    data = json.loads(path.read_text())
    data["hooks"]["Stop"][0]["hooks"][0]["command"] = f"'{binary}' hook codex notify"
    path.write_text(json.dumps(data))
    assert status._registration_state("codex") == (False, str(path), None)


def test_malformed_lifecycle_registration_does_not_use_legacy_notify(registration):
    home, binary = registration
    path = home / "hooks.json"
    path.write_text("{")
    (home / "config.toml").write_text(f'notify = ["{binary}", "hook", "codex", "notify"]\n')
    assert status._registration_state("codex") == (False, str(path), None)


@pytest.mark.parametrize("lifecycle", [True, False])
def test_configured_registration_reports_hook_trust_only_for_lifecycle(registration, monkeypatch, lifecycle):
    home, binary = registration
    if lifecycle:
        write_hooks(home, binary)
    else:
        (home / "config.toml").write_text(f'notify = ["{binary}", "hook", "codex", "notify"]\n')
    config = home / "arize-config.json"
    monkeypatch.setattr(status._config, "effective_config_path", lambda: config)
    monkeypatch.setattr(status._config, "SYSTEM_CONFIG_FILE", home / "absent-system.json")
    monkeypatch.setattr(status, "load_config", lambda path: {"harnesses": {"codex": {"target": "phoenix"}}})
    monkeypatch.setattr(
        status, "resolve_trace", lambda *args, **kwargs: {"enabled": True, "source": "default", "path": ""}
    )
    item = status.collect_status()["harnesses"][0]
    assert item["registered"] is True
    if lifecycle:
        assert item["activation"] == {"state": "unverified", "reason": "codex-hook-trust"}
    else:
        assert "activation" not in item


@pytest.mark.parametrize("invalid", ["argv-command", "negative-timeout", "null-matcher"])
def test_invalid_codex_schema_is_not_registered(registration, invalid):
    home, binary = registration
    path = write_hooks(home, binary)
    data = json.loads(path.read_text())
    rule = data["hooks"]["Stop"][0]
    hook = rule["hooks"][0]
    if invalid == "argv-command":
        hook["command"] = [str(binary), "hook", "codex", "stop"]
    elif invalid == "negative-timeout":
        hook["timeout"] = -1
    else:
        rule["matcher"] = None
    path.write_text(json.dumps(data))
    assert status._registration_state("codex") == (False, str(path), None)
