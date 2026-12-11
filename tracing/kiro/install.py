"""Kiro harness install/uninstall, invoked by the installer router."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

from core.config import write_text_if_changed
from core.setup import (
    INSTALL_DIR,
    configure_harness_backend,
    dry_run,
    ensure_harness_installed,
    ensure_shared_runtime,
    env_flag,
    env_value,
    filter_our_hooks,
    hook_command_for,
    info,
    install_skills,
    is_our_hook_command,
    load_setup_config,
    non_interactive,
    preflight_backend_replacement,
    prompt_content_logging,
    remove_harness_entry,
    remove_harness_files,
    write_logging_config,
)
from tracing.kiro.constants import (
    AGENT_SKELETON,
    DEFAULT_AGENT_NAME,
    DISPLAY_NAME,
    HARNESS_BIN,
    HARNESS_HOME,
    HARNESS_NAME,
    HOOK_BIN_NAME,
    HOOK_EVENTS,
    HOOK_EVENTS_V3,
    KIRO_AGENTS_DIR,
)


def install(with_skills: bool = False, agent_name: str | None = None) -> None:
    """Install Kiro tracing: configure backend, write hooks into an agent config."""
    backend = preflight_backend_replacement(HARNESS_NAME)
    if not ensure_harness_installed(DISPLAY_NAME, home_subdir=HARNESS_HOME, bin_name=HARNESS_BIN):
        info("Aborted.")
        return

    ensure_shared_runtime()

    # Per-harness state dir
    state_dir = INSTALL_DIR / "state" / HARNESS_NAME
    if dry_run():
        info(f"would create {state_dir}")
    else:
        state_dir.mkdir(parents=True, exist_ok=True)

    config = load_setup_config()
    configure_harness_backend(HARNESS_NAME, config, backend=backend)

    if (config.get("logging") if config else None) is None:
        logging_block = prompt_content_logging()
        write_logging_config(logging_block)
    else:
        info("Using existing logging settings from config.json")

    chosen = agent_name or _prompt_agent_name()
    agent_path = _resolve_agent_path(chosen)
    _register_kiro_hooks(agent_path, chosen)

    info(f"Hooks registered in {agent_path}")
    _maybe_set_default(chosen)

    if with_skills:
        install_skills(HARNESS_NAME)

    info(f"Kiro tracing installed.\n" f"  Agent file: {agent_path}\n" f"  Run:        kiro-cli chat --agent {chosen}\n")


def uninstall() -> None:
    """Remove our hooks from every Kiro agent file. Delete the agent file
    only when we created it (matches AGENT_SKELETON description)."""
    _unregister_all_kiro_hooks()
    remove_harness_entry(HARNESS_NAME)
    remove_harness_files(HARNESS_NAME)
    info("Kiro tracing uninstalled")


def _prompt_agent_name() -> str:
    """Ask the user which agent to install hooks into. Default arize-traced.

    Kiro is the one harness with a prompt of its own, so it also needs its own
    non-interactive source: ARIZE_KIRO_AGENT.
    """
    if non_interactive():
        name = env_value("ARIZE_KIRO_AGENT") or DEFAULT_AGENT_NAME
        info(f"Kiro agent: {name}")
        return name

    raw = input(f"Agent name to install tracing into [{DEFAULT_AGENT_NAME}]: ").strip()
    return raw or DEFAULT_AGENT_NAME


def _resolve_agent_path(name: str) -> Path:
    return KIRO_AGENTS_DIR / f"{name}.json"


def _load_agent(path: Path, fallback_name: str) -> dict:
    """Load an existing agent JSON or return a fresh skeleton."""
    if path.exists():
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                raise ValueError("not an object")
            data.setdefault("hooks", {})
            return data
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            info(f"Warning: {path} is malformed ({exc}); rebuilding from skeleton")
    skel = copy.deepcopy(AGENT_SKELETON)
    skel["name"] = fallback_name
    skel["hooks"] = {}
    return skel


def _save_agent(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_if_changed(path, json.dumps(data, indent=2) + "\n")


def _register_kiro_hooks(agent_path: Path, name: str) -> None:
    """Add tracing hooks, preserving the Kiro 2.x or 3.x hooks format."""
    data = _load_agent(agent_path, name)
    hook_cmd = hook_command_for(HARNESS_NAME, HOOK_BIN_NAME, shell="cmd")
    hooks = data.setdefault("hooks", {})
    if isinstance(hooks, list):
        # Kiro CLI 3.x upgrades the legacy event map to an array of Hook
        # definitions. Keep unrelated hooks and replace our own idempotently.
        data["hooks"] = [hook for hook in hooks if not _is_our_v3_hook(hook)]
        hooks = data["hooks"]
        for legacy_event, trigger in HOOK_EVENTS_V3.items():
            hooks.append(
                {
                    "name": f"arize-tracing-{legacy_event}",
                    "trigger": trigger,
                    "action": {"type": "command", "command": hook_cmd},
                }
            )
        if dry_run():
            info(f"would write Kiro agent config to {agent_path}")
            return
        _save_agent(agent_path, data)
        _validate_agent(agent_path)
        return
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks
    # Clear our old entries from events we no longer register.
    for event in list(hooks):
        if event not in HOOK_EVENTS and isinstance(hooks[event], list):
            hooks[event] = filter_our_hooks(hooks[event], HARNESS_NAME)
            if not hooks[event]:
                del hooks[event]
    for event in HOOK_EVENTS:
        event_list = hooks.setdefault(event, [])
        event_list[:] = filter_our_hooks(event_list, HARNESS_NAME, keep=hook_cmd)
        if not any(isinstance(h, dict) and h.get("command") == hook_cmd for h in event_list):
            event_list.append({"command": hook_cmd})

    if dry_run():
        info(f"would write Kiro agent config to {agent_path}")
        return
    _save_agent(agent_path, data)

    _validate_agent(agent_path)


def _validate_agent(agent_path: Path) -> None:
    """Best-effort validation; non-fatal if Kiro CLI isn't on PATH."""
    kiro_bin = shutil.which(HARNESS_BIN) or _macos_app_kiro_path()
    if kiro_bin:
        result = subprocess.run(
            [kiro_bin, "agent", "validate", "--path", str(agent_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            info(f"Warning: kiro-cli reported validation issue:\n{result.stderr}")


def _is_our_v3_hook(hook: object) -> bool:
    if not isinstance(hook, dict):
        return False
    action = hook.get("action")
    command = action.get("command") if isinstance(action, dict) else None
    return is_our_hook_command(command, HARNESS_NAME)


def _unregister_all_kiro_hooks() -> None:
    """Attempt every agent and report all failed paths for retry."""
    try:
        agent_files = sorted(KIRO_AGENTS_DIR.iterdir())
    except FileNotFoundError:
        return

    failures = []
    for agent_file in agent_files:
        if agent_file.suffix != ".json":
            continue
        try:
            _unregister_kiro_hooks(agent_file)
        except (OSError, ValueError) as exc:
            failures.append(f"{agent_file}: {exc}")
    if failures:
        raise ValueError("Could not remove Kiro hooks from:\n" + "\n".join(failures))


def _unregister_kiro_hooks(agent_file: Path) -> None:
    """Remove our entries and delete an empty agent only when we created it."""
    data = json.loads(agent_file.read_text())
    hooks = data.get("hooks") if isinstance(data, dict) else None
    skeleton_desc = AGENT_SKELETON["description"]
    if isinstance(hooks, list):
        filtered = [hook for hook in hooks if not _is_our_v3_hook(hook)]
        if filtered == hooks:
            return
        hooks[:] = filtered
        we_created = data.get("description") == skeleton_desc and not hooks
        if we_created and not dry_run():
            agent_file.unlink(missing_ok=True)
            info(f"Removed agent file {agent_file} (created by Arize tracing install)")
        elif not dry_run():
            _save_agent(agent_file, data)
            info(f"Cleaned tracing hooks from {agent_file}")
        else:
            info(f"would clean tracing hooks from {agent_file}")
        return
    if not isinstance(hooks, dict):
        return

    modified = False
    for event in list(hooks.keys()):
        event_list = hooks.get(event, [])
        if not isinstance(event_list, list):
            continue
        filtered = filter_our_hooks(event_list, HARNESS_NAME)
        if filtered != event_list:
            modified = True
        if filtered:
            hooks[event] = filtered
        else:
            del hooks[event]

    if not modified:
        return

    we_created = data.get("description") == skeleton_desc and not hooks
    if we_created and not dry_run():
        agent_file.unlink(missing_ok=True)
        info(f"Removed agent file {agent_file} (created by Arize tracing install)")
    elif not dry_run():
        _save_agent(agent_file, data)
        info(f"Cleaned tracing hooks from {agent_file}")
    else:
        info(f"would clean tracing hooks from {agent_file}")


def _maybe_set_default(name: str) -> None:
    """Ask the user whether to set this agent as Kiro's default.

    Non-interactive installs keep the prompt's own [y/N] default and leave the
    user's default agent alone unless ARIZE_KIRO_SET_DEFAULT opts in.
    """
    if non_interactive():
        if not env_flag("ARIZE_KIRO_SET_DEFAULT", default=False):
            return
    else:
        raw = input(f"Set '{name}' as Kiro's default agent? [y/N]: ").strip().lower()
        if raw not in ("y", "yes"):
            return
    if dry_run():
        info(f"would run: kiro-cli agent set-default {name}")
        return
    kiro_bin = shutil.which(HARNESS_BIN) or _macos_app_kiro_path()
    if not kiro_bin:
        info(
            "Could not find kiro-cli on PATH; skipping set-default. " f"Run manually: kiro-cli agent set-default {name}"
        )
        return
    result = subprocess.run(
        [kiro_bin, "agent", "set-default", name],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        info(f"'{name}' is now Kiro's default agent")
    else:
        info(f"Failed to set default: {result.stderr.strip() or result.stdout.strip()}")


def _macos_app_kiro_path() -> str | None:
    """macOS-only: resolve Kiro CLI bundled binary if not on PATH."""
    candidate = Path("/Applications/Kiro CLI.app/Contents/MacOS/kiro-cli")
    return str(candidate) if candidate.exists() else None


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    flags = set(sys.argv[2:])
    if cmd == "install":
        install(with_skills="--with-skills" in flags)
    elif cmd == "uninstall":
        uninstall()
    else:
        print("usage: install.py {install|uninstall} [--with-skills]", file=sys.stderr)
        sys.exit(2)
