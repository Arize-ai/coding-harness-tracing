"""Run MDM account selection with temporary profiles and a local directory stub."""

from __future__ import annotations

import json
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
def directory(tmp_path):
    records = {}
    for name, uid in (("alice", 501), ("bob", 502), ("root", 0), ("service", 80)):
        home = tmp_path / f"{name} home"
        home.mkdir()
        records[name] = {"UniqueID": str(uid), "UserShell": "/bin/zsh", "NFSHomeDirectory": str(home)}
    return records


@pytest.fixture
def run_setup(tmp_path, directory):
    functions = tmp_path / "functions.sh"
    source, invocation = INSTALL.read_text().rsplit('\nmain "$@"', 1)
    assert not invocation.strip()
    functions.write_text(source)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    dscl = stubs / "dscl"
    dscl.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "with Path(os.environ['DIRECTORY_CALLS']).open('a') as f: f.write(json.dumps(args) + '\\n')\n"
        "records = json.loads(Path(os.environ['DIRECTORY_RECORDS']).read_text())\n"
        "if args[1] == '-list':\n"
        "    for name, record in records.items(): print(name, record['UniqueID'])\n"
        "else:\n"
        "    name, field = args[2].removeprefix('/Users/'), args[3]\n"
        "    if name not in records or os.environ.get('DIRECTORY_FAIL') == name + ':' + field: sys.exit(56)\n"
        "    value = records[name][field]\n"
        "    print(field + ':\\n ' + value if ' ' in value else field + ': ' + value)\n"
    )
    dscl.chmod(0o755)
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
    calls = tmp_path / "directory-calls"
    writes = tmp_path / "writes"
    installs = tmp_path / "installs"
    record_file = tmp_path / "records.json"
    profile_file = tmp_path / "profile.plist"

    def run(profile=None, *, fail="", binary=False):
        if profile is None:
            profile = {"Email": "employee@example.com", "LocalUsername": "alice"}
        profile_file.write_bytes(plistlib.dumps(profile, fmt=plistlib.FMT_BINARY if binary else plistlib.FMT_XML))
        record_file.write_text(json.dumps(directory))
        calls.write_text("")
        writes.write_text("")
        installs.write_text("")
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
            DIRECTORY_RECORDS=str(record_file),
            DIRECTORY_CALLS=str(calls),
            DIRECTORY_FAIL=fail,
            SETUP_WRITES=str(writes),
            INSTALL_STEPS=str(installs),
        )
        result = subprocess.run(
            [
                "/bin/bash",
                "-c",
                """source "$1"
id() { printf '0\n'; }
uname() { case "$1" in -s) printf 'Darwin\n';; -m) printf 'arm64\n';; esac; }
stage_uv() { printf 'stage\n' >>"$INSTALL_STEPS"; }
install_uv() { printf 'uv\n' >>"$INSTALL_STEPS"; }
system_install() { printf 'package\n' >>"$INSTALL_STEPS"; }
write_system_config() { printf 'config\t%s\t%s\n' "$1" "$2" >>"$SETUP_WRITES"; }
setup_harnesses() { printf 'hooks\t%s\t%s\n' "$1" "$2" >>"$SETUP_WRITES"; }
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
        return (
            result,
            writes.read_text().splitlines(),
            [json.loads(line) for line in calls.read_text().splitlines()],
            installs.read_text().splitlines(),
        )

    return run


def test_template_requires_an_explicit_local_username():
    profile = plistlib.loads(PROFILE.read_bytes())
    assert profile["PayloadContent"][0]["LocalUsername"] == "$LOCAL_USERNAME"


@pytest.mark.parametrize("binary", [False, True])
def test_selects_the_named_user_among_multiple_accounts(run_setup, directory, binary):
    result, writes, calls, installs = run_setup(binary=binary)
    assert result.returncode == 0, result.stdout + result.stderr
    assert writes == ["config\talice\temployee@example.com", f"hooks\talice\t{directory['alice']['NFSHomeDirectory']}"]
    assert calls and all(call[1] == "-read" and call[2] == "/Users/alice" for call in calls)
    assert installs == ["stage", "uv", "package"]


@pytest.mark.parametrize(
    "username",
    [None, "", "$LOCAL_USERNAME", "${LOCAL_USERNAME}", "../alice", "alice/bob", "alice bob", "alice\nbob", "_service"],
)
def test_invalid_username_changes_nothing(run_setup, directory, username):
    del directory["bob"]
    profile = {"Email": "employee@example.com"}
    if username is not None:
        profile["LocalUsername"] = username
    result, writes, calls, installs = run_setup(profile)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "LocalUsername" in result.stderr
    assert writes == []
    assert calls == []
    assert installs == []


def test_missing_target_does_not_fall_back_to_the_only_other_user(run_setup, directory):
    del directory["alice"]
    result, writes, _, _ = run_setup()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "alice" in result.stderr
    assert writes == []


@pytest.mark.parametrize("field", ["UniqueID", "UserShell", "NFSHomeDirectory"])
def test_target_read_failure_changes_nothing(run_setup, field):
    result, writes, _, _ = run_setup(fail=f"alice:{field}")
    assert result.returncode == 1, result.stdout + result.stderr
    assert writes == []


def test_unrelated_account_failure_does_not_block_setup(run_setup):
    result, writes, calls, _ = run_setup(fail="bob:UserShell")
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(writes) == 2
    assert all(call[2] == "/Users/alice" for call in calls)


@pytest.mark.parametrize("username", ["root", "service"])
def test_system_account_cannot_be_the_target(run_setup, username):
    result, writes, _, _ = run_setup({"Email": "employee@example.com", "LocalUsername": username})
    assert result.returncode == 1, result.stdout + result.stderr
    assert writes == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("UniqueID", "bad"),
        ("UserShell", ""),
        ("UserShell", "/usr/bin/false"),
        ("UserShell", "/usr/sbin/nologin"),
        ("NFSHomeDirectory", ""),
        ("NFSHomeDirectory", "/no-such-mdm-home"),
    ],
)
def test_ineligible_account_changes_nothing(run_setup, directory, field, value):
    directory["alice"][field] = value
    result, writes, _, _ = run_setup()
    assert result.returncode == 1, result.stdout + result.stderr
    assert writes == []


@pytest.mark.parametrize("email", [None, "", "$EMAIL"])
def test_missing_identity_fails_without_writing_config_or_hooks(run_setup, email):
    profile = {"LocalUsername": "alice"}
    if email is not None:
        profile["Email"] = email
    result, writes, calls, _ = run_setup(profile)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "error: no email" in result.stderr
    assert "is a user assigned" in result.stderr
    assert writes == []
    assert calls == []
