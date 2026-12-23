#!/usr/bin/env python3
"""Register Codex lifecycle observers without taking ownership of user callbacks."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path

from core.common import FileLock, trace_settings_path, update_harness_env
from core.config import get_value
from core.setup import (
    CONFIG_FILE,
    NotRegistered,
    command_words,
    configure_harness_backend,
    dry_run,
    ensure_harness_installed,
    ensure_shared_runtime,
    err,
    filter_our_nested_hooks,
    info,
    install_skills,
    is_arize_hook_command,
    is_old_venv_hook,
    load_setup_config,
    non_interactive,
    preflight_backend_replacement,
    prompt_content_logging,
    remove_harness_entry,
    remove_harness_files,
    uses_system_config,
    write_logging_config,
)
from core.setup.runner import hook_command
from tracing.codex._toml import _toml_load_strict, _toml_write
from tracing.codex.constants import (
    DISPLAY_NAME,
    HARNESS_BIN,
    HARNESS_HOME,
    HARNESS_NAME,
    LIFECYCLE_EVENTS,
    get_codex_home,
)
from tracing.codex.install_legacy import cleanup_legacy_install

# Hook events from the legacy installer; used only for cleanup
_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PermissionRequest",
    "Stop",
)


def preflight_client_compatibility() -> None:
    """Require a known lifecycle-capable client before changing any configuration.

    This also applies to managed per-user setup and dry runs. Policy-only root
    provisioning does not install local hooks and does not call this function.
    Never include version-probe output in diagnostics.
    """
    message = (
        "Cannot confirm Codex lifecycle hook support. Upgrade Codex to 0.179.0 or newer "
        "(npm install -g @openai/codex@latest), check `codex --version`, then run setup again. "
        "Existing tracing configuration was not changed."
    )
    client = shutil.which(HARNESS_BIN)
    if client is None:
        raise NotRegistered(message)
    try:
        result = subprocess.run([client, "--version"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise NotRegistered(message) from None
    match = re.fullmatch(r"codex-cli ([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})\s*", result.stdout)
    if result.returncode != 0 or match is None or tuple(map(int, match.groups())) < (0, 179, 0):
        raise NotRegistered(message)


def _setup_lock():
    """Serialize the complete read/change/write operation, including managed setup."""
    if dry_run():
        return nullcontext()
    return FileLock(CONFIG_FILE.with_name("codex-setup.lock"), timeout=120, break_on_timeout=False)


def _atomic_write(path: Path, content: bytes, mode: int | None = None) -> None:
    """Replace one configuration file without exposing a partial write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _restore_shared_config(previous: tuple[bytes, int] | None, written: bytes | None) -> None:
    """Undo owned JSON fields without deleting another harness's concurrent update."""
    current = CONFIG_FILE.read_bytes() if CONFIG_FILE.exists() else None
    if current == (previous[0] if previous else None):
        return
    before = json.loads(previous[0]) if previous and previous[0].strip() else {}
    ours = json.loads(written) if written and written.strip() else {}
    merged = json.loads(current) if current and current.strip() else {}
    missing = object()
    for key in ("logging", "user_id", "backend", "collector"):
        old, new = before.get(key, missing), ours.get(key, missing)
        if old != new and merged.get(key, missing) == new:
            if old is missing:
                merged.pop(key, None)
            else:
                merged[key] = old
    old_harnesses, our_harnesses = before.get("harnesses", {}), ours.get("harnesses", {})
    current_harnesses = merged.get("harnesses", {})
    if all(isinstance(item, dict) for item in (old_harnesses, our_harnesses, current_harnesses)):
        old = old_harnesses.get(HARNESS_NAME, missing)
        new = our_harnesses.get(HARNESS_NAME, missing)
        if old != new and current_harnesses.get(HARNESS_NAME, missing) == new:
            if old is missing:
                current_harnesses.pop(HARNESS_NAME, None)
            else:
                current_harnesses[HARNESS_NAME] = old
            if current_harnesses or "harnesses" in before:
                merged["harnesses"] = current_harnesses
            else:
                merged.pop("harnesses", None)
    # A checkpoint includes unrelated writes made before our writer. Only a
    # field-level reversal can establish whether the original bytes are safe.
    if previous is None and not merged:
        CONFIG_FILE.unlink(missing_ok=True)
    elif previous and merged == before:
        _atomic_write(CONFIG_FILE, *previous)
    else:
        _atomic_write(CONFIG_FILE, json.dumps(merged, indent=2).encode(), previous[1] if previous else 0o600)


@contextmanager
def _configuration_transaction(home: Path):
    """Restore registration and owned shared-config changes on failure."""
    if dry_run():
        yield lambda: None
        return
    paths = [
        CONFIG_FILE,
        CONFIG_FILE.with_suffix(".yaml"),
        trace_settings_path(HARNESS_NAME),
        home / "config.toml",
        home / "hooks.json",
        home / "arize-env.sh",
    ]
    saved: dict[Path, tuple[bytes, int] | None] = {}
    for path in paths:
        try:
            saved[path] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
        except FileNotFoundError:
            saved[path] = None
    initial = saved[CONFIG_FILE]
    written = initial[0] if initial else None

    def checkpoint():
        nonlocal written
        written = CONFIG_FILE.read_bytes() if CONFIG_FILE.exists() else None

    try:
        yield checkpoint
    except BaseException:
        for path, previous in saved.items():
            if path == CONFIG_FILE:
                _restore_shared_config(previous, written)
            elif previous is None:
                path.unlink(missing_ok=True)
            elif not path.exists() or path.read_bytes() != previous[0]:
                _atomic_write(path, *previous)
        raise


def _set_lifecycle_enabled(enabled: bool) -> bool:
    from tracing.codex.hooks.lifecycle import set_installation_enabled

    return set_installation_enabled(enabled)


def _hooks_load_strict(path: Path) -> dict:
    """Validate the hooks structure before changing any installation files."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        data = json.loads(text, object_pairs_hook=unique_object)
    except ValueError:
        raise ValueError(f"Malformed hooks configuration: {path}") from None
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError(f"Invalid hooks configuration: {path}")
    for entries in data.get("hooks", {}).values():
        if not isinstance(entries, list):
            raise ValueError(f"Invalid hooks entries: {path}")
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                raise ValueError(f"Invalid hooks group: {path}")
            if "matcher" in entry and not isinstance(entry["matcher"], str):
                raise ValueError(f"Invalid hooks matcher: {path}")
            for hook in entry["hooks"]:
                if not isinstance(hook, dict):
                    raise ValueError(f"Invalid hooks command: {path}")
                if hook.get("type") == "command" and not isinstance(hook.get("command"), str):
                    raise ValueError(f"Invalid hooks command: {path}")
                for key in ("timeout", "timeout_ms"):
                    if key in hook and (type(hook[key]) not in (int, float) or hook[key] <= 0):
                        raise ValueError(f"Invalid hooks timeout: {path}")
                if "async" in hook and type(hook["async"]) is not bool:
                    raise ValueError(f"Invalid hooks async flag: {path}")
    return data


def _owned_lifecycle_hook(hook: dict) -> bool:
    """Only unmodified registrations belong to this installer."""
    if set(hook) != {"type", "command"} or hook.get("type") != "command":
        return False
    words = command_words(hook.get("command"))
    return len(words) == 4 and is_arize_hook_command(words, HARNESS_NAME) and words[3] in LIFECYCLE_EVENTS.values()


def _codex_hooks_update(path: Path, *, install: bool) -> None:
    data = _hooks_load_strict(path)
    before = json.dumps(data, sort_keys=True)
    hooks = data.setdefault("hooks", {})
    for event, cli_event in LIFECYCLE_EVENTS.items():
        entries = hooks.get(event, [])
        kept = filter_our_nested_hooks(entries, HARNESS_NAME, is_ours=_owned_lifecycle_hook)
        if install:
            kept.append({"hooks": [{"type": "command", "command": hook_command(HARNESS_NAME, cli_event)}]})
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if not hooks:
        data.pop("hooks", None)
    if json.dumps(data, sort_keys=True) == before:
        return
    if dry_run():
        info(f"would update lifecycle hooks in {path}")
    else:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
        _atomic_write(path, (json.dumps(data, indent=2) + "\n").encode("utf-8"), mode)


# ---------------------------------------------------------------------------
# Codex TOML config management
# ---------------------------------------------------------------------------


def _expand_home(command: object) -> object:
    if isinstance(command, str):
        return os.path.expanduser(command)
    if isinstance(command, list):
        return [os.path.expanduser(word) if isinstance(word, str) else word for word in command]
    return command


def _owned_legacy_command(command: object) -> bool:
    command = _expand_home(command)
    words = command_words(command)
    events = {*LIFECYCLE_EVENTS.values(), "notify", "session", "tool", "permission"}
    if len(words) == 4 and words[3] in events and is_arize_hook_command(words, HARNESS_NAME):
        return True
    return (
        is_old_venv_hook(command)
        and len(words) == 1
        and bool(
            re.fullmatch(
                r"arize-hook-codex-(notify|session|tool|permission|stop)(?:\.exe)?", re.split(r"[\\/]", words[0])[-1]
            )
        )
    )


def _is_our_flat_entry(entry: object) -> bool:
    """Whether a ``[[hooks.<Event>]]`` entry with its own ``command`` (the old skill's layout) runs ours."""
    if not isinstance(entry, dict) or not set(entry) <= {"type", "command"} or "command" not in entry:
        return False
    command = entry["command"]
    return _owned_legacy_command(command)


def _strip_arize_hooks(data: dict) -> bool:
    """Remove our hooks from each ``[[hooks.<Event>]]`` entry; returns True if anything changed.

    Handles grouped ``hooks = [...]`` and flat ``command = ...`` entries. A group is dropped only when removing
    ours empties it.
    """
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    changed = False
    for event in _HOOK_EVENTS:
        existing = hooks.get(event)
        if not isinstance(existing, list):
            continue
        kept = [
            entry
            for entry in filter_our_nested_hooks(
                existing,
                HARNESS_NAME,
                is_ours=lambda hook: (
                    set(hook) == {"type", "command"}
                    and hook.get("type") == "command"
                    and _owned_legacy_command(hook.get("command"))
                ),
            )
            if not _is_our_flat_entry(entry)
        ]
        if kept != existing:
            changed = True
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    if not hooks:
        data.pop("hooks", None)
        changed = True
    return changed


def _is_our_notify(value: object) -> bool:
    """Recognize a complete old notify command, never words inside foreign argv."""
    words = command_words(value)
    if len(words) == 4 and words[3] == "notify" and is_arize_hook_command(words, HARNESS_NAME):
        return True
    return (
        _owned_legacy_command(value)
        and len(words) == 1
        and bool(re.search(r"arize-hook-codex-notify(?:\.exe)?$", words[0]))
    )


def _codex_toml_apply(path: Path, notify_argv: list | None = None) -> bool:
    """Migrate owned legacy registrations. Foreign notify argv is never edited."""
    _codex_toml_remove(path)
    return True


def _codex_toml_remove(path: Path) -> None:
    """Remove our ``notify`` and any legacy hook entries from ~/.codex/config.toml."""
    if not path.is_file():
        return

    if dry_run():
        info(f"would revert {path}: remove our notify and any legacy hook entries")
        return

    data = _toml_load_strict(path)
    changed = False

    existing = data.get("notify")
    if existing is not None and _is_our_notify(existing):
        del data["notify"]
        changed = True

    if _strip_arize_hooks(data):
        changed = True

    if changed:
        _toml_write(data, path)


# ---------------------------------------------------------------------------
# Env file management
# ---------------------------------------------------------------------------


def _write_env_file(user_id: str = "") -> None:
    """Write settings/codex.json, migrating arize-env.sh; keeps an existing toggle."""
    if dry_run():
        info(f"would write {trace_settings_path(HARNESS_NAME)}")
        return
    values = {"ARIZE_USER_ID": user_id} if user_id else {}
    remove = () if user_id else ("ARIZE_USER_ID",)
    update_harness_env(HARNESS_NAME, values=values, defaults={"ARIZE_TRACE_ENABLED": "true"}, remove=remove)


def _is_our_env_file(path: Path) -> bool:
    """Check if the env file is one we wrote (safe heuristic)."""
    if not path.is_file():
        return False
    try:
        text = path.read_text()
        lines = [ln for ln in text.strip().splitlines() if ln.strip()]
        if len(lines) > 10:
            return False
        return all(re.match(r"^export ARIZE_", line) for line in lines)
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Install / Uninstall
# ---------------------------------------------------------------------------


def install(with_skills: bool = False) -> None:
    """Register lifecycle hooks. Trust approval remains a separate user action."""
    preflight_client_compatibility()
    # Refuse missing replacement credentials before even creating a lock file.
    preflight_backend_replacement(HARNESS_NAME)
    home = get_codex_home()
    _hooks_load_strict(home / "hooks.json")
    _toml_load_strict(home / "config.toml")
    with _setup_lock():
        home = get_codex_home()
        _hooks_load_strict(home / "hooks.json")
        _toml_load_strict(home / "config.toml")
        with _configuration_transaction(home) as checkpoint:
            if _install(with_skills, checkpoint) and not dry_run():
                _set_lifecycle_enabled(True)


def _install(with_skills: bool, checkpoint) -> bool:
    backend = preflight_backend_replacement(HARNESS_NAME)
    codex_home = get_codex_home()
    codex_config_file = codex_home / "config.toml"
    load_setup_config(str(CONFIG_FILE))
    checkpoint()
    _toml_load_strict(codex_config_file)

    if not ensure_harness_installed(DISPLAY_NAME, home_subdir=HARNESS_HOME, bin_name=HARNESS_BIN):
        info("Aborted.")
        return False

    # 2. Shared runtime + harness entry.
    ensure_shared_runtime()
    config = load_setup_config(str(CONFIG_FILE))
    existing_entry = get_value(config, f"harnesses.{HARNESS_NAME}")
    if isinstance(existing_entry, dict) and "target" in existing_entry and not non_interactive():
        info(f"Reusing existing backend: {existing_entry.get('target')}")
    user_id = configure_harness_backend(HARNESS_NAME, config, backend=backend)
    checkpoint()

    # Logging settings are global. Prompt only if no `logging:` block exists yet.
    if (config.get("logging") if config else None) is None:
        write_logging_config(prompt_content_logging())
        checkpoint()
    else:
        info("Using existing logging settings from config.json")

    # 3. Codex config dir + env vars.
    if not dry_run():
        codex_home.mkdir(parents=True, exist_ok=True)
    else:
        info(f"would create {codex_home}")
    _write_env_file(user_id=user_id)

    # Install the replacement before retiring the owned legacy callback.
    _codex_hooks_update(codex_home / "hooks.json", install=True)
    _codex_toml_apply(codex_config_file)
    info(f"Updated lifecycle hooks: {codex_home / 'hooks.json'}")

    # 5. Skills.
    if with_skills:
        install_skills(HARNESS_NAME)
        info("Copied skills")

    cleanup_legacy_install(codex_config_file)
    info("Codex tracing registered. In Codex, open /hooks and approve the tracing hooks.")
    info("Setup does not grant trust. Changed hooks may require approval again.")
    return True


def uninstall() -> None:
    """Remove only owned registration entries under the same setup lock."""
    with _setup_lock():
        home = get_codex_home()
        _hooks_load_strict(home / "hooks.json")
        _toml_load_strict(home / "config.toml")
        previous = _set_lifecycle_enabled(False) if not dry_run() else False
        try:
            with _configuration_transaction(home) as checkpoint:
                _uninstall(checkpoint)
        except BaseException:
            if not dry_run():
                _set_lifecycle_enabled(previous)
            raise


def _uninstall(checkpoint) -> None:
    codex_home = get_codex_home()
    codex_config_file = codex_home / "config.toml"
    codex_env_file = codex_home / "arize-env.sh"
    if not uses_system_config():
        load_setup_config(str(CONFIG_FILE))
        checkpoint()
    _toml_load_strict(codex_config_file)

    _codex_hooks_update(codex_home / "hooks.json", install=False)

    # 2. Revert TOML — remove our notify entry and any legacy hook entries.
    _codex_toml_remove(codex_config_file)
    info(f"Reverted TOML config: {codex_config_file}")

    # 3. Remove our env vars, and arize-env.sh from older installs if ours.
    if dry_run():
        info(f"would remove {trace_settings_path(HARNESS_NAME)}")
    if codex_env_file.is_file():
        if _is_our_env_file(codex_env_file):
            if dry_run():
                info(f"would remove {codex_env_file}")
            else:
                codex_env_file.unlink()
                info(f"Removed env file: {codex_env_file}")
        else:
            info(f"Skipping {codex_env_file} — does not look like our file")

    # 4. Remove harness entry + unlink skills.
    remove_harness_entry(HARNESS_NAME)
    checkpoint()
    info("Removed codex harness entry from config.json")
    remove_harness_files(HARNESS_NAME)
    info("Unlinked skills")
    cleanup_legacy_install(codex_config_file)
    info("Codex tracing uninstalled")


# ---------------------------------------------------------------------------
# CLI dispatch
# ---------------------------------------------------------------------------


def cli_main(argv: list[str] | None = None) -> None:
    """Parse argv and dispatch to install/uninstall."""
    if argv is None:
        argv = sys.argv
    if len(argv) < 2 or argv[1] not in ("install", "uninstall"):
        print(f"usage: {argv[0]} <install|uninstall> [--with-skills]", file=sys.stderr)
        sys.exit(1)

    action = argv[1]
    flags = argv[2:]

    if action == "install":
        install(with_skills="--with-skills" in flags)
    else:
        uninstall()


if __name__ == "__main__":
    try:
        cli_main()
    except NotRegistered as e:
        err(str(e))
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        sys.exit(1)
