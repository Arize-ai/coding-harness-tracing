"""Exercise smoke-test prerequisites without installing system components."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._pyproject import REPO_ROOT

pytestmark = pytest.mark.skipif(os.name == "nt" or Path("/opt/arize").exists(), reason="needs a fresh Unix host")


def executable(path, source):
    path.write_text(source)
    path.chmod(0o755)


@pytest.mark.parametrize("original_path", [None, "", "/usr/bin:/bin"])
def test_smoke_supplies_codex_to_gui_and_setup_and_restores_environment(tmp_path, original_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    gui = tmp_path / "gui.json"
    gui.write_text(json.dumps({} if original_path is None else {"PATH": original_path}))
    executable(tools / "uname", "#!/bin/sh\necho Darwin\n")
    executable(tools / "id", "#!/bin/sh\necho 501\n")
    executable(tools / "ls", "#!/bin/sh\nexit 1\n")
    executable(
        tools / "launchctl",
        f"#!{sys.executable}\n"
        "import json, os, shutil, subprocess, sys\nfrom pathlib import Path\n"
        "path = Path(os.environ['SMOKE_TEST_GUI'])\n"
        "state = json.loads(path.read_text())\n"
        "args = sys.argv[1:]\n"
        "if args[0] == 'print':\n"
        "    print('gui/501 = {\\n\\tenvironment = {')\n"
        "    if 'PATH' in state: print('\\t\\tPATH => ' + state['PATH'])\n"
        "    print('\\t}\\n\\tservices = {\\n\\t\\tjob = {\\n\\t\\t\\tPATH => /unrelated\\n\\t\\t}\\n\\t}\\n}')\n"
        "    sys.exit(0)\n"
        "if args[0] == 'getenv':\n"
        "    print(state.get(args[1], '')); sys.exit(0)\n"
        "if args[0] == 'setenv': state[args[1]] = args[2]\n"
        "elif args[0] == 'unsetenv': state.pop(args[1], None)\n"
        "else: sys.exit(2)\n"
        "path.write_text(json.dumps(state))\n"
        "client = shutil.which('codex', path=state.get('PATH', ''))\n"
        "if client:\n"
        "    result = subprocess.run([client, '--version'], capture_output=True, text=True)\n"
        "    path.with_name('gui-probe.json').write_text(json.dumps([result.returncode, result.stdout]))\n",
    )
    executable(
        tools / "sudo",
        f"#!{sys.executable}\n"
        "import json, os, shutil, subprocess, sys\nfrom pathlib import Path\n"
        "if sys.argv[1:] == ['-n', 'true']: sys.exit(0)\n"
        "client = shutil.which('codex')\n"
        "probe = None\n"
        "if client:\n"
        "    result = subprocess.run([client, '--version'], capture_output=True, text=True)\n"
        "    probe = [result.returncode, result.stdout]\n"
        "Path(os.environ['SMOKE_TEST_GUI']).with_name('setup-probe.json').write_text(json.dumps(probe))\n"
        "sys.exit(88)\n",
    )
    wheel = tmp_path / "test-0.0.0-py3-none-any.whl"
    wheel.touch()
    result = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "scripts/smoke-mdm-macos.sh"), str(wheel)],
        env={
            **os.environ,
            "CI": "1",
            "PATH": f"{tools}:/usr/bin:/bin:/usr/sbin:/sbin",
            "SMOKE_TEST_GUI": str(gui),
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    # The first system installer is deliberately refused. No root command runs.
    assert result.returncode == 1, result.stdout + result.stderr
    assert json.loads((tmp_path / "setup-probe.json").read_text()) == [0, "codex-cli 0.179.0\n"]
    assert json.loads((tmp_path / "gui-probe.json").read_text()) == [0, "codex-cli 0.179.0\n"]
    assert json.loads(gui.read_text()) == ({} if original_path is None else {"PATH": original_path})
