"""Exercise launchd deployment with real plist files and a local launchctl stub."""

import json
import os
import plistlib
import subprocess
import sys

import pytest

from tests._pyproject import REPO_ROOT

pytestmark = pytest.mark.skipif(os.name == "nt", reason="needs bash")


@pytest.fixture
def agent(tmp_path):
    calls = tmp_path / "calls"
    loaded = tmp_path / "loaded"
    launchctl = tmp_path / "launchctl"
    launchctl.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\nfrom pathlib import Path\n"
        f"calls, loaded = Path({str(calls)!r}), Path({str(loaded)!r})\n"
        "args = sys.argv[1:]\n"
        "with calls.open('a') as f: f.write(json.dumps(args) + '\\n')\n"
        "if args == ['print', 'gui/501']: sys.exit(0)\n"
        "if args[0] == 'print': sys.exit(0 if args[1] == 'gui/501/com.arize.harness' and loaded.exists() else 1)\n"
        "if args[0] == 'bootstrap': loaded.touch(); sys.exit(0)\n"
        "if args[0] == 'bootout':\n"
        "    if os.environ.get('FAIL_BOOTOUT'): sys.exit(5)\n"
        "    loaded.unlink(); sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    launchctl.chmod(0o755)
    env = {**os.environ, "ARIZE_MDM_SYSTEM_ROOT": str(tmp_path / "system"), "ARIZE_MDM_LAUNCHCTL": str(launchctl)}

    def run(script, commands, *, fail=False):
        source = (REPO_ROOT / "scripts/mdm/macos" / script).read_text().rsplit('\nmain "$@"', 1)[0]
        functions = tmp_path / "functions.sh"
        functions.write_text(source)
        calls.write_text("")
        result = subprocess.run(
            [
                "/bin/bash",
                "-c",
                'source "$1"\nchown() { :; }\ndscl() { printf "alice 501\\nbob 502\\nroot 0\\n"; }\n' + commands,
                "test",
                str(functions),
            ],
            env={**env, **({"FAIL_BOOTOUT": "1"} if fail else {})},
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result, [json.loads(line) for line in calls.read_text().splitlines()]

    return run, tmp_path / "system/Library/LaunchAgents/com.arize.harness.plist", loaded


def test_installs_gui_job_and_activates_only_existing_gui_sessions(agent):
    run, path, _ = agent
    result, calls = run("install.sh", "install_launch_agent && activate_launch_agent")
    assert result.returncode == 0, result.stdout + result.stderr
    job = plistlib.loads(path.read_bytes())
    assert job["Label"] == "com.arize.harness"
    assert job["ProgramArguments"][1:] == ["setup", "--scope", "system", "--sync", "-y"]
    assert job["ProgramArguments"][0].startswith("/")
    assert job["LimitLoadToSessionType"] == "Aqua"
    assert job["RunAtLoad"] is True and job["StartInterval"] == 900
    assert "UserName" not in job and "EnvironmentVariables" not in job
    assert ["bootstrap", "gui/501", str(path)] in calls
    assert not any(call[0] == "bootstrap" and call[1] != "gui/501" for call in calls)
    assert path.stat().st_mode & 0o777 == 0o644


def test_unchanged_install_does_not_restart_user_job(agent):
    run, path, _ = agent
    assert run("install.sh", "install_launch_agent && activate_launch_agent")[0].returncode == 0
    before = path.stat().st_mtime_ns
    result, calls = run("install.sh", "install_launch_agent && activate_launch_agent")
    assert result.returncode == 0, result.stdout + result.stderr
    assert path.stat().st_mtime_ns == before
    assert all(call[0] == "print" for call in calls)


def test_changed_job_is_reloaded(agent):
    run, path, _ = agent
    assert run("install.sh", "install_launch_agent && activate_launch_agent")[0].returncode == 0
    path.write_text(path.read_text().replace("900", "901"))
    result, calls = run("install.sh", "install_launch_agent && activate_launch_agent")
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.index(["bootout", "gui/501/com.arize.harness"]) < calls.index(["bootstrap", "gui/501", str(path)])


def test_uninstall_stops_agent_before_user_cleanup(agent):
    run, path, loaded = agent
    assert run("install.sh", "install_launch_agent && activate_launch_agent")[0].returncode == 0
    result, calls = run("uninstall.sh", "stop_launch_agent")
    assert result.returncode == 0, result.stdout + result.stderr
    assert ["bootout", "gui/501/com.arize.harness"] in calls
    assert not path.exists() and not loaded.exists()


def test_stop_failure_aborts_uninstall_before_cleanup(agent):
    run, _, _ = agent
    assert run("install.sh", "install_launch_agent && activate_launch_agent")[0].returncode == 0
    result, _ = run("uninstall.sh", "preflight() { :; }; uninstall_users() { echo BAD_CLEANUP; }; main", fail=True)
    assert result.returncode == 1
    assert "BAD_CLEANUP" not in result.stdout


def test_smoke_requires_gui_before_any_system_changes(tmp_path):
    wheel = tmp_path / "test.whl"
    wheel.touch()
    smoke = (REPO_ROOT / "scripts/smoke-mdm-macos.sh").read_text().split("\nROOT=", 1)[0]
    stubs = """
uname() { echo Darwin; }
id() { echo 501; }
sudo() { return 0; }
launchctl() { return 1; }
"""
    result = subprocess.run(
        ["/bin/bash", "-c", stubs + smoke + "\nprintf PRECHECK_PASSED", "smoke-test", str(wheel)],
        env={**os.environ, "CI": "1"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "GUI" in result.stderr
    assert "PRECHECK_PASSED" not in result.stdout
