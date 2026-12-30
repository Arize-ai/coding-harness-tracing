"""Tests for ``arize-harness setup | uninstall | status | update | --version`` (core/setup/commands.py).

End-to-end cases run ``python -m core.cli`` in a subprocess with ``HOME`` set to
a temp dir, because ``core.setup`` resolves its paths from ``Path.home()`` at
import. Branches that would run pip or git are tested in-process with those
calls replaced, so nothing here reaches the network or the real ``HOME``.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from core import cli, install_table, runtime
from core.constants import HARNESSES
from core.setup import commands, runner
from tests._install_type import PERSISTENT_PYTHONPATH
from tests._pyproject import REPO_ROOT

INSTALL_SH = REPO_ROOT / "install.sh"
POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="needs bash and a POSIX getpass fallback")

ARIZE_CREDS = "ARIZE_API_KEY=test-key\nARIZE_SPACE_ID=test-space\n"
# Answers for a fresh interactive install: backend menu, API key, space ID,
# OTLP endpoint, user ID, project name, then five content-logging questions.
INTERACTIVE_ARIZE = "2\ntest-key\ntest-space\n\n\n\n\n\n\n\n\n"
# The same answers with --backend given, which skips the menu.
INTERACTIVE_ARIZE_NO_MENU = INTERACTIVE_ARIZE[2:]
BACKEND_MENU = "Which backend do you want to use?"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _home(tmp_path: Path, name: str = "home") -> Path:
    """A throwaway HOME where Claude Code and Codex look installed, so no "install anyway?" prompt appears."""
    home = tmp_path / name
    for sub in (".claude", ".codex"):
        (home / sub).mkdir(parents=True)
    return home


def _env(home: Path, **extra: str) -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("ARIZE_", "PHOENIX_", "OTEL_", "PIP_"))
        and k not in ("CODEX_HOME", "DEVIN_PROJECT_DIR", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")
    }
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "PYTHONPATH": PERSISTENT_PYTHONPATH,
            "NO_COLOR": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
        }
    )
    env.update(extra)
    return env


def _run(home: Path, cmd: List[str], stdin: str = "", **extra_env: str) -> subprocess.CompletedProcess:
    # A new session has no controlling terminal, so getpass reads the answers
    # from stdin instead of waiting on the developer's /dev/tty.
    return subprocess.run(
        cmd,
        input=stdin,
        capture_output=True,
        text=True,
        cwd=home,
        env=_env(home, **extra_env),
        timeout=120,
        check=False,
        start_new_session=os.name != "nt",
    )


def _cli(home: Path, *args: str, stdin: str = "", **extra_env: str) -> subprocess.CompletedProcess:
    return _run(home, [sys.executable, "-m", "core.cli", *args], stdin, **extra_env)


def _install_sh_install(home: Path, harness: str, stdin: str = "", **extra_env: str) -> None:
    """What ``install.sh <harness>`` runs once the package is in its venv: migrate, then the harness's install.py."""
    for cmd in (
        [sys.executable, "-m", "core.config", "migrate"],
        [sys.executable, str(REPO_ROOT / "tracing" / harness / "install.py"), "install"],
    ):
        result = _run(home, cmd, stdin if "install.py" in cmd[1] else "", **extra_env)
        assert result.returncode == 0, result.stdout + result.stderr


def _fake_venv(home: Path) -> None:
    """A ``~/.arize/harness/venv/bin/python`` for install.sh that runs this test's interpreter."""
    bin_dir = home / ".arize" / "harness" / "venv" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    python = bin_dir / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)


def _snapshot(home: Path) -> Dict[str, str]:
    """Compare installed files, excluding the CLI's operation lock."""
    files = {}
    for path in sorted(home.rglob("*")):
        if path == home / ".arize" / "tracing-setup.lock":
            continue
        if path.is_file() and "__pycache__" not in path.parts:
            files[path.relative_to(home).as_posix()] = path.read_text(errors="replace").replace(str(home), "<HOME>")
    return files


def creds_env(text: str = ARIZE_CREDS) -> Dict[str, str]:
    """``KEY=value`` lines as environment variables for a subprocess."""
    return dict(line.split("=", 1) for line in text.splitlines() if line.strip())


def _config(home: Path) -> dict:
    return json.loads((home / ".arize" / "harness" / "config.json").read_text())


# ---------------------------------------------------------------------------
# Installer table
# ---------------------------------------------------------------------------


class TestInstallerTable:
    def test_every_install_py_is_in_the_table(self) -> None:
        on_disk = {f"tracing.{path.parent.name}.install" for path in (REPO_ROOT / "tracing").glob("*/install.py")}
        in_table = {installer.module for installer in install_table.INSTALLERS.values()}
        assert on_disk == in_table

    def test_keys_are_the_harnesses_keys(self) -> None:
        assert list(install_table.INSTALLERS) == list(HARNESSES)

    @pytest.mark.parametrize("key", list(install_table.INSTALLERS))
    def test_each_entry_loads_and_names_its_config_key(self, key) -> None:
        module = install_table.load(key)
        assert callable(module.install) and callable(module.uninstall)
        package = install_table.INSTALLERS[key].module.rsplit(".", 1)[0]
        constants = __import__(f"{package}.constants", fromlist=["HARNESS_NAME"])
        assert constants.HARNESS_NAME == key

    @pytest.mark.parametrize("key", list(install_table.INSTALLERS))
    def test_detection_values_match_the_harness_constants(self, key) -> None:
        package = install_table.INSTALLERS[key].module.rsplit(".", 1)[0]
        constants = __import__(f"{package}.constants", fromlist=["*"])
        expected = (getattr(constants, "HARNESS_HOME", None), getattr(constants, "HARNESS_BIN", None))
        if expected == (None, None):
            assert install_table.detection_values(key) is None
        else:
            assert install_table.detection_values(key) == expected

    def test_harnesses_without_detection_values(self) -> None:
        undetected = {key for key in install_table.INSTALLERS if install_table.detection_values(key) is None}
        assert undetected == {"antigravity", "copilot", "gemini"}

    def test_claude_alias(self) -> None:
        assert install_table.resolve("claude") == "claude-code"
        assert install_table.resolve("claude-code") == "claude-code"
        assert install_table.resolve("nope") is None


# ---------------------------------------------------------------------------
# setup: same result as install.sh <harness>
# ---------------------------------------------------------------------------


@POSIX_ONLY
class TestSetupMatchesInstallSh:
    @pytest.mark.parametrize("name, harness_dir", [("claude", "claude_code"), ("codex", "codex")])
    def test_non_interactive(self, name, harness_dir, tmp_path) -> None:
        legacy, new = _home(tmp_path, "legacy"), _home(tmp_path, "new")
        for home in (legacy, new):
            creds = creds_env()
        env = {"ARIZE_NONINTERACTIVE": "1"}
        _install_sh_install(legacy, harness_dir, **creds, **env)
        result = _cli(new, "setup", name, "--non-interactive", **creds)
        assert result.returncode == 0, result.stdout + result.stderr

        assert _snapshot(new) == _snapshot(legacy)
        assert _config(new)["harnesses"][install_table.resolve(name)]["target"] == "arize"

    def test_non_interactive_from_environment(self, tmp_path) -> None:
        legacy, new = _home(tmp_path, "legacy"), _home(tmp_path, "new")
        creds = {"ARIZE_API_KEY": "env-key", "ARIZE_SPACE_ID": "env-space"}
        _install_sh_install(legacy, "claude_code", ARIZE_NONINTERACTIVE="1", **creds)
        result = _cli(new, "setup", "claude", "-y", **creds)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _snapshot(new) == _snapshot(legacy)

    @pytest.mark.parametrize("name, harness_dir", [("claude", "claude_code"), ("codex", "codex")])
    def test_interactive(self, name, harness_dir, tmp_path) -> None:
        legacy, new = _home(tmp_path, "legacy"), _home(tmp_path, "new")
        _install_sh_install(legacy, harness_dir, INTERACTIVE_ARIZE)
        result = _cli(new, "setup", name, stdin=INTERACTIVE_ARIZE)
        assert result.returncode == 0, result.stdout + result.stderr

        assert _snapshot(new) == _snapshot(legacy)
        entry = _config(new)["harnesses"][install_table.resolve(name)]
        assert (entry["target"], entry["api_key"], entry["space_id"]) == ("arize", "test-key", "test-space")


# ---------------------------------------------------------------------------
# setup --backend
# ---------------------------------------------------------------------------


@POSIX_ONLY
class TestBackendFlag:
    def test_interactive_skips_only_the_backend_menu(self, tmp_path) -> None:
        home = _home(tmp_path)
        result = _cli(home, "setup", "claude", "--backend", "arize", stdin=INTERACTIVE_ARIZE_NO_MENU)
        assert result.returncode == 0, result.stdout + result.stderr
        assert BACKEND_MENU not in result.stdout
        # The credential prompts still ran and took the answers.
        entry = _config(home)["harnesses"]["claude-code"]
        assert (entry["target"], entry["api_key"], entry["space_id"]) == ("arize", "test-key", "test-space")

    def test_interactive_still_offers_copy_from(self, tmp_path) -> None:
        home = _home(tmp_path)
        creds = creds_env()
        first = _cli(home, "setup", "codex", "-y", **creds)
        assert first.returncode == 0, first.stdout + first.stderr

        # Copy from codex (1), then user ID and project name.
        result = _cli(home, "setup", "claude", "--backend", "arize", stdin="1\n\n\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert BACKEND_MENU not in result.stdout
        assert "Found existing harnesses using Arize AX" in result.stdout
        assert _config(home)["harnesses"]["claude-code"]["space_id"] == "test-space"

    def test_non_interactive_settles_an_ambiguous_environment(self, tmp_path) -> None:
        home = _home(tmp_path)
        creds = creds_env(ARIZE_CREDS + "PHOENIX_ENDPOINT=http://phoenix.test:6006\n")
        ambiguous = _cli(home, "setup", "claude", "-y", **creds)
        assert ambiguous.returncode != 0
        assert "backend is ambiguous" in ambiguous.stderr

        result = _cli(home, "setup", "claude", "-y", "--backend", "phoenix", **creds)
        assert result.returncode == 0, result.stdout + result.stderr
        entry = _config(home)["harnesses"]["claude-code"]
        assert (entry["target"], entry["endpoint"]) == ("phoenix", "http://phoenix.test:6006")

    @pytest.mark.parametrize("mode", [[], ["--non-interactive"]])
    def test_invalid_value_is_an_error_and_changes_nothing(self, mode, tmp_path) -> None:
        home = _home(tmp_path)
        before = _snapshot(home)
        result = _cli(home, "setup", "claude", "--backend", "datadog", *mode, stdin=INTERACTIVE_ARIZE)
        assert result.returncode == 2
        assert "invalid choice: 'datadog'" in result.stderr
        assert _snapshot(home) == before

    def test_interactive_already_configured_keeps_the_saved_backend(self, tmp_path) -> None:
        home = _home(tmp_path)
        creds = creds_env("PHOENIX_ENDPOINT=http://phoenix.test:6006\n")
        first = _cli(home, "setup", "claude", "-y", **creds)
        assert first.returncode == 0, first.stdout + first.stderr

        result = _cli(home, "setup", "claude", "--backend", "arize", stdin="\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "claude-code is already configured for phoenix; keeping it and ignoring --backend arize" in result.stderr
        assert BACKEND_MENU not in result.stdout
        assert _config(home)["harnesses"]["claude-code"]["target"] == "phoenix"

    def test_non_interactive_replaces_the_saved_backend(self, tmp_path) -> None:
        home = _home(tmp_path)
        phoenix = creds_env("PHOENIX_ENDPOINT=http://phoenix.test:6006\n")
        first = _cli(home, "setup", "claude", "-y", **phoenix)
        assert first.returncode == 0, first.stdout + first.stderr

        arize = creds_env("ARIZE_API_KEY=k\nARIZE_SPACE_ID=s\nARIZE_OTLP_ENDPOINT=otlp.test:443\n")
        result = _cli(home, "setup", "claude", "--backend", "arize", "-y", **arize)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ignoring --backend" not in result.stdout + result.stderr
        entry = _config(home)["harnesses"]["claude-code"]
        assert (entry["target"], entry["endpoint"], entry["api_key"], entry["space_id"]) == (
            "arize",
            "otlp.test:443",
            "k",
            "s",
        )


class TestPromptBackend:
    """``prompt_backend`` skips the menu whenever ARIZE_BACKEND is set, interactive or not."""

    def test_interactive_with_backend_asks_for_credentials_but_not_the_backend(self, monkeypatch, capsys) -> None:
        from core import setup

        monkeypatch.setenv("ARIZE_BACKEND", "phoenix")
        answers = iter(["http://phoenix.test:6006"])
        monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
        monkeypatch.setattr(setup, "getpass", lambda prompt="": "phx-key")
        assert setup.prompt_backend() == ("phoenix", {"endpoint": "http://phoenix.test:6006", "api_key": "phx-key"})
        assert BACKEND_MENU not in capsys.readouterr().out

    def test_interactive_without_backend_shows_the_menu(self, monkeypatch, capsys) -> None:
        from core import setup

        answers = iter(["1", ""])
        monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
        monkeypatch.setattr(setup, "getpass", lambda prompt="": "")
        assert setup.prompt_backend()[0] == "phoenix"
        assert BACKEND_MENU in capsys.readouterr().out

    def test_interactive_with_invalid_backend_exits(self, monkeypatch) -> None:
        from core import setup

        monkeypatch.setenv("ARIZE_BACKEND", "datadog")
        monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("prompted"))
        with pytest.raises(SystemExit) as exc:
            setup.prompt_backend()
        assert exc.value.code == 1


# ---------------------------------------------------------------------------
# setup: --with-skills, the harness menu, and argument errors (in-process)
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_installers(monkeypatch, tmp_path):
    """Replace every installer with a recorder; returns {key: [calls]}.

    claude-code takes with_skills, gemini takes nothing, kiro also takes
    agent_name, like the real ones.
    """
    calls: Dict[str, list] = {}
    installers = {}

    def module_for(key: str, signature: str) -> types.ModuleType:
        module = types.ModuleType(f"fake_install_{key.replace('-', '_')}")
        namespace: dict = {"calls": calls.setdefault(key, []), "key": key}
        exec(
            f"def install({signature}):\n    calls.append(('install', dict(locals())))\n"
            "def uninstall():\n    calls.append(('uninstall', {}))\n",
            namespace,
        )
        module.install = namespace["install"]  # type: ignore[attr-defined]
        module.uninstall = namespace["uninstall"]  # type: ignore[attr-defined]
        return module

    for key in install_table.INSTALLERS:
        signature = "with_skills=False"
        if key in ("gemini", "copilot", "antigravity"):
            signature = ""
        elif key == "kiro":
            signature = "with_skills=False, agent_name=None"
        module = module_for(key, signature)
        monkeypatch.setitem(sys.modules, module.__name__, module)
        installers[key] = install_table.Installer(module.__name__, None)
    monkeypatch.setattr(install_table, "INSTALLERS", installers)
    monkeypatch.setattr(commands, "INSTALL_DIR", tmp_path / ".arize" / "harness")
    monkeypatch.setattr(commands, "migrate_yaml_config", lambda: False)
    monkeypatch.setattr(commands, "load_config", lambda: {})
    monkeypatch.setattr(commands, "preflight_backend_replacement", lambda key, quiet=False: None)
    return calls


class TestWithSkills:
    @POSIX_ONLY
    def test_real_setup_migrates_existing_link_without_flag(self, tmp_path) -> None:
        home = _home(tmp_path)
        old = home / ".arize/harness/tracing/claude_code/skills/manage-claude-code-tracing"
        old.mkdir(parents=True)
        (old / "SKILL.md").write_text("old skill")
        link = home / ".agents/skills/manage-claude-code-tracing"
        link.parent.mkdir(parents=True)
        link.symlink_to(old)
        result = _cli(home, "setup", "claude", "-y", **creds_env())
        assert result.returncode == 0, result.stdout + result.stderr
        assert not link.is_symlink()
        assert (link / "SKILL.md").read_bytes() == (
            REPO_ROOT / "tracing/claude_code/skills/manage-claude-code-tracing/SKILL.md"
        ).read_bytes()
        assert (old / "SKILL.md").read_text() == "old skill"

    @POSIX_ONLY
    @pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root bypasses directory permissions")
    def test_real_setup_failure_preserves_existing_link(self, tmp_path) -> None:
        home = _home(tmp_path)
        old = home / ".arize/harness/tracing/claude_code/skills/manage-claude-code-tracing"
        old.mkdir(parents=True)
        (old / "SKILL.md").write_text("old skill")
        link = home / ".agents/skills/manage-claude-code-tracing"
        link.parent.mkdir(parents=True)
        link.symlink_to(old)
        link.parent.chmod(0o555)
        try:
            result = _cli(home, "setup", "claude", "-y", **creds_env())
        finally:
            link.parent.chmod(0o755)
        assert result.returncode != 0
        assert "cannot replace" in result.stderr
        assert link.is_symlink()
        assert (link / "SKILL.md").read_text() == "old skill"

    def test_reaches_an_installer_that_takes_it(self, fake_installers) -> None:
        assert cli.main(["setup", "claude", "--with-skills", "-y"]) == 0
        assert fake_installers["claude-code"] == [("install", {"with_skills": True})]

    def test_warns_and_completes_for_an_installer_that_does_not(self, fake_installers, capsys) -> None:
        assert cli.main(["setup", "gemini", "--with-skills", "-y"]) == 0
        assert fake_installers["gemini"] == [("install", {})]
        captured = capsys.readouterr()
        assert "gemini has no skills to install; ignoring --with-skills" in captured.err
        assert "Setup complete!" in captured.out

    def test_kiro_never_gets_an_agent_name(self, fake_installers) -> None:
        assert cli.main(["setup", "kiro", "--with-skills", "-y"]) == 0
        assert fake_installers["kiro"] == [("install", {"with_skills": True, "agent_name": None})]

    def test_without_the_flag_installers_get_their_defaults(self, fake_installers) -> None:
        assert cli.main(["setup", "claude", "-y"]) == 0
        assert fake_installers["claude-code"] == [("install", {"with_skills": False})]

    def test_real_installers_accepting_with_skills(self) -> None:
        takes = {
            key
            for key in install_table.INSTALLERS
            if "with_skills" in inspect.signature(install_table.load(key).install).parameters
        }
        assert takes == set(install_table.INSTALLERS) - {"antigravity", "copilot", "gemini"}


class TestSetupMenu:
    @pytest.fixture
    def detected(self, monkeypatch):
        monkeypatch.setattr(
            commands, "is_harness_installed", lambda home_subdir=None, bin_name=None: home_subdir == ".claude"
        )

    def _answer(self, monkeypatch, text: Optional[str]) -> None:
        def fake_input(prompt=""):
            print(prompt, end="")
            if text is None:
                raise EOFError
            return text

        monkeypatch.setattr("builtins.input", fake_input)

    def test_lists_every_harness_with_its_detection_mark(self, fake_installers, detected, monkeypatch, capsys):
        monkeypatch.setattr(
            install_table,
            "detection_values",
            lambda key: None if key in ("antigravity", "copilot", "gemini") else (f".{key}", key),
        )
        monkeypatch.setattr(
            commands, "is_harness_installed", lambda home_subdir=None, bin_name=None: home_subdir == ".claude-code"
        )
        self._answer(monkeypatch, "codex")
        assert cli.main(["setup"]) == 0
        lines = {line.split()[0]: line for line in capsys.readouterr().out.splitlines() if line.startswith("  ")}
        assert set(lines) == set(HARNESSES)
        assert lines["claude-code"].endswith(" detected") and "(claude)" in lines["claude-code"]
        assert lines["codex"].endswith(" not detected")
        for key in ("antigravity", "copilot", "gemini"):
            assert lines[key].endswith("not detected automatically")

    def test_sets_up_each_comma_separated_name_in_order(self, fake_installers, detected, monkeypatch) -> None:
        order: List[str] = []
        monkeypatch.setattr(commands, "_setup_one", lambda key, with_skills, backend: order.append(key) or True)
        self._answer(monkeypatch, " codex, claude ,cursor")
        assert cli.main(["setup"]) == 0
        assert order == ["codex", "claude-code", "cursor"]

    @pytest.mark.parametrize("answer", ["codex,nope", "", None])
    def test_bad_answer_is_a_usage_error_and_sets_up_nothing(self, answer, fake_installers, detected, monkeypatch):
        self._answer(monkeypatch, answer)
        with pytest.raises(SystemExit) as exc:
            cli.main(["setup"])
        assert exc.value.code == 2
        assert all(not calls for calls in fake_installers.values())

    def test_non_interactive_without_a_name_is_an_error(self, fake_installers, monkeypatch, capsys) -> None:
        monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("prompted"))
        with pytest.raises(SystemExit) as exc:
            cli.main(["setup", "--non-interactive"])
        assert exc.value.code == 2
        assert "needs a harness name" in capsys.readouterr().err

    @pytest.mark.parametrize("args", [["setup", "nope"], ["uninstall", "nope"], ["setup", "claude", "extra"]])
    def test_unknown_harness_exits_2(self, args, fake_installers, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            cli.main(args)
        assert exc.value.code == 2
        assert all(not calls for calls in fake_installers.values())


# ---------------------------------------------------------------------------
# uninstall
# ---------------------------------------------------------------------------


@pytest.fixture
def install_state(monkeypatch):
    """Control the install type seen by uninstall/update; defaults to a POSIX ~/.arize/harness/venv install."""
    state = types.SimpleNamespace(binary=False, venv=True, windows=False)
    monkeypatch.setattr(commands, "is_binary", lambda: state.binary)
    monkeypatch.setattr(commands, "running_from_install_venv", lambda: state.venv)
    monkeypatch.setattr(commands, "on_windows", lambda: state.windows)
    return state


class _Wiped(list):
    """Records each ``wipe_shared_runtime`` call and its keyword arguments."""

    def __init__(self) -> None:
        super().__init__()
        self.kwargs: List[dict] = []


class TestUninstall:
    @pytest.fixture
    def wipe(self, monkeypatch, fake_installers):
        # Never import the real core.setup.wipe here: it binds INSTALL_DIR at
        # import, so importing it in this process before a test that patches
        # core.setup.INSTALL_DIR would point that test's wipe at the real HOME.
        wiped = _Wiped()

        def fake_wipe(**kwargs):
            wiped.append(True)
            wiped.kwargs.append(kwargs)

        fake = types.ModuleType("core.setup.wipe")
        fake.wipe_shared_runtime = fake_wipe  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "core.setup.wipe", fake)
        monkeypatch.setattr(commands, "list_installed_harnesses", lambda: ["claude-code", "codex", "bogus"])
        return wiped

    def test_no_harness_and_no_all_refuses(self, wipe, fake_installers, install_state, capsys) -> None:
        assert cli.main(["uninstall"]) != 0
        assert "Nothing was changed" in capsys.readouterr().err
        assert not wipe and all(not calls for calls in fake_installers.values())

    def test_harness_and_all_together_is_an_error(self, wipe, fake_installers, install_state) -> None:
        with pytest.raises(SystemExit) as exc:
            cli.main(["uninstall", "claude", "--all"])
        assert exc.value.code == 2
        assert not wipe

    @pytest.mark.parametrize(
        "binary, venv, windows", [(False, True, False), (True, False, True), (False, False, True), (False, True, True)]
    )
    def test_one_harness_works_on_every_install_type(
        self, binary, venv, windows, wipe, fake_installers, install_state
    ) -> None:
        install_state.binary, install_state.venv, install_state.windows = binary, venv, windows
        assert cli.main(["uninstall", "claude"]) == 0
        assert fake_installers["claude-code"] == [("uninstall", {})]
        assert not wipe

    def test_all_uninstalls_each_harness_then_wipes(self, wipe, fake_installers, install_state, capsys) -> None:
        assert cli.main(["uninstall", "--all"]) == 0
        assert fake_installers["claude-code"] == [("uninstall", {})]
        assert fake_installers["codex"] == [("uninstall", {})]
        assert wipe == [True]
        assert "Unknown harness: bogus (skipping)" in capsys.readouterr().err

    def test_old_venv_requires_cleanup_confirmation_before_full_uninstall(
        self, wipe, fake_installers, install_state, monkeypatch, tmp_path, capsys
    ) -> None:
        old_venv = tmp_path / "venv"
        old_venv.mkdir()
        monkeypatch.setattr(commands, "VENV_DIR", old_venv)
        assert cli.main(["uninstall", "--all"]) == 1
        assert "--confirm-legacy-hooks-cleaned" in capsys.readouterr().err
        assert old_venv.is_dir()
        assert not wipe and all(not calls for calls in fake_installers.values())
        assert cli.main(["uninstall", "--all", "--confirm-legacy-hooks-cleaned"]) == 0
        assert wipe == [True]

    def test_confirmation_is_only_valid_for_full_uninstall(self, wipe, fake_installers, install_state) -> None:
        with pytest.raises(SystemExit) as exc:
            cli.main(["uninstall", "copilot", "--confirm-legacy-hooks-cleaned"])
        assert exc.value.code == 2
        assert not wipe and all(not calls for calls in fake_installers.values())

    @pytest.mark.parametrize("error", [SystemExit(1), PermissionError("hooks.json")])
    def test_all_failing_harness_keeps_state_and_fails(
        self, error, wipe, fake_installers, install_state, monkeypatch, capsys
    ) -> None:
        def boom():
            raise error

        monkeypatch.setattr(install_table.load("claude-code"), "uninstall", boom)
        assert cli.main(["uninstall", "--all"]) == 1
        assert fake_installers["codex"] == [("uninstall", {})]
        assert not wipe
        assert "re-run can retry: claude-code" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "binary, venv, windows", [(True, False, False), (True, False, True), (False, True, True), (False, False, True)]
    )
    def test_all_runs_on_every_install_type(self, binary, venv, windows, wipe, fake_installers, install_state):
        install_state.binary, install_state.venv, install_state.windows = binary, venv, windows
        assert cli.main(["uninstall", "--all"]) == 0
        assert fake_installers["claude-code"] == [("uninstall", {})]
        assert wipe == [True]

    def test_all_keeps_the_running_package(self, wipe, fake_installers, install_state) -> None:
        assert cli.main(["uninstall", "--all"]) == 0
        assert wipe.kwargs == [{"keep_running_package": True, "keep_config": False}]


@POSIX_ONLY
def test_full_uninstall_waits_for_copilot_cleanup_in_each_repo(tmp_path):
    home = _home(tmp_path)
    install = home / ".arize/harness"
    venv = install / "venv"
    venv.mkdir(parents=True)
    config = install / "config.json"
    config.write_text(json.dumps({"harnesses": {"copilot": {"project_name": "copilot"}}}))
    other = {"type": "command", "command": "echo unrelated"}
    old = {"type": "command", "command": str(venv / "bin/arize-hook-copilot-stop")}
    repos = [home / "repo-a", home / "repo-b"]
    for repo in repos:
        hooks = repo / ".github/hooks/hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text(json.dumps({"hooks": {"Stop": [other, old]}}))

    # Prevent the machine-wide macOS config from influencing this subprocess.
    entry = (
        "import sys; from pathlib import Path; import core.config; "
        "core.config.SYSTEM_CONFIG_FILE = Path(sys.argv[1]); "
        "sys.argv = ['arize-harness', *sys.argv[2:]]; "
        "from core.cli import main; raise SystemExit(main())"
    )

    def run(repo, *args):
        return subprocess.run(
            [sys.executable, "-c", entry, str(home / "no-system-config"), *args],
            cwd=repo,
            env=_env(home),
            capture_output=True,
            text=True,
            timeout=30,
        )

    refused = run(repos[0], "uninstall", "--all")
    assert refused.returncode == 1
    assert "--confirm-legacy-hooks-cleaned" in refused.stderr
    assert config.exists() and venv.exists()

    for index, repo in enumerate(repos):
        result = run(repo, "uninstall", "copilot")
        assert result.returncode == 0, result.stdout + result.stderr
        hooks = json.loads((repo / ".github/hooks/hooks.json").read_text())
        assert hooks["hooks"]["Stop"] == [other]
        if index == 0:
            assert run(repo, "uninstall", "--all").returncode == 1
            assert venv.exists()
            assert old in json.loads((repos[1] / ".github/hooks/hooks.json").read_text())["hooks"]["Stop"]

    result = run(repos[0], "uninstall", "--all", "--confirm-legacy-hooks-cleaned")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not install.exists()
    for repo in repos:
        assert json.loads((repo / ".github/hooks/hooks.json").read_text())["hooks"]["Stop"] == [other]


@POSIX_ONLY
@pytest.mark.parametrize(
    "harness,relative_path,failure",
    [
        ("cursor", ".cursor/hooks.json", "malformed"),
        ("claude-code", ".claude/settings.json", "malformed"),
        ("cursor", ".cursor/hooks.json", "unreadable"),
    ],
)
def test_single_uninstall_reports_file_error_and_can_retry(tmp_path, harness, relative_path, failure):
    home = _home(tmp_path)
    result = _cli(home, "setup", harness, "-y", **creds_env())
    assert result.returncode == 0, result.stdout + result.stderr
    registration = home / relative_path
    original = registration.read_bytes()
    runtime_dir = home / ".arize/harness"
    before = _snapshot(runtime_dir)
    if failure == "malformed":
        registration.write_text("not valid JSON")
        result = _cli(home, "uninstall", harness)
        assert registration.read_text() == "not valid JSON"
    else:
        code = f"""
from pathlib import Path
original = Path.read_text
def read_text(path, *args, **kwargs):
    if path == Path.home() / {relative_path!r}:
        raise PermissionError("injected unreadable hook file")
    return original(path, *args, **kwargs)
Path.read_text = read_text
from core import cli
raise SystemExit(cli.main(["uninstall", {harness!r}]))
"""
        result = _run(home, [sys.executable, "-c", code])
        assert registration.read_bytes() == original
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"Cannot uninstall {harness}:" in result.stderr
    assert "Traceback" not in result.stderr
    assert _snapshot(runtime_dir) == before
    registration.write_bytes(original)
    result = _cli(home, "uninstall", harness)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "arize-harness" not in registration.read_text()


@POSIX_ONLY
class TestUninstallMatchesInstallSh:
    def _setup_both(self, tmp_path):
        homes = []
        for name in ("legacy", "new"):
            home = _home(tmp_path, name)
            creds = creds_env()
            for harness in ("claude", "codex"):
                result = _cli(home, "setup", harness, "-y", **creds)
                assert result.returncode == 0, result.stdout + result.stderr
            _fake_venv(home)
            homes.append(home)
        assert _snapshot(homes[0]) == _snapshot(homes[1])
        return homes

    def test_all_matches_install_sh_uninstall(self, tmp_path) -> None:
        legacy, new = self._setup_both(tmp_path)

        old = _run(legacy, ["bash", str(INSTALL_SH), "uninstall"])
        assert old.returncode == 0, old.stdout + old.stderr
        # This interpreter is not ~/.arize/harness/venv: the "other interpreter" case.
        result = _cli(new, "uninstall", "--all")
        assert result.returncode == 0, result.stdout + result.stderr

        assert not (new / ".arize" / "harness").exists()
        assert _snapshot(new) == _snapshot(legacy)
        # The running package is untouched.
        assert Path(sys.executable).exists()
        assert (REPO_ROOT / "core" / "cli.py").is_file()

    def test_no_arguments_changes_nothing(self, tmp_path) -> None:
        _, home = self._setup_both(tmp_path)
        before = _snapshot(home)
        result = _cli(home, "uninstall")
        assert result.returncode != 0
        assert _snapshot(home) == before


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@POSIX_ONLY
class TestStatusMatchesInstallSh:
    @pytest.mark.parametrize("state, code", [("empty", 1), ("healthy", 0), ("hooks-missing", 2)])
    @pytest.mark.parametrize("flags", [[], ["--json"]])
    def test_output_and_exit_code(self, state, code, flags, tmp_path) -> None:
        home = _home(tmp_path)
        _fake_venv(home)
        if state != "empty":
            result = _cli(home, "setup", "claude", "-y", **creds_env())
            assert result.returncode == 0, result.stdout + result.stderr
        if state == "hooks-missing":
            (home / ".claude" / "settings.json").unlink()

        old = _run(home, ["bash", str(INSTALL_SH), "status", *flags])
        new = _cli(home, "status", *flags)
        assert (new.returncode, new.stdout, new.stderr) == (old.returncode, old.stdout, old.stderr)
        assert new.returncode == code

    def test_works_without_the_venv(self, tmp_path) -> None:
        home = _home(tmp_path)
        result = _cli(home, "status", "--json")
        assert result.returncode == 1
        assert json.loads(result.stdout)["harnesses"] == []


# ---------------------------------------------------------------------------
# --version
# ---------------------------------------------------------------------------


class TestTracingSwitch:
    @staticmethod
    def _installed(home):
        runtime = home / ".arize" / "harness"
        settings = runtime / "settings"
        settings.mkdir(parents=True)
        (runtime / "config.json").write_text(
            json.dumps({"harnesses": {key: {} for key in ("claude-code", "codex", "gemini")}})
        )
        (home / ".claude" / "settings.json").write_text(
            json.dumps(
                {"hooks": {"SessionStart": [{"hooks": [{"command": "/test/arize-harness hook claude session-start"}]}]}}
            )
        )
        (home / ".codex" / "config.toml").write_text('notify = ["/test/arize-harness", "hook", "codex", "notify"]\n')
        return settings

    def test_tracing_switch_named_then_all(self, tmp_path):
        home = _home(tmp_path)
        settings = self._installed(home)
        claude = settings / "claude-code.json"
        claude.write_text(json.dumps({"env": {"ARIZE_VERBOSE": "true"}, "custom": {"example": 1}}))

        result = _cli(home, "disable-tracing", "claude-code")
        assert result.returncode == 0, result.stderr
        assert "claude-code: tracing disabled" in result.stdout
        disabled = json.loads(claude.read_text())
        assert disabled["env"] == {"ARIZE_VERBOSE": "true", "ARIZE_TRACE_ENABLED": "false"}
        assert disabled["custom"] == {"example": 1}
        assert not (settings / "codex.json").exists()
        assert _cli(home, "disable-tracing", "claude-code").returncode == 0
        assert json.loads(claude.read_text()) == disabled

        result = _cli(home, "enable-tracing", "--all")
        assert result.returncode == 0, result.stderr
        for name in ("claude-code", "codex"):
            assert f"{name}: tracing enabled" in result.stdout
            assert json.loads((settings / f"{name}.json").read_text())["env"]["ARIZE_TRACE_ENABLED"] == "true"
        assert not (settings / "gemini.json").exists()

    def test_tracing_switch_reports_partial_failure(self, tmp_path):
        home = _home(tmp_path)
        settings = self._installed(home)
        malformed = settings / "codex.json"
        malformed.write_text("broken")
        result = _cli(home, "disable-tracing", "--all")
        assert result.returncode == 1
        assert "claude-code: tracing disabled" in result.stdout
        assert "codex: could not update tracing settings" in result.stderr
        assert malformed.read_text() == "broken"

    def test_tracing_switch_reaches_claude_hooks_with_stale_environment(self, tmp_path):
        home = _home(tmp_path)
        self._installed(home)
        runtime = home / ".arize" / "harness"
        sessions = runtime / "state" / "claude-code"
        assert _cli(home, "disable-tracing", "claude-code").returncode == 0
        for session in ("one", "two"):
            result = _cli(
                home,
                "hook",
                "claude",
                "session-start",
                stdin=json.dumps({"session_id": session}),
                ARIZE_TRACE_ENABLED="true",
            )
            assert result.returncode == 0 and not result.stdout
        assert not list(sessions.glob("state_*.json"))

        assert _cli(home, "enable-tracing", "claude-code").returncode == 0
        result = _cli(
            home,
            "hook",
            "claude",
            "session-start",
            stdin=json.dumps({"session_id": "two"}),
            ARIZE_TRACE_ENABLED="false",
        )
        assert result.returncode == 0, result.stderr
        assert len(list(sessions.glob("state_*.json"))) == 1

    @pytest.mark.parametrize(
        ("targets", "code"), [([], 2), (["claude-code", "--all"], 2), (["claude-code"], 1), (["--all"], 0)]
    )
    def test_tracing_switch_validates_selection(self, tmp_path, targets, code):
        home = _home(tmp_path)
        assert _cli(home, "enable-tracing", *targets).returncode == code
        assert not (home / ".arize" / "harness" / "settings").exists()


class TestVersion:
    # core.version()'s sources and fallback are covered in test_version.py.
    @pytest.mark.parametrize("argv", [["--version"], ["--version", "status"]])
    def test_prints_core_version(self, monkeypatch, capsys, argv) -> None:
        import core

        monkeypatch.setattr(core, "version", lambda: "9.8.7")
        cli.main(argv)
        assert capsys.readouterr().out == "arize-harness 9.8.7\n"

    def test_does_not_import_core_setup(self, tmp_path) -> None:
        code = "import sys; from core import cli; cli.main(['--version']); print('core.setup' in sys.modules)"
        result = _run(_home(tmp_path), [sys.executable, "-c", code])
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[-1] == "False"


# ---------------------------------------------------------------------------
# is_binary
# ---------------------------------------------------------------------------


class TestIsBinary:
    def test_false_under_an_interpreter(self) -> None:
        assert runtime.is_binary() is False

    def test_true_when_nuitka_defines_compiled(self, monkeypatch) -> None:
        monkeypatch.setattr(runtime, "__compiled__", types.SimpleNamespace(), raising=False)
        assert runtime.is_binary() is True

    def test_commands_use_the_runtime_check(self) -> None:
        assert commands.is_binary is runtime.is_binary


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


class TestUpdate:
    """``update`` prints how to update, exits 1, and changes nothing."""

    @pytest.fixture
    def prefix(self, monkeypatch, tmp_path, install_state) -> Path:
        """A fake persistent environment holding the package, outside the old venv."""
        import core

        install_state.venv = False
        env = tmp_path / "env"
        package = env / "lib" / "site-packages" / "core"
        package.mkdir(parents=True)
        monkeypatch.setattr(commands.sys, "prefix", str(env))
        monkeypatch.setattr(runner.sys, "prefix", str(env))
        monkeypatch.setattr(core, "__file__", str(package / "__init__.py"))
        monkeypatch.setattr(runner, "_temp_roots", lambda: [])
        return env

    def _only_err_line(self, capsys) -> str:
        captured = capsys.readouterr()
        assert captured.out == ""
        err = captured.err.strip().splitlines()
        assert len(err) == 1, err
        assert err[0].endswith("Nothing was changed.")
        return err[0]

    def test_uv_tool(self, prefix, capsys) -> None:
        (prefix / "uv-receipt.toml").write_text("")
        assert cli.main(["update"]) == 1
        assert "`uv tool upgrade coding-harness-tracing`" in self._only_err_line(capsys)

    def test_pipx(self, prefix, capsys) -> None:
        (prefix / "pipx_metadata.json").write_text("{}")
        assert cli.main(["update"]) == 1
        assert "`pipx upgrade coding-harness-tracing`" in self._only_err_line(capsys)

    def test_old_venv_says_rerun_install_sh(self, install_state, capsys) -> None:
        assert cli.main(["update"]) == 1
        line = self._only_err_line(capsys)
        assert "re-running install.sh" in line
        assert "install.sh | bash -s -- update`" in line

    def test_windows_venv_says_install_bat_update(self, install_state, capsys) -> None:
        install_state.windows = True
        assert cli.main(["update"]) == 1
        assert "`install.bat update`" in self._only_err_line(capsys)

    @pytest.mark.parametrize("venv, windows", [(True, False), (False, False), (False, True)])
    def test_binary_says_download(self, venv, windows, install_state, capsys) -> None:
        install_state.binary, install_state.venv, install_state.windows = True, venv, windows
        assert cli.main(["update"]) == 1
        assert "download a new arize-harness binary" in self._only_err_line(capsys)

    def test_uvx_prints_the_install_line(self, prefix, monkeypatch, capsys) -> None:
        # uvx runs from uv's cache: no receipt, and an archive-v0 path.
        cache = prefix.parent / "cache" / "archive-v0" / "abc"
        (cache / "lib" / "site-packages" / "core").mkdir(parents=True)
        import core

        monkeypatch.setattr(runner.sys, "prefix", str(cache))
        monkeypatch.setattr(commands.sys, "prefix", str(cache))
        monkeypatch.setattr(core, "__file__", str(cache / "lib" / "site-packages" / "core" / "__init__.py"))
        assert cli.main(["update"]) == 1
        line = self._only_err_line(capsys)
        assert "temporary environment" in line
        assert "uv tool install coding-harness-tracing" in line and "pipx install coding-harness-tracing" in line

    def test_dev_checkout_prints_the_install_line(self, install_state, capsys) -> None:
        install_state.venv = False
        assert cli.main(["update"]) == 1
        line = self._only_err_line(capsys)
        assert "source checkout" in line and "uv tool install coding-harness-tracing" in line

    def test_runs_nothing_and_writes_nothing(self, prefix, monkeypatch, tmp_path) -> None:
        (prefix / "uv-receipt.toml").write_text("")
        import subprocess as _subprocess

        def no_subprocess(*args, **kwargs):
            raise AssertionError("update must not run anything")

        monkeypatch.setattr(_subprocess, "run", no_subprocess)
        monkeypatch.setattr(_subprocess, "Popen", no_subprocess)
        before = sorted(str(p) for p in tmp_path.rglob("*"))
        assert cli.main(["update"]) == 1
        assert sorted(str(p) for p in tmp_path.rglob("*")) == before

    def test_takes_no_wheel_dir(self, install_state) -> None:
        with pytest.raises(SystemExit) as exc:
            cli.main(["update", "--wheel-dir", "x"])
        assert exc.value.code == 2


# ---------------------------------------------------------------------------
# hook is unchanged
# ---------------------------------------------------------------------------


class TestHookUnaffected:
    @pytest.fixture(autouse=True)
    def hook_log(self, monkeypatch, tmp_path) -> Path:
        log = tmp_path / "hook.log"
        monkeypatch.setenv("ARIZE_LOG_FILE", str(log))
        return log

    @pytest.mark.parametrize(
        "args",
        [
            ["hook", "setup"],
            ["hook", "--version"],
            ["hook", "--help"],
            ["hook", "status", "--json"],
            ["hook", "claude", "setup"],
            ["claude", "stop"],
            ["nope"],
            [],
        ],
    )
    def test_never_exits_2(self, args, capsys) -> None:
        assert cli.main(args) == 0

    def test_hook_path_never_imports_the_commands(self, tmp_path) -> None:
        code = (
            "import sys; from core import cli; cli.main(['hook', '--list']);"
            "print(sorted(m for m in ('argparse', 'core.setup', 'core.setup.commands', 'core.install_table', 'json5')"
            " if m in sys.modules))"
        )
        result = _run(_home(tmp_path), [sys.executable, "-c", code])
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[-1] == "[]"
