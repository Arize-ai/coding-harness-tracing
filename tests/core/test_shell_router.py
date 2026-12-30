"""Behaviour tests for install.sh, run against stub uv, arize-harness and old-venv binaries.

Every run gets a throwaway HOME and a PATH of only the stub folder plus /usr/bin:/bin,
so no real uv, arize-harness or user config is ever reached.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="install.sh needs bash")

REPO = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO / "install.sh"
HARNESSES = ["claude", "codex", "copilot", "cursor", "gemini", "kiro", "antigravity", "opencode", "omp", "devin"]

# Logs its argv, then acts out what the real binary would do to HOME.
STUB_UV = r"""#!/bin/bash
echo "uv $*" >> "$STUB_LOG"
tools="$HOME/.local/share/uv/tools"; bin="$HOME/.local/bin"
case "$1 ${2:-}" in
    "--version ") echo "uv 0.13.5" ;;
    "tool dir") [[ "${3:-}" == --bin ]] && echo "$bin" || echo "$tools" ;;
    "tool install")
        [[ -z "${STUB_UV_FAIL:-}" ]] || exit 1
        env="$tools/coding-harness-tracing"
        mkdir -p "$env/bin" "$bin"
        touch "$env/uv-receipt.toml"
        cp "$STUB_DIR/arize-harness" "$env/bin/arize-harness"
        cp "$STUB_DIR/tool-python" "$env/bin/python"
        ln -sf "$env/bin/arize-harness" "$bin/arize-harness"
        ;;
    "tool uninstall") rm -rf "$tools/coding-harness-tracing" "$bin/arize-harness" ;;
esac
"""

# Kiro setup rewrites the one agent file ARIZE_KIRO_AGENT names, as the real one does.
STUB_ARIZE_HARNESS = r"""#!/bin/bash
echo "arize-harness[$0] $*" >> "$STUB_LOG"
case "$1" in
    setup)
        [[ " ${STUB_SETUP_FAIL:-} " != *" $2 "* ]] || exit 1
        if [[ "$2" == kiro ]]; then
            agents="$HOME/.kiro/agents"; mkdir -p "$agents"
            printf '{"hooks": {"agentSpawn": [{"command": "%s hook kiro"}]}}' "$0" \
                > "$agents/${ARIZE_KIRO_AGENT:-arize-traced}.json"
        fi
        ;;
    uninstall) [[ "${2:-}" != --all ]] || rm -rf "$HOME/.arize/harness" ;;
    update) echo "pipx upgrade coding-harness-tracing" >&2; exit 1 ;;
esac
"""

# Runs install.sh's `-c` snippets with the real interpreter and this checkout's packages.
RUN_SNIPPET = r"""
[[ "$1" == -I ]] && shift
[[ "$1" == -c ]] || exit 1
code="$2"; shift 2
exec "$STUB_REAL_PY" -I -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); exec(sys.argv.pop(1))' \
    "$STUB_REPO" "$code" "$@"
"""

STUB_TOOL_PYTHON = (
    r"""#!/bin/bash
echo "tool-python $*" >> "$STUB_LOG"
[[ -z "${STUB_LIST_FAIL:-}" ]] || exit 1
"""
    + RUN_SNIPPET
)

STUB_VENV_PYTHON = (
    r"""#!/bin/bash
echo "venv-python $*" >> "$STUB_LOG"
case "$1 $2" in
    "-c "*) """
    + RUN_SNIPPET
    + r""" ;;
    "-m core.setup.wipe") rm -rf "$HOME/.arize/harness" ;;
esac
"""
)

OLD_TREE = ["pyproject.toml", ".git/HEAD", "core/__init__.py", "tracing/claude_code/skills/x/SKILL.md"]
KEPT = ["state/s.json", "logs/claude-code.log", "manifest.json", "claude_plugin/hooks/hooks.json"]


class Sandbox:
    def __init__(self, tmp_path: Path, with_uv: bool = True):
        self.root = tmp_path
        self.home = tmp_path / "home"
        self.stubs = tmp_path / "stubs"
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "calls.log"
        for d in (self.home, self.stubs, self.bin):
            d.mkdir()
        self.log.touch()
        self.write(self.stubs / "arize-harness", STUB_ARIZE_HARNESS)
        self.write(self.stubs / "tool-python", STUB_TOOL_PYTHON)
        if with_uv:
            self.write(self.bin / "uv", STUB_UV)
        (self.bin / "python3").symlink_to(sys.executable)

    @staticmethod
    def write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)

    @property
    def install_dir(self) -> Path:
        return self.home / ".arize" / "harness"

    @property
    def tool_link(self) -> Path:
        return self.home / ".local" / "bin" / "arize-harness"

    def run(
        self, *args: str, path_extra: str = "", script: Path = INSTALL_SH, **env: str
    ) -> subprocess.CompletedProcess:
        base = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{path_extra + ':' if path_extra else ''}/usr/bin:/bin",
            "NO_COLOR": "1",
            "STUB_LOG": str(self.log),
            "STUB_DIR": str(self.stubs),
            "STUB_REAL_PY": sys.executable,
            "STUB_REPO": str(REPO),
            "TMPDIR": str(self.root),
        }
        # start_new_session drops the controlling terminal, so /dev/tty can't be opened.
        return subprocess.run(
            ["bash", str(script), *args],
            capture_output=True,
            text=True,
            timeout=60,
            env={**base, **env},
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    def calls(self) -> list:
        return self.log.read_text().splitlines()

    def install_uv_tool(self) -> None:
        assert self.run("claude", "-y").returncode == 0
        self.log.write_text("")

    def configure(self, *keys: str) -> None:
        """Writes a config.json naming ``keys`` as the configured harnesses."""
        path = self.install_dir / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"harnesses": {key: {"project_name": key} for key in keys}}))

    @property
    def old_hook(self) -> str:
        return str(self.install_dir / "venv" / "bin" / "arize-hook-kiro")

    def make_old_install(self, *keys: str) -> None:
        self.write(self.install_dir / "venv" / "bin" / "python", STUB_VENV_PYTHON)
        for rel in OLD_TREE + KEPT:
            p = self.install_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")
        self.configure(*keys)

    def make_pipx_install(self) -> None:
        venv = self.home / ".local" / "share" / "pipx" / "venvs" / "coding-harness-tracing"
        self.write(venv / "bin" / "arize-harness", STUB_ARIZE_HARNESS)
        (venv / "pipx_metadata.json").write_text("{}")


@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path)


def _uv_installs(box: Sandbox) -> list:
    return [c for c in box.calls() if c.startswith("uv tool install")]


def _setups(box: Sandbox) -> list:
    return [c.split("] ", 1)[1] for c in box.calls() if c.startswith("arize-harness[") and "] setup" in c]


# ---------------------------------------------------------------------------
# Commands and usage
# ---------------------------------------------------------------------------


class TestUsage:
    def test_help_lists_every_harness(self, box):
        result = box.run("--help")
        assert result.returncode == 0
        for harness in HARNESSES:
            assert f"  {harness} " in result.stdout

    @pytest.mark.parametrize("args", [(), ("bogus",), ("uninstall", "bogus")])
    def test_bad_command_exits_1(self, box, args):
        assert box.run(*args).returncode == 1

    def test_branch_with_version_is_a_usage_error(self, box):
        assert box.run("claude", "--branch", "dev", "--version", "0.1.0").returncode == 2
        assert box.calls() == []

    def test_branch_env_with_version_flag_is_a_usage_error(self, box):
        assert box.run("claude", "--version", "0.1.0", ARIZE_INSTALL_BRANCH="dev").returncode == 2

    def test_branch_with_wheel_dir_is_a_usage_error(self, box, tmp_path):
        assert box.run("claude", "--branch", "dev", "--wheel-dir", str(tmp_path)).returncode == 2


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------


class TestInstall:
    def test_installs_the_uv_tool_then_runs_setup_by_its_link(self, box):
        result = box.run("claude", "--with-skills", "-y")
        assert result.returncode == 0, result.stderr
        assert _uv_installs(box) == ["uv tool install --upgrade coding-harness-tracing"]
        assert f"arize-harness[{box.tool_link}] setup claude --with-skills --non-interactive" in box.calls()

    @pytest.mark.parametrize(
        "args, env, spec",
        [
            (("--version", "0.2.0"), {}, "coding-harness-tracing==0.2.0"),
            ((), {"ARIZE_INSTALL_VERSION": "0.3.0"}, "coding-harness-tracing==0.3.0"),
            (("--branch", "dev"), {}, "git+https://github.com/Arize-ai/coding-harness-tracing.git@dev"),
        ],
    )
    def test_version_and_branch_choose_the_requirement(self, box, args, env, spec):
        assert box.run("codex", *args, **env).returncode == 0
        assert _uv_installs(box) == [f"uv tool install --upgrade {spec}"]

    def test_passes_other_flags_to_setup(self, box):
        assert box.run("codex", "--backend", "phoenix").returncode == 0
        assert _setups(box) == ["setup codex --backend phoenix --non-interactive"]

    def test_without_a_terminal_setup_runs_non_interactive(self, box):
        assert box.run("codex").returncode == 0
        assert _setups(box) == ["setup codex --non-interactive"]

    def test_says_how_to_add_the_bin_dir_to_path(self, box):
        result = box.run("codex")
        assert "is not on your PATH" in result.stdout + result.stderr

    def test_no_path_note_when_the_bin_dir_is_on_path(self, box):
        result = box.run("codex", path_extra=str(box.tool_link.parent))
        assert "is not on your PATH" not in result.stdout + result.stderr

    def test_failed_uv_install_exits_1_without_setup(self, box):
        assert box.run("codex", STUB_UV_FAIL="1").returncode == 1
        assert _setups(box) == []

    def test_existing_uv_tool_install_is_upgraded(self, box):
        box.install_uv_tool()
        assert box.run("cursor").returncode == 0
        assert _uv_installs(box) == ["uv tool install --upgrade coding-harness-tracing"]

    def test_pipx_install_is_refused_and_left_alone(self, box):
        box.make_pipx_install()
        result = box.run("claude")
        assert result.returncode == 1
        assert "pipx" in result.stderr
        assert _uv_installs(box) == [] and _setups(box) == []

    def test_other_arize_harness_on_path_is_refused(self, box, tmp_path):
        other = tmp_path / "elsewhere"
        box.write(other / "arize-harness", STUB_ARIZE_HARNESS)
        result = box.run("claude", path_extra=str(other))
        assert result.returncode == 1
        assert str(other / "arize-harness") in result.stderr
        assert _uv_installs(box) == []

    def test_system_wide_uv_tool_install_is_refused(self, box, tmp_path):
        env = tmp_path / "opt" / "tools" / "coding-harness-tracing"
        box.write(env / "bin" / "arize-harness", STUB_ARIZE_HARNESS)
        (env / "uv-receipt.toml").write_text("")
        link = tmp_path / "usr-local-bin"
        link.mkdir()
        (link / "arize-harness").symlink_to(env / "bin" / "arize-harness")
        env.chmod(0o555)
        try:
            result = box.run("claude", path_extra=str(link))
        finally:
            env.chmod(0o755)
        assert result.returncode == 1
        assert "system-wide" in result.stderr
        assert _uv_installs(box) == []

    def test_does_not_save_a_copy_of_itself(self, box):
        assert box.run("claude").returncode == 0
        assert not (box.install_dir / "install.sh").exists()


class TestPinnedUv:
    @staticmethod
    def _tarball(path: Path) -> Path:
        data = b"#!/bin/sh\necho uv 0.13.5\n"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            member = tarfile.TarInfo("uv-x/uv")
            member.size, member.mode = len(data), 0o755
            tar.addfile(member, io.BytesIO(data))
        path.write_bytes(buf.getvalue())
        return path

    def test_checksum_mismatch_installs_nothing(self, tmp_path):
        box = Sandbox(tmp_path, with_uv=False)
        archive = self._tarball(tmp_path / "uv.tar.gz")
        assert hashlib.sha256(archive.read_bytes()).hexdigest() not in INSTALL_SH.read_text()
        result = box.run("claude", ARIZE_UV_SOURCE=str(archive))
        assert result.returncode == 1
        assert "failed its checksum" in result.stderr
        assert not (box.home / ".local").exists()
        assert not (box.home / ".arize").exists()


class TestWheelDir:
    @pytest.fixture
    def wheels(self, tmp_path):
        d = tmp_path / "wheels"
        d.mkdir()
        (d / "coding_harness_tracing-0.1.0-py3-none-any.whl").write_text("")
        return d

    def test_installs_offline_from_the_dir_with_a_local_python(self, box, wheels):
        assert box.run("claude", "--wheel-dir", str(wheels)).returncode == 0
        (call,) = _uv_installs(box)
        assert f"--offline --no-index --find-links {wheels} --python {box.bin / 'python3'}" in call

    def test_env_var_works_like_the_flag(self, box, wheels):
        assert box.run("claude", ARIZE_WHEEL_DIR=str(wheels)).returncode == 0
        assert "--offline" in _uv_installs(box)[0]

    def test_no_uv_exits_1_naming_uv_and_downloads_nothing(self, tmp_path, wheels):
        box = Sandbox(tmp_path, with_uv=False)
        result = box.run("claude", "--wheel-dir", str(wheels))
        assert result.returncode == 1
        assert "needs uv" in result.stderr
        assert not (box.home / ".local").exists()

    @pytest.mark.parametrize("make", ["missing", "empty"])
    def test_bad_dir_exits_1(self, box, tmp_path, make):
        d = tmp_path / "w"
        if make == "empty":
            d.mkdir()
        assert box.run("claude", "--wheel-dir", str(d)).returncode == 1
        assert box.calls() == []


# ---------------------------------------------------------------------------
# Migration from an old venv install
# ---------------------------------------------------------------------------


class TestMigration:
    def test_moves_every_configured_harness_then_removes_the_old_install(self, box):
        box.make_old_install("claude-code", "codex")
        result = box.run("claude")
        assert result.returncode == 0, result.stderr
        assert _setups(box) == ["setup claude --non-interactive", "setup codex --non-interactive"]
        assert not (box.install_dir / "venv").exists()
        for rel in OLD_TREE:
            assert (box.install_dir / rel).exists() == rel.startswith("tracing/"), rel
        for rel in KEPT + ["config.json"]:
            assert (box.install_dir / rel).exists(), rel
        assert "Keeping" in result.stdout

    def test_old_skill_links_in_other_projects_survive_migration(self, box):
        box.make_old_install("claude-code", "codex")
        target = box.install_dir / "tracing" / "claude_code" / "skills" / "x"
        link = box.root / "other-project" / ".agents" / "skills" / "x"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        result = box.run("codex")
        assert result.returncode == 0, result.stderr
        assert (link / "SKILL.md").read_text() == "x"

    @pytest.mark.parametrize("failing", ["claude", "codex"])
    def test_failed_setup_leaves_the_old_install_intact(self, box, failing):
        box.make_old_install("claude-code", "codex")
        result = box.run("claude", STUB_SETUP_FAIL=failing)
        assert result.returncode == 1
        for rel in OLD_TREE + KEPT + ["venv/bin/python"]:
            assert (box.install_dir / rel).exists(), rel

    def test_copilot_keeps_the_venv_its_repo_hooks_run(self, box):
        """Copilot's hooks are per repo, so setup in the current folder can't move them."""
        box.make_old_install("claude-code", "copilot")
        result = box.run("claude")
        assert result.returncode == 0, result.stderr
        assert _setups(box) == ["setup claude --non-interactive"]
        assert (box.install_dir / "venv" / "bin" / "python").exists()
        assert "setup copilot" in result.stdout + result.stderr

    def test_unreadable_harness_list_keeps_the_old_install(self, box):
        box.make_old_install()
        assert box.run("claude", STUB_LIST_FAIL="1").returncode == 1
        assert (box.install_dir / "venv" / "bin" / "python").exists()

    def test_malformed_registration_keeps_venv_until_it_can_be_checked(self, box):
        box.make_old_install("claude-code")
        hooks = box.home / ".cursor" / "hooks.json"
        hooks.parent.mkdir()
        secret = "private-prompt-and-credential-example"
        malformed = '{"command": "' + box.old_hook.replace("kiro", "cursor") + '", "secret": "' + secret
        hooks.write_text(malformed)
        config = (box.install_dir / "config.json").read_bytes()

        result = box.run("update")
        assert result.returncode == 1
        assert str(hooks) in result.stderr
        assert secret not in result.stdout + result.stderr
        assert hooks.read_text() == malformed
        assert (box.install_dir / "config.json").read_bytes() == config
        assert (box.install_dir / "venv/bin/python").exists()

        unrelated = {"command": "echo user-hook"}
        hooks.write_text(json.dumps({"hooks": {"stop": [unrelated]}}))
        result = box.run("update")
        assert result.returncode == 0, result.stderr
        assert not (box.install_dir / "venv").exists()
        assert json.loads(hooks.read_text())["hooks"]["stop"] == [unrelated]

    @pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root bypasses file permissions")
    @pytest.mark.parametrize("unreadable", ["file", "directory"])
    def test_unreadable_registration_keeps_old_venv(self, box, unreadable):
        box.make_old_install("claude-code")
        agents = box.home / ".kiro" / "agents"
        agents.mkdir(parents=True)
        hooks = agents / "custom.json"
        hooks.write_text(json.dumps({"command": box.old_hook}))
        blocked = hooks if unreadable == "file" else agents
        blocked.chmod(0)
        try:
            result = box.run("update")
        finally:
            blocked.chmod(0o600 if unreadable == "file" else 0o700)
        assert result.returncode == 1
        assert str(blocked) in result.stderr
        assert (box.install_dir / "venv/bin/python").exists()
        assert json.loads(hooks.read_text())["command"] == box.old_hook

    def test_invalid_utf8_registration_keeps_old_venv(self, box):
        box.make_old_install("claude-code")
        hooks = box.home / ".cursor" / "hooks.json"
        hooks.parent.mkdir()
        hooks.write_bytes(b'{"hooks": "\xff"}')
        result = box.run("update")
        assert result.returncode == 1
        assert str(hooks) in result.stderr
        assert (box.install_dir / "venv/bin/python").exists()

    def test_unrecognized_plugin_keeps_old_venv(self, box):
        box.make_old_install("claude-code")
        plugin = box.home / ".config/opencode/plugin/arize-tracing.ts"
        plugin.parent.mkdir(parents=True)
        plugin.write_text("export const customPlugin = true;\n")
        result = box.run("update")
        assert result.returncode == 1
        assert str(plugin) in result.stderr
        assert (box.install_dir / "venv/bin/python").exists()
        assert plugin.read_text() == "export const customPlugin = true;\n"

    def test_old_plugin_keeps_venv_and_current_plugin_allows_retry(self, box):
        box.make_old_install("claude-code")
        plugin = box.home / ".config/opencode/plugin/arize-tracing.ts"
        plugin.parent.mkdir(parents=True)
        plugin.write_text((REPO / "tracing/opencode/plugin/arize-tracing.ts").read_text())
        result = box.run("update")
        assert result.returncode == 0, result.stderr
        assert str(plugin) in result.stdout
        assert (box.install_dir / "venv/bin/python").exists()

        plugin.write_text(
            'function binaryPath(): string {\n  return "/tmp/arize-harness"\n}\n'
            'spawn(binaryPath(), ["hook", "opencode", "stop"])\n'
        )
        result = box.run("update")
        assert result.returncode == 0, result.stderr
        assert not (box.install_dir / "venv").exists()

    def test_legacy_yaml_config_is_converted_before_listing(self, box):
        """Without this, update lists no harnesses and deletes the venv their hooks run."""
        box.make_old_install()
        (box.install_dir / "config.json").unlink()
        (box.install_dir / "config.yaml").write_text("harnesses:\n  claude-code:\n    project_name: p\n")
        result = box.run("update")
        assert result.returncode == 0, result.stderr
        assert _setups(box) == ["setup claude-code --non-interactive"]
        assert "claude-code" in json.loads((box.install_dir / "config.json").read_text())["harnesses"]
        assert not (box.install_dir / "venv").exists()

    def test_custom_kiro_agents_are_moved_before_the_venv_goes(self, box):
        box.make_old_install("kiro")
        agents = box.home / ".kiro" / "agents"
        agents.mkdir(parents=True)
        (agents / "custom-agent.json").write_text(json.dumps({"hooks": {"agentSpawn": [{"command": box.old_hook}]}}))
        result = box.run("update")
        assert result.returncode == 0, result.stderr
        assert _setups(box) == ["setup kiro --non-interactive", "setup kiro --non-interactive"]
        assert box.old_hook not in (agents / "custom-agent.json").read_text()
        assert (agents / "arize-traced.json").exists()
        assert not (box.install_dir / "venv").exists()

    def test_failed_kiro_agent_setup_keeps_the_old_install(self, box):
        box.make_old_install("claude-code")
        agents = box.home / ".kiro" / "agents"
        agents.mkdir(parents=True)
        (agents / "custom-agent.json").write_text(json.dumps({"hooks": {"agentSpawn": [{"command": box.old_hook}]}}))
        result = box.run("update", STUB_SETUP_FAIL="kiro")
        assert result.returncode == 1
        assert "kiro:custom-agent" in result.stderr
        assert (box.install_dir / "venv" / "bin" / "python").exists()

    def test_hooks_still_on_the_venv_keep_it(self, box):
        """Cursor hooks with no config entry: setup can't know to move them."""
        box.make_old_install("claude-code")
        hooks = box.home / ".cursor" / "hooks.json"
        hooks.parent.mkdir()
        hooks.write_text(json.dumps({"hooks": {"stop": [{"command": box.old_hook.replace("kiro", "cursor")}]}}))
        result = box.run("claude")
        assert result.returncode == 0, result.stderr
        assert (box.install_dir / "venv" / "bin" / "python").exists()
        assert str(hooks) in result.stdout + result.stderr

    def test_running_the_old_saved_copy_names_what_to_use_instead(self, box):
        box.make_old_install("claude-code")
        saved = box.install_dir / "install.sh"
        saved.write_bytes(INSTALL_SH.read_bytes())
        result = box.run("update", script=saved)
        assert result.returncode == 0, result.stderr
        assert not saved.exists()
        assert "arize-harness status" in result.stdout + result.stderr

    def test_update_migrates_too(self, box):
        box.make_old_install("claude-code")
        assert box.run("update").returncode == 0
        assert _setups(box) == ["setup claude-code --non-interactive"]
        assert not (box.install_dir / "venv").exists()


# ---------------------------------------------------------------------------
# status / uninstall / update
# ---------------------------------------------------------------------------


class TestStatus:
    def test_forwards_to_the_uv_tool(self, box):
        box.install_uv_tool()
        assert box.run("status", "--json").returncode == 0
        assert box.calls()[-1] == f"arize-harness[{box.tool_link}] status --json"

    def test_forwards_to_an_unmigrated_old_venv(self, box):
        box.make_old_install()
        assert box.run("status").returncode == 0
        assert "venv-python -m core.setup.status" in box.calls()

    def test_forwards_to_pipx(self, box):
        box.make_pipx_install()
        assert box.run("status").returncode == 0
        assert box.calls()[-1].endswith("] status")

    def test_nothing_installed_exits_1(self, box):
        result = box.run("status")
        assert result.returncode == 1
        assert "Nothing installed" in result.stderr


class TestUninstall:
    def test_one_harness_forwards(self, box):
        box.install_uv_tool()
        assert box.run("uninstall", "codex").returncode == 0
        assert box.calls()[-1] == f"arize-harness[{box.tool_link}] uninstall codex"

    def test_full_wipe_removes_everything_and_the_uv_tool(self, box):
        box.install_uv_tool()
        assert box.run("uninstall").returncode == 0
        assert f"arize-harness[{box.tool_link}] uninstall --all" in box.calls()
        assert box.calls()[-1] == "uv tool uninstall coding-harness-tracing"
        assert not box.tool_link.exists()
        assert not box.install_dir.exists()

    def test_old_install_full_wipe_uninstalls_each_harness_first(self, box):
        box.make_old_install("claude-code", "codex")
        assert box.run("uninstall", "--confirm-legacy-hooks-cleaned").returncode == 0
        venv_calls = [c for c in box.calls() if c.startswith("venv-python -m")]
        assert venv_calls == [
            "venv-python -m tracing.claude_code.install uninstall",
            "venv-python -m tracing.codex.install uninstall",
            "venv-python -m core.setup.wipe",
        ]
        assert not box.install_dir.exists()

    def test_retained_venv_blocks_full_uninstall_until_hooks_are_cleaned(self, box):
        box.make_old_install("claude-code", "copilot")
        assert box.run("claude").returncode == 0
        repo = box.root / "other-repo" / ".github" / "hooks"
        repo.mkdir(parents=True)
        hooks = repo / "hooks.json"
        hooks.write_text(json.dumps({"command": str(box.install_dir / "venv/bin/arize-hook-copilot-stop")}))
        before_config = (box.install_dir / "config.json").read_bytes()
        box.log.write_text("")

        result = box.run("uninstall")
        assert result.returncode == 1
        assert "uninstall copilot" in result.stderr
        assert "--confirm-legacy-hooks-cleaned" in result.stderr
        assert (box.install_dir / "config.json").read_bytes() == before_config
        assert (box.install_dir / "venv/bin/python").exists()
        assert box.tool_link.exists()
        assert hooks.exists()
        assert not any(" uninstall" in call for call in box.calls())

        # A per-repo cleanup may remove the shared Copilot inventory entry.
        box.configure("claude-code")
        assert box.run("uninstall").returncode == 1
        assert (box.install_dir / "venv/bin/python").exists()
        hooks.unlink()
        result = box.run("uninstall", "--confirm-legacy-hooks-cleaned")
        assert result.returncode == 0, result.stderr
        assert not box.install_dir.exists()
        assert not box.tool_link.exists()

    @pytest.mark.parametrize("args", [("status",), ("update",), ("uninstall", "copilot")])
    def test_cleanup_confirmation_only_applies_to_full_uninstall(self, box, args):
        assert box.run(*args, "--confirm-legacy-hooks-cleaned").returncode == 2

    @pytest.mark.parametrize("args", [("uninstall",), ("uninstall", "claude")])
    def test_nothing_installed_exits_1(self, box, args):
        result = box.run(*args)
        assert result.returncode == 1
        assert "Nothing installed" in result.stderr


class TestUpdate:
    def test_upgrades_then_sets_up_every_configured_harness(self, box):
        box.install_uv_tool()
        box.configure("claude-code", "cursor", "copilot")
        assert box.run("update").returncode == 0
        assert "uv tool upgrade coding-harness-tracing" in box.calls()
        assert _uv_installs(box) == []
        assert _setups(box) == ["setup claude-code --non-interactive", "setup cursor --non-interactive"]

    def test_update_to_a_version_reinstalls(self, box):
        box.install_uv_tool()
        assert box.run("update", "--version", "0.2.0").returncode == 0
        assert _uv_installs(box) == ["uv tool install --upgrade coding-harness-tracing==0.2.0"]

    def test_update_from_a_wheel_dir(self, box, tmp_path):
        box.install_uv_tool()
        wheels = tmp_path / "wheels"
        wheels.mkdir()
        (wheels / "coding_harness_tracing-0.2.0-py3-none-any.whl").write_text("")
        assert box.run("update", "--wheel-dir", str(wheels)).returncode == 0
        assert "--offline" in _uv_installs(box)[0]

    def test_pipx_install_exits_1_with_its_upgrade_step(self, box):
        box.make_pipx_install()
        result = box.run("update")
        assert result.returncode == 1
        assert "pipx upgrade coding-harness-tracing" in result.stderr
        assert _uv_installs(box) == []

    def test_nothing_installed_exits_1(self, box):
        result = box.run("update")
        assert result.returncode == 1
        assert "Nothing installed" in result.stderr
