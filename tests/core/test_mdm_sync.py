"""Exercise unattended user setup against managed policy in isolated homes."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from tests.core.test_cli_commands import POSIX_ONLY, _cli, _env, _home, _run, creds_env
from tests.core.test_system_config import _CLI, _write

pytestmark = POSIX_ONLY


def sync(home, system, *, inject="", args=()):
    code = _CLI.replace("from core import cli", inject + "\nfrom core import cli")
    return _run(
        home, [sys.executable, "-c", code, str(system), "dev", "setup", "--scope", "system", "--sync", "-y", *args]
    )


@pytest.fixture
def deployment(tmp_path):
    home = _home(tmp_path)
    system = tmp_path / "system" / "config.json"
    policy = {
        "target": "arize",
        "api_key": "managed-secret",
        "space_id": "managed-space",
        "user_id": "employee@example.com",
        "harnesses": {"claude-code": {}, "cursor": {}},
    }
    _write(system, policy)
    return home, system, policy


def state(home):
    return json.loads((home / ".arize/harness/state/mdm.json").read_text())


@pytest.fixture
def legacy_deployment(deployment):
    home, system, policy = deployment
    policy["harnesses"] = {"cursor": {}}
    _write(system, policy)
    runtime = home / ".arize/harness"
    plugin = runtime / "tracing/claude_code"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text("{}")
    executable = runtime / "venv/bin/arize-hook-claude-stop"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 0\n")
    settings = {
        "plugins": [{"type": "local", "path": str(plugin)}],
        "hooks": {
            "Stop": [
                {"hooks": [{"type": "command", "command": str(executable)}]},
                {"hooks": [{"type": "command", "command": "echo unrelated"}]},
            ]
        },
        "unrelated": "keep",
    }
    _write(home / ".claude/settings.json", settings)
    yaml = runtime / "config.yaml"
    yaml.write_text(
        "user_id: personal@example.com\n"
        "harnesses:\n"
        "  claude-code:\n"
        "    target: phoenix\n"
        "    endpoint: http://personal\n"
        "    project_name: personal-claude\n"
        "logging:\n"
        "  prompts: false\n"
    )
    assert not (runtime / "manifest.json").exists()
    return home, system, yaml, plugin, executable


@pytest.mark.parametrize("direct", [False, True])
def test_codex_policy_update_is_checked_before_any_personal_mutation(legacy_deployment, direct):
    home, system, _, _, _ = legacy_deployment
    # The first policy has no Codex. Replace it when synchronize admits its snapshot.
    (home / ".test-clients/codex").write_text("#!/bin/sh\necho 'codex-cli 0.167.0'\n")
    before = {str(p.relative_to(home)): p.read_bytes() for p in home.rglob("*") if p.is_file()}
    inject = """
import json
from core import setup
original_synchronize = managed.synchronize
def changed_policy(install):
    policy_path = Path(sys.argv[1])
    policy = json.loads(policy_path.read_text())
    policy["harnesses"] = {"codex": {}}
    policy_path.write_text(json.dumps(policy))
    return original_synchronize(install)
managed.synchronize = changed_policy
"""
    if direct:
        inject += "\nsetup.set_config_scope('system')\nraise SystemExit(managed.synchronize(lambda name: True))\n"
    result = sync(home, system, inject=inject)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Upgrade Codex" in result.stderr
    assert before == {str(p.relative_to(home)): p.read_bytes() for p in home.rglob("*") if p.is_file()}


def test_managed_setup_migrates_personal_yaml_once(legacy_deployment):
    home, system, yaml, _, executable = legacy_deployment
    original = yaml.read_bytes()
    result = sync(home, system)
    assert result.returncode == 0, result.stdout + result.stderr
    personal = yaml.with_suffix(".json")
    expected = {
        "user_id": "personal@example.com",
        "harnesses": {
            "claude-code": {
                "target": "phoenix",
                "endpoint": "http://personal",
                "project_name": "personal-claude",
            }
        },
        "logging": {"prompts": False},
    }
    assert json.loads(personal.read_text()) == expected
    assert not yaml.exists()
    backup = yaml.with_name("config.yaml.bak")
    assert backup.read_bytes() == original
    assert personal.stat().st_mode & 0o777 == 0o600
    assert state(home)["harnesses"] == {"cursor": "ready"}
    assert str(executable) in (home / ".claude/settings.json").read_text()
    before = personal.read_bytes()
    assert sync(home, system).returncode == 0
    assert personal.read_bytes() == before
    assert backup.read_bytes() == original


def test_managed_setup_without_sync_also_migrates_yaml(legacy_deployment):
    home, system, yaml, _, _ = legacy_deployment
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "setup", "cursor", "-y"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert yaml.with_suffix(".json").exists()
    assert yaml.with_name("config.yaml.bak").exists()


@pytest.mark.parametrize("first_sync", [False, True])
def test_full_uninstall_migrates_legacy_inventory_and_cleans_old_hooks(legacy_deployment, first_sync):
    home, system, yaml, plugin, executable = legacy_deployment
    original = yaml.read_bytes()
    if first_sync:
        assert sync(home, system).returncode == 0
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "uninstall", "--all", "--scope", "system"])
    assert result.returncode == 0, result.stdout + result.stderr
    personal = json.loads(yaml.with_suffix(".json").read_text())
    assert list(personal["harnesses"]) == ["claude-code"]
    assert personal["user_id"] == "personal@example.com"
    assert yaml.with_name("config.yaml.bak").read_bytes() == original
    settings = (home / ".claude/settings.json").read_text()
    assert str(plugin) not in settings
    assert str(executable) not in settings
    assert "echo unrelated" in settings
    assert not plugin.exists()
    assert not executable.exists()


@pytest.mark.parametrize("failure", ["read", "parse", "write"])
def test_failed_migration_keeps_runtime_until_uninstall_retry(legacy_deployment, failure):
    home, system, yaml, plugin, executable = legacy_deployment
    original = yaml.read_bytes()
    if failure == "parse":
        yaml.write_text("harnesses: [claude-code]\n")
        inject = ""
    else:
        inject = f"""
import builtins
import core.config as config
original_open = builtins.open
def open_config(path, *args, **kwargs):
    if str(path) == str(config.CONFIG_FILE_YAML): raise PermissionError("injected legacy read failure")
    return original_open(path, *args, **kwargs)
def save_config(*args, **kwargs):
    raise OSError("injected legacy write failure")
config.{'open = open_config' if failure == 'read' else 'save_config = save_config'}
"""
    code = _CLI.replace("from core import cli", inject + "\nfrom core import cli")
    result = _run(home, [sys.executable, "-c", code, str(system), "dev", "uninstall", "--all", "--scope", "system"])
    assert result.returncode == 1, result.stdout + result.stderr
    assert plugin.exists() and executable.exists()
    assert not yaml.with_suffix(".json").exists()
    assert yaml.exists()
    # Personal conversion failure must not block managed tracing.
    result = sync(home, system, inject=inject)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not yaml.with_suffix(".json").exists()
    assert state(home)["harnesses"] == {"cursor": "ready"}
    yaml.write_bytes(original)
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "uninstall", "--all", "--scope", "system"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert not executable.exists()


def test_managed_migration_preserves_existing_json(legacy_deployment):
    home, system, yaml, _, _ = legacy_deployment
    personal = yaml.with_suffix(".json")
    personal.write_text('{ "user_id": "json-wins" }\n')
    original = yaml.read_bytes()
    result = sync(home, system)
    assert result.returncode == 0, result.stdout + result.stderr
    assert personal.read_text() == '{ "user_id": "json-wins" }\n'
    assert yaml.read_bytes() == original


def test_managed_dry_run_leaves_legacy_config_unchanged(legacy_deployment):
    home, system, yaml, _, _ = legacy_deployment
    original = yaml.read_bytes()
    result = sync(home, system, inject='os.environ["ARIZE_DRY_RUN"] = "true"')
    assert result.returncode == 0, result.stdout + result.stderr
    assert yaml.read_bytes() == original
    assert not yaml.with_suffix(".json").exists()
    assert not yaml.with_name("config.yaml.bak").exists()


def test_sync_registers_every_desired_harness_and_preserves_personal_config(deployment):
    home, system, _ = deployment
    personal = home / ".arize/harness/config.json"
    _write(personal, {"target": "phoenix", "endpoint": "http://personal", "user_id": "mine"})
    before = personal.read_bytes()
    result = sync(home, system)
    assert result.returncode == 0, result.stdout + result.stderr
    for path in (home / ".claude/settings.json", home / ".cursor/hooks.json"):
        assert "arize-harness" in path.read_text()
    assert personal.read_bytes() == before
    assert state(home)["harnesses"] == {"claude-code": "ready", "cursor": "ready"}
    assert "managed-secret" not in json.dumps(state(home))
    assert os.stat(home / ".arize/harness/state/mdm.json").st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "harness", ["claude-code", "codex", "cursor", "gemini", "antigravity", "opencode", "omp", "kiro", "devin"]
)
def test_malformed_personal_config_does_not_block_managed_harnesses(deployment, harness):
    home, system, policy = deployment
    policy["harnesses"] = {harness: {}}
    _write(system, policy)
    personal = home / ".arize/harness/config.json"
    personal.parent.mkdir(parents=True)
    personal.write_text("invalid personal JSON")
    result = sync(home, system)
    assert result.returncode == 0, result.stdout + result.stderr
    assert state(home)["harnesses"] == {harness: "ready"}
    assert personal.read_text() == "invalid personal JSON"
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "uninstall", "--all", "--scope", "system"])
    assert result.returncode == 1, result.stdout + result.stderr
    assert personal.read_text() == "invalid personal JSON"
    assert (home / ".arize/harness/state/mdm.json").exists()


@pytest.mark.parametrize(
    "harness,module,path_expr",
    [
        ("cursor", "cursor", "adapter.HOOKS_FILE"),
        ("claude-code", "claude_code", "adapter.SETTINGS_FILE"),
        ("kiro", "kiro", 'next(adapter.KIRO_AGENTS_DIR.glob("*.json"))'),
        ("devin", "devin", "adapter.CONFIG_FILE"),
        ("opencode", "opencode", "adapter._plugin_file()"),
        ("omp", "omp", "adapter._plugin_file()"),
    ],
)
def test_removal_read_failure_keeps_history_for_retry(deployment, harness, module, path_expr):
    home, system, policy = deployment
    policy["harnesses"] = {harness: {}}
    _write(system, policy)
    result = sync(home, system)
    assert result.returncode == 0, result.stdout + result.stderr
    policy["harnesses"] = {}
    _write(system, policy)
    inject = f"""
from pathlib import Path
import tracing.{module}.install as adapter
blocked = {path_expr}
original = Path.read_text
def read_text(path, *args, **kwargs):
    if path == blocked: raise PermissionError("injected unreadable hook file")
    return original(path, *args, **kwargs)
Path.read_text = read_text
"""
    result = sync(home, system, inject=inject)
    assert result.returncode == 1, result.stdout + result.stderr
    assert state(home)["harnesses"] == {harness: "error"}
    result = sync(home, system)
    assert result.returncode == 0, result.stdout + result.stderr
    assert state(home)["harnesses"] == {}


@pytest.mark.parametrize("operation", ["sync", "full-uninstall"])
def test_kiro_partial_removal_retains_history_and_retries(deployment, operation):
    home, system, policy = deployment
    policy["harnesses"] = {"kiro": {}}
    _write(system, policy)
    assert sync(home, system).returncode == 0
    agents = home / ".kiro/agents"
    owned = next(agents.glob("*.json"))
    good = agents / "third.json"
    data = json.loads(owned.read_text())
    data["name"] = "personal"
    data["description"] = "personal"
    _write(good, data)
    broken = [agents / "first.json", agents / "second.json"]
    for path in broken:
        path.write_text("invalid personal JSON")
    policy["harnesses"] = {}
    _write(system, policy)
    inject = f"""
from pathlib import Path
directory = Path({str(agents)!r})
original_iterdir = Path.iterdir
def iterdir(path):
    if path == directory:
        return iter([directory / "first.json", directory / "second.json", directory / "third.json", Path({str(owned)!r})])
    return original_iterdir(path)
Path.iterdir = iterdir
"""

    def remove(*, inject=""):
        if operation == "sync":
            return sync(home, system, inject=inject)
        code = _CLI.replace("from core import cli", inject + "\nfrom core import cli")
        return _run(home, [sys.executable, "-c", code, str(system), "dev", "uninstall", "--all", "--scope", "system"])

    result = remove(inject=inject)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "arize-harness" not in good.read_text()
    assert not owned.exists()
    assert "kiro" in state(home)["harnesses"]
    if operation == "sync":
        assert state(home)["harnesses"]["kiro"] == "error"
    for path in broken:
        assert str(path) in result.stdout + result.stderr
        assert path.read_text() == "invalid personal JSON"
        _write(path, {"name": "personal", "hooks": {}})
    result = remove()
    assert result.returncode == 0, result.stdout + result.stderr
    if operation == "sync":
        assert state(home)["harnesses"] == {}
    else:
        assert not (home / ".arize/harness/state/mdm.json").exists()


@pytest.mark.parametrize(
    "personal_harness,inventory", [("claude-code", "personal"), ("codex", "personal"), ("claude-code", "manifest")]
)
def test_full_managed_uninstall_cleans_personal_only_registrations(deployment, personal_harness, inventory):
    home, system, policy = deployment
    result = _cli(home, "setup", personal_harness, "-y", **creds_env())
    assert result.returncode == 0, result.stdout + result.stderr
    personal = home / ".arize/harness/config.json"
    if inventory == "manifest":
        data = json.loads(personal.read_text())
        data["harnesses"] = {}
        _write(personal, data)
    before = personal.read_bytes()
    policy["harnesses"] = {"cursor": {}}
    _write(system, policy)
    assert sync(home, system).returncode == 0
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "uninstall", "--all", "--scope", "system"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert personal.read_bytes() == before
    registration = home / (".claude/settings.json" if personal_harness == "claude-code" else ".codex/hooks.json")
    assert "arize-harness" not in registration.read_text()
    assert "claude_plugin" not in registration.read_text()
    assert not (home / ".arize/harness/claude_plugin").exists()


@pytest.mark.parametrize(
    "harness,relative_path", [("cursor", ".cursor/hooks.json"), ("claude-code", ".claude/settings.json")]
)
def test_malformed_registration_keeps_removal_history(deployment, harness, relative_path):
    home, system, policy = deployment
    policy["harnesses"] = {harness: {}}
    _write(system, policy)
    assert sync(home, system).returncode == 0
    registration = home / relative_path
    original = registration.read_bytes()
    registration.write_text("invalid JSON")
    policy["harnesses"] = {}
    _write(system, policy)
    assert sync(home, system).returncode == 1
    assert state(home)["harnesses"] == {harness: "error"}
    assert registration.read_text() == "invalid JSON"
    registration.write_bytes(original)
    assert sync(home, system).returncode == 0
    assert state(home)["harnesses"] == {}
    assert "arize-harness" not in registration.read_text()


@pytest.mark.parametrize("contents", ["invalid JSON", '{"harnesses": []}'])
def test_invalid_manifest_prevents_runtime_wipe(deployment, contents):
    home, system, _ = deployment
    assert sync(home, system).returncode == 0
    manifest = home / ".arize/harness/manifest.json"
    manifest.write_text(contents)
    plugin = home / ".arize/harness/claude_plugin"
    assert plugin.exists()
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "uninstall", "--all", "--scope", "system"])
    assert result.returncode == 1, result.stdout + result.stderr
    assert plugin.exists()
    assert "arize-harness" in (home / ".claude/settings.json").read_text()


@pytest.mark.parametrize("harness", ["unknown-harness", "copilot"])
def test_unresolved_personal_inventory_prevents_managed_wipe(deployment, harness):
    home, system, _ = deployment
    assert sync(home, system).returncode == 0
    personal = home / ".arize/harness/config.json"
    _write(personal, {"harnesses": {harness: {}}})
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "uninstall", "--all", "--scope", "system"])
    assert result.returncode == 1, result.stdout + result.stderr
    assert (home / ".arize/harness/claude_plugin").exists()
    assert "arize-harness" in (home / ".claude/settings.json").read_text()


def test_sync_repairs_hooks_even_when_policy_has_not_changed(deployment):
    home, system, _ = deployment
    assert sync(home, system).returncode == 0
    path = home / ".claude/settings.json"
    data = json.loads(path.read_text())
    data["hooks"] = {}
    data["unrelated"] = "keep"
    path.write_text(json.dumps(data))
    result = sync(home, system)
    assert result.returncode == 0, result.stdout + result.stderr
    repaired = json.loads(path.read_text())
    assert repaired["hooks"]
    assert repaired["unrelated"] == "keep"


def test_sync_removes_disabled_harness_and_keeps_unrelated_hooks(deployment):
    home, system, policy = deployment
    assert sync(home, system).returncode == 0
    cursor = home / ".cursor/hooks.json"
    data = json.loads(cursor.read_text())
    data["hooks"]["stop"].append({"command": "echo unrelated"})
    cursor.write_text(json.dumps(data))
    policy["harnesses"] = {"claude-code": {}}
    _write(system, policy)
    result = sync(home, system)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "arize-harness" not in cursor.read_text()
    assert "echo unrelated" in cursor.read_text()
    assert state(home)["harnesses"] == {"claude-code": "ready"}


def test_partial_setup_is_recorded_before_mutation_and_can_be_removed(deployment):
    home, system, policy = deployment
    inject = """
import core.setup.commands as commands
original = commands._setup_one
def fail_after_setup(key, *args):
    original(key, *args)
    if key == "claude-code": raise OSError("injected failure after registering hooks")
    return True
commands._setup_one = fail_after_setup
"""
    result = sync(home, system, inject=inject)
    assert result.returncode == 1
    assert state(home)["harnesses"] == {"claude-code": "error", "cursor": "ready"}
    policy["harnesses"] = {}
    _write(system, policy)
    result = sync(home, system)
    assert result.returncode == 0, result.stdout + result.stderr
    assert state(home)["harnesses"] == {}
    assert "arize-harness" not in (home / ".claude/settings.json").read_text()


def test_failed_removal_stays_retryable(deployment):
    home, system, policy = deployment
    assert sync(home, system).returncode == 0
    policy["harnesses"] = {}
    _write(system, policy)
    inject = """
from core import install_table
original = install_table.load
def load(key):
    module = original(key)
    if key == "cursor":
        def fail(): raise OSError("injected removal failure")
        module.uninstall = fail
    return module
install_table.load = load
"""
    assert sync(home, system, inject=inject).returncode == 1
    assert state(home)["harnesses"] == {"cursor": "error"}
    assert sync(home, system).returncode == 0
    assert state(home)["harnesses"] == {}


@pytest.mark.parametrize("harnesses", [{"unknown": {}}, {"copilot": {}}, [], {"cursor": "bad"}])
def test_invalid_policy_changes_no_user_files(deployment, harnesses):
    home, system, policy = deployment
    policy["harnesses"] = harnesses
    _write(system, policy)
    result = sync(home, system)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not (home / ".arize").exists()
    assert not (home / ".claude/settings.json").exists()


def test_corrupt_state_does_not_discard_cleanup_history(deployment):
    home, system, _ = deployment
    path = home / ".arize/harness/state/mdm.json"
    path.parent.mkdir(parents=True)
    path.write_text("broken state")
    assert sync(home, system).returncode == 1
    assert path.read_text() == "broken state"
    assert not (home / ".claude/settings.json").exists()
    assert "Cannot synchronize" in (home / ".arize/harness/logs/mdm.log").read_text()


def test_status_reports_managed_source_and_user_readiness(deployment):
    home, system, _ = deployment
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "status", "--json"])
    assert json.loads(result.stdout)["managed_setup"]["status"] == "pending"
    assert sync(home, system).returncode == 0
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "status", "--json"])
    status = json.loads(result.stdout)
    assert status["config_source"] == "system"
    assert status["managed_setup"]["status"] == "ready"
    assert "managed-secret" not in result.stdout


def test_failed_sync_is_unhealthy_even_when_hooks_were_registered(deployment):
    home, system, _ = deployment
    inject = """
import core.setup.commands as commands
original = commands._setup_one
def fail(key, *args):
    original(key, *args)
    raise OSError("injected post-registration failure")
commands._setup_one = fail
"""
    assert sync(home, system, inject=inject).returncode == 1
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "status", "--json"])
    assert result.returncode == 2
    report = json.loads(result.stdout)
    assert report["managed_setup"]["status"] == "failed"
    assert report["healthy"] is False
    log = home / ".arize/harness/logs/mdm.log"
    assert "injected post-registration failure" in log.read_text()
    assert log.stat().st_mode & 0o777 == 0o600


def test_uninstall_includes_failed_harnesses_no_longer_in_policy(deployment):
    home, system, policy = deployment
    assert sync(home, system).returncode == 0
    policy["harnesses"] = {}
    _write(system, policy)
    result = _run(home, [sys.executable, "-c", _CLI, str(system), "dev", "uninstall", "--all", "--scope", "system"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "arize-harness" not in (home / ".cursor/hooks.json").read_text()
    assert "arize-harness" not in (home / ".claude/settings.json").read_text()


def test_dry_run_creates_no_user_files(deployment):
    home, system, _ = deployment
    result = sync(home, system, inject='os.environ["ARIZE_DRY_RUN"] = "true"')
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (home / ".arize").exists()
    assert not (home / ".claude/settings.json").exists()


@pytest.mark.parametrize("field,value", [("target", "bad"), ("api_key", ""), ("space_id", []), ("endpoint", {})])
def test_incomplete_backend_policy_changes_no_user_files(deployment, field, value):
    home, system, policy = deployment
    policy[field] = value
    _write(system, policy)
    result = sync(home, system)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not (home / ".arize").exists()


def test_concurrent_syncs_serialize_whole_operations(deployment):
    home, system, _ = deployment
    trace = home / "operations"
    inject = f"""
import time
from pathlib import Path
import core.setup.commands as commands
original = commands._setup_one
def traced(key, *args):
    with Path({str(trace)!r}).open("a") as f: f.write(str(os.getpid()) + ":" + key + "\\n")
    time.sleep(0.05)
    return original(key, *args)
commands._setup_one = traced
"""
    code = _CLI.replace("from core import cli", inject + "\nfrom core import cli")
    command = [sys.executable, "-c", code, str(system), "dev", "setup", "--scope", "system", "--sync", "-y"]
    processes = [
        subprocess.Popen(
            command, cwd=home, env=_env(home), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
        )
        for _ in range(2)
    ]
    results = [p.communicate(timeout=20) for p in processes]
    assert [p.returncode for p in processes] == [0, 0], results
    pids = [line.split(":")[0] for line in trace.read_text().splitlines()]
    assert len(pids) == 4 and pids[0] == pids[1] and pids[2] == pids[3] and pids[0] != pids[2]
    assert state(home)["harnesses"] == {"claude-code": "ready", "cursor": "ready"}
