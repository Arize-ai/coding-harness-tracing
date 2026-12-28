"""Device installation must not require a local account or a GUI login."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from tests._pyproject import REPO_ROOT

pytestmark = pytest.mark.skipif(os.name == "nt", reason="macOS installer needs bash")
INSTALL = REPO_ROOT / "scripts/mdm/macos/install.sh"
PROFILE = REPO_ROOT / "scripts/mdm/macos/arize-harness.mobileconfig"


@pytest.fixture
def run_install(tmp_path):
    source, invocation = INSTALL.read_text().rsplit('\nmain "$@"', 1)
    assert not invocation.strip()
    functions = tmp_path / "functions.sh"
    functions.write_text(source)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    plistbuddy = Path("/usr/libexec/PlistBuddy")
    if not plistbuddy.exists():
        plistbuddy = stubs / "PlistBuddy"
        plistbuddy.write_text(
            f"#!{sys.executable}\n"
            "import plistlib, sys\n"
            "try:\n"
            "    with open(sys.argv[3], 'rb') as f: value = plistlib.load(f)[sys.argv[2].split(':', 1)[1]]\n"
            "    print(value)\n"
            "except (OSError, ValueError, KeyError): sys.exit(1)\n"
        )
        plistbuddy.chmod(0o755)
    steps = tmp_path / "steps"
    profile_file = tmp_path / "profile.plist"

    def run(profile, *, binary=False):
        profile_file.write_bytes(plistlib.dumps(profile, fmt=plistlib.FMT_BINARY if binary else plistlib.FMT_XML))
        steps.write_text("")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ARIZE_", "PHOENIX_"))}
        env.update(
            HOME=str(tmp_path),
            PATH=f"{stubs}{os.pathsep}{env['PATH']}",
            ARIZE_MDM_PROFILE_PLIST=str(profile_file),
            ARIZE_MDM_PLISTBUDDY=str(plistbuddy),
            ARIZE_MDM_SYSTEM_ROOT=str(tmp_path / "system"),
            ARIZE_MDM_PACKAGE_VERSION="0.1.0",
            ARIZE_MDM_HARNESSES="claude",
            ARIZE_API_KEY="test-key",
            ARIZE_SPACE_ID="test-space",
            INSTALL_STEPS=str(steps),
        )
        result = subprocess.run(
            [
                "/bin/bash",
                "-c",
                """source "$1"
id() { printf '0\n'; }
uname() { case "$1" in -s) printf 'Darwin\n';; -m) printf 'arm64\n';; esac; }
dscl() { printf 'unexpected account lookup\n' >&2; return 56; }
stage_uv() { printf 'stage\n' >>"$INSTALL_STEPS"; }
install_uv() { printf 'uv\n' >>"$INSTALL_STEPS"; }
system_install() { printf 'package\n' >>"$INSTALL_STEPS"; }
write_system_config() { printf 'config\t%s\n' "$EMAIL" >>"$INSTALL_STEPS"; }
install_launch_agent() { printf 'agent\n' >>"$INSTALL_STEPS"; }
activate_launch_agent() { printf 'sessions\n' >>"$INSTALL_STEPS"; }
main
""",
                "mdm-test",
                str(functions),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return result, steps.read_text().splitlines()

    return run


def test_template_needs_only_employee_email():
    payload = plistlib.loads(PROFILE.read_bytes())["PayloadContent"][0]
    assert payload["Email"] == "$EMAIL"
    assert "LocalUsername" not in payload


def test_profile_approves_only_the_tracing_background_job():
    profile = plistlib.loads(PROFILE.read_bytes())
    approval = next(
        payload for payload in profile["PayloadContent"] if payload["PayloadType"] == "com.apple.servicemanagement"
    )
    assert approval["Rules"] == [{"RuleType": "Label", "RuleValue": "com.arize.harness"}]
    uuids = [profile["PayloadUUID"], *(payload["PayloadUUID"] for payload in profile["PayloadContent"])]
    assert len(uuids) == len(set(uuids))


@pytest.mark.parametrize("binary", [False, True])
def test_device_ready_without_a_local_account(run_install, binary):
    profile = {"Email": "employee@example.com"}
    result, steps = run_install(profile, binary=binary)
    assert result.returncode == 0, result.stdout + result.stderr
    assert steps == ["stage", "uv", "package", "config\temployee@example.com", "agent", "sessions"]


@pytest.mark.parametrize("email", [None, "", "$EMAIL", "invalid", "it's@example.com"])
def test_invalid_email_fails_before_installation(run_install, email):
    profile = {} if email is None else {"Email": email}
    result, steps = run_install(profile)
    assert result.returncode == 1, result.stdout + result.stderr
    assert steps == []
