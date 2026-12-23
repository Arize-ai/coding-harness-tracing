#!/usr/bin/env python3
"""Report installed-tracing state, for humans or as JSON.

Exists so a caller — CI, a script, or a coding agent that just ran a
non-interactive install — can *verify* the result instead of parsing prose out
of the installer's output.

Secrets are never included. An API key is reported only as ``api_key_present``.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
import tomllib
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from typing import Iterator, List, Optional, Sequence, Tuple

import json5

import core.config as _config
import core.setup as _setup
from core.common import harness_settings, resolve_trace
from core.config import load_config
from core.setup import CONFIG_FILE, INSTALL_DIR, command_words, is_our_hook_command, registered_command_path
from core.setup.runner import arize_harness_path

# Where each harness registers itself, as (module, constant names). Every
# candidate is checked — a harness may register through any one of them. Kept
# declarative so a new harness is one line rather than a bespoke check.
_REGISTRATION = {
    "antigravity": ("tracing.antigravity.constants", ("SETTINGS_FILE",)),
    "claude-code": ("tracing.claude_code.constants", ("SETTINGS_FILE",)),
    # A callable, not a constant: Codex honours CODEX_HOME, so its location is
    # resolved per call. It yields the home directory, which _references_install
    # scans — the same treatment Kiro's agents directory gets.
    "codex": ("tracing.codex.constants", ("get_codex_home",)),
    "devin": ("tracing.devin.constants", ("CONFIG_FILE",)),
    "copilot": ("tracing.copilot.constants", ("HOOKS_FILE",)),
    "cursor": ("tracing.cursor.constants", ("HOOKS_FILE",)),
    "gemini": ("tracing.gemini.constants", ("SETTINGS_FILE",)),
    "kiro": ("tracing.kiro.constants", ("KIRO_AGENTS_DIR",)),
    "opencode": ("tracing.opencode.constants", ("PLUGIN_FILE",)),
    "omp": ("tracing.omp.constants", ("SETTINGS_FILE", "PLUGIN_FILE")),
}


def _registration_paths(harness: str) -> list:
    """Resolve the candidate registration paths for a harness.

    A name may be a ``Path`` constant or a zero-argument callable returning one,
    because a harness whose location depends on the environment — Codex reads
    ``CODEX_HOME`` — cannot express it as a module constant.

    Returns [] when the harness is unknown, its constants can't be imported, or
    an accessor refuses to resolve. All three are reported as an unknown
    registration rather than a crash: `status` exists to describe the install, so
    it must not be the thing that fails. An invalid ``CODEX_HOME`` raises here,
    and saying "cannot tell" beats taking the command down.
    """
    entry = _REGISTRATION.get(harness)
    if not entry:
        return []

    module_name, names = entry
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        return []

    paths = []
    for name in names:
        value = getattr(module, name, None)
        if callable(value):
            try:
                value = value()
            except Exception:
                continue
        if isinstance(value, Path):
            paths.append(value)
    return paths


# Config files that can hold a registration; directories are scanned one level deep.
_CONFIG_SUFFIXES = (".json", ".toml", ".ts")

# The arize-harness path and hook args in the generated opencode / omp plugin.
_TS_BINARY = re.compile(r'function binaryPath\(\): string \{\s*return ("(?:[^"\\]|\\.)*");?\s*\}')
_TS_ARGS = re.compile(r"spawn\(binaryPath\(\), (\[[^\]]*\])")
# Entry-point names in the plugin older installs copied.
_TS_OLD_ENTRY = re.compile(r'"(arize-hook-[a-z0-9-]+)(?:\.exe)?"')


def _strings(value: object) -> Iterator[object]:
    """Yield every string and every list of strings in a parsed config."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        if value and all(isinstance(item, str) for item in value):
            yield value
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


def _ts_commands(text: str) -> List[object]:
    """The command the opencode / omp plugin runs: an argv list, or old venv paths."""
    binary, args = _TS_BINARY.search(text), _TS_ARGS.search(text)
    if binary and args:
        try:
            argv = [json.loads(binary.group(1)), *json.loads(args.group(1))]
        except (json.JSONDecodeError, TypeError):
            return []
        return [argv] if all(isinstance(word, str) for word in argv) else []
    if '".arize", "harness", "venv"' in text:
        if os.name == "nt":
            return [str(_setup.VENV_DIR / "Scripts" / f"{m.group(1)}.exe") for m in _TS_OLD_ENTRY.finditer(text)]
        return [str(_setup.VENV_DIR / "bin" / m.group(1)) for m in _TS_OLD_ENTRY.finditer(text)]
    return []


class _Unparsable(Exception):
    pass


def _parse_config(path: Path, text: str) -> object:
    """Parse a TOML or JSON / JSONC config; raises ``_Unparsable``."""
    try:
        if path.suffix == ".toml":
            return tomllib.loads(text)
        try:
            return json.loads(text)
        except ValueError:
            # json5 is far slower; only JSONC (comments, trailing commas) needs it.
            return json5.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError) as e:
        raise _Unparsable(str(e)) from e


def _config_values(path: Path) -> Optional[List[object]]:
    """Every string (and string list) in ``path`` that could be a hook command; None if unreadable or unparsable."""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    if path.suffix == ".ts":
        return _ts_commands(text)
    try:
        return list(_strings(_parse_config(path, text)))
    except _Unparsable:
        return None


def _file_commands(path: Path) -> List[object]:
    """``_config_values``, with [] for a file that can't be read or parsed."""
    return _config_values(path) or []


def _unparsable_file(path: Path) -> Optional[str]:
    """The first config file under ``path`` that cannot be parsed, if any."""
    for file in _candidate_files(path):
        if file.suffix == ".ts":
            continue
        try:
            _parse_config(file, file.read_text(encoding="utf-8", errors="ignore"))
        except _Unparsable:
            return str(file)
        except OSError:
            continue
    return None


def _candidate_files(path: Path) -> List[Path]:
    if path.is_dir():
        return [child for child in sorted(path.iterdir()) if child.is_file() and child.suffix in _CONFIG_SUFFIXES]
    return [path] if path.is_file() else []


def registration_values(harness: str, extra: Sequence[Path] = ()) -> List[Tuple[Path, Optional[List[object]]]]:
    """``(file, values)`` for each registration file of ``harness`` and each file under ``extra``, as status reads.

    ``values`` is None for a file that can't be read or parsed.
    """
    paths = [*_registration_paths(harness), *extra]
    return [(file, _config_values(file)) for path in paths for file in _candidate_files(path)]


def _our_commands(harness: str, path: Path) -> List[Tuple[Path, str]]:
    """``(file, executable)`` for each of our hook entries under ``path``."""
    found = []
    for file in _candidate_files(path):
        for value in _file_commands(file):
            if is_our_hook_command(value, harness):
                executable = registered_command_path(value)
                if executable:
                    found.append((file, executable))
    return found


def _codex_lifecycle_registration(path: Path) -> tuple:
    """Check all required command hooks without guessing Codex's trust decision."""
    from tracing.codex.constants import LIFECYCLE_EVENTS
    from tracing.codex.install import _hooks_load_strict

    try:
        data = _hooks_load_strict(path)
    except (OSError, ValueError, RecursionError):
        return (False, str(path), None)
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return (False, str(path), None)
    for event, suffix in LIFECYCLE_EVENTS.items():
        rules = hooks.get(event)
        commands = []
        if not isinstance(rules, list):
            return (False, str(path), None)
        for rule in rules:
            if not isinstance(rule, dict) or rule.get("matcher") or not isinstance(rule.get("hooks"), list):
                continue
            for hook in rule["hooks"]:
                if not isinstance(hook, dict) or hook.get("type") != "command":
                    continue
                command = hook.get("command")
                words = command_words(command)
                if words and words[0] == "&":
                    words = words[1:]
                if is_our_hook_command(command, "codex") and words[1:] == ["hook", "codex", suffix]:
                    executable = registered_command_path(command)
                    if executable:
                        commands.append(executable)
        if not commands:
            return (False, str(path), None)
        for executable in commands:
            if not Path(executable).exists():
                return (False, str(path), executable)
    return (True, str(path), None)


def _registration_state(harness: str) -> tuple:
    """Return (registered, path, missing_command) for a harness.

    Registered means we have at least one hook entry and every one's command exists.
    ``path`` is the file that decided it. All candidate paths are checked.

    ``registered`` is None when we have no way to tell — an unknown harness, or
    one whose constants failed to import. Never guess True.
    """
    paths = _registration_paths(harness)
    if not paths:
        return (None, None, None)

    if harness == "codex":
        for path in paths:
            hooks = path / "hooks.json" if path.is_dir() else path
            if hooks.name == "hooks.json" and hooks.exists():
                return _codex_lifecycle_registration(hooks)

    existing = [path for path in paths if path.exists()]
    found = [entry for path in existing for entry in _our_commands(harness, path)]
    if not found:
        # Report the first file we read, or the first place we looked.
        return (False, str(existing[0]) if existing else str(paths[0]), None)
    for file, executable in found:
        if not Path(executable).exists():
            return (False, str(file), executable)
    return (True, str(found[0][0]), None)


def collect_status() -> dict:
    """Build the full status payload. Contains no secrets."""
    system_file = Path(_config.SYSTEM_CONFIG_FILE)
    selected = _config.effective_config_path()
    in_use = Path(selected) if selected else None
    config_error = None
    try:
        config = (load_config(str(in_use)) or {}) if in_use else {}
    except (OSError, ValueError) as e:
        config = {}
        config_error = str(e)
    harnesses = config.get("harnesses")
    if not isinstance(harnesses, dict):
        harnesses = {}

    entries = []
    for name in sorted(harnesses):
        if not isinstance(harnesses[name], dict):
            continue
        entry = harness_settings(config, name)

        registered, path, missing = _registration_state(name)
        unparsable = None
        if registered is False and not missing:
            unparsable = next(
                (f for p in _registration_paths(name) if p.exists() and (f := _unparsable_file(p))),
                None,
            )
        tracing = resolve_trace(name, migrate=False)
        item = {
            "name": name,
            "project_name": entry.get("project_name") or name,
            "target": entry.get("target"),
            "endpoint": entry.get("endpoint"),
            "api_key_present": bool(entry.get("api_key")),
            "registered": registered,
            "registration_path": path,
            "missing_command": missing,
            "unparsable_file": unparsable,
            "tracing": {**tracing, "enabled": None} if tracing["source"] == "unreadable" else tracing,
        }
        if name == "codex" and path and Path(path).name == "hooks.json":
            item["activation"] = {"state": "unverified", "reason": "codex-hook-trust"}
        if entry.get("target") == "arize":
            item["space_id"] = entry.get("space_id")
        entries.append(item)

    # A harness we cannot check is not counted as broken — that would be
    # guessing in the other direction. Only an explicit False counts.
    unregistered = [item["name"] for item in entries if item["registered"] is False]

    from core.setup.managed import status as managed_status

    managed = in_use == system_file
    managed_setup = managed_status(config) if managed else None
    return {
        "install_dir": str(INSTALL_DIR),
        "installed": INSTALL_DIR.exists(),
        "arize_harness": str(arize_harness_path()),
        "config_file": str(CONFIG_FILE),
        "config_exists": CONFIG_FILE.exists(),
        "system_config_file": str(system_file),
        "system_config_exists": system_file.exists(),
        "config_in_use": str(in_use) if in_use else None,
        "config_source": "system" if managed else "user" if in_use else None,
        "config_error": config_error,
        "managed_setup": managed_setup,
        "user_id": config.get("user_id") or "",
        "logging": config.get("logging"),
        "harnesses": entries,
        "unregistered": unregistered,
        "healthy": bool(entries)
        and not unregistered
        and not config_error
        and not (managed_setup and managed_setup["status"] == "failed"),
    }


def _format_human(status: dict) -> str:
    """Render the payload as indented text."""
    lines = [
        f"Install dir:  {status['install_dir']}",
        f"Installed:    {'yes' if status['installed'] else 'no'}",
        f"Config:       {status['config_file']}" f"{'' if status['config_exists'] else ' (missing)'}",
    ]
    if status["system_config_exists"]:
        in_use = status["config_in_use"] == status["system_config_file"]
        lines.append(f"System config: {status['system_config_file']}" f"{' (in use)' if in_use else ' (ignored)'}")
        if not in_use:
            lines.append("  System configuration could not be selected.")
        elif status["config_exists"]:
            lines.append("  Personal configuration is preserved and ignored while managed configuration is present.")
        lines.append(f"Managed user setup: {status['managed_setup']['status']}")
    if status["config_error"]:
        lines.append(f"Config error: {status['config_error']}")

    if status["user_id"]:
        lines.append(f"User ID:      {status['user_id']}")

    logging_block = status["logging"]
    if isinstance(logging_block, dict):
        # Configs written before the skill flags existed still resolve them to off.
        shown = {"skill_details": False, "skill_names": False, **logging_block}
        flags = ", ".join(f"{k}={'on' if v else 'off'}" for k, v in sorted(shown.items()))
        lines.append(f"Logging:      {flags}")

    if not status["harnesses"]:
        lines.append("")
        lines.append("No harnesses configured.")
        return "\n".join(lines)

    if status["unregistered"]:
        lines.append("")
        lines.append(
            "Hooks are missing for: " + ", ".join(status["unregistered"]) + " — re-run the install for those harnesses."
        )

    lines.append("")
    lines.append("Harnesses:")
    for item in status["harnesses"]:
        if item["registered"] is None:
            reg = "registration unknown"
        elif item["registered"]:
            reg = "registered"
        else:
            reg = "NOT registered"

        lines.append(f"  {item['name']}")
        lines.append(f"    project:  {item['project_name']}")
        lines.append(f"    backend:  {item['target']} → {item['endpoint']}")
        if "space_id" in item:
            lines.append(f"    space:    {item['space_id']}")
        lines.append(f"    API key:  {'present' if item['api_key_present'] else 'MISSING'}")
        lines.append(f"    hooks:    {reg}" + (f" ({item['registration_path']})" if item["registration_path"] else ""))
        if item.get("activation", {}).get("reason") == "codex-hook-trust":
            lines.append("    trust:    unverified; approve the configured entries with Codex /hooks")
        tracing = item.get("tracing")
        if tracing:
            state = "on" if tracing["enabled"] else "off"
            source = tracing["source"]
            if source == "file":
                lines.append(f"    tracing:  {state} (file: {tracing['path']})")
            elif source == "env":
                lines.append(f"    tracing:  {state} (env: ARIZE_TRACE_ENABLED)")
            elif source == "default":
                lines.append(f"    tracing:  {state} (default)")
            else:
                lines.append(f"    tracing:  unknown, could not read settings ({tracing['path']})")
        if item.get("missing_command"):
            lines.append(f"    missing:  {item['missing_command']} does not exist")
        if item.get("unparsable_file"):
            lines.append(f"    could not parse {item['unparsable_file']}")

    return "\n".join(lines)


def main(argv: Optional[list] = None) -> int:
    """Print the report and return an exit code a caller can gate on.

    0  every configured harness is wired up
    1  nothing configured
    2  configured, but at least one harness's hooks are missing

    2 exists because 0 previously covered it: a harness whose hooks had been
    removed reported ``"registered": false`` in the payload while the process
    still exited successfully, so anything gating on the exit code alone
    concluded the install was fine.
    """
    parser = argparse.ArgumentParser(
        prog="install.sh status",
        description="Report configured harnesses and whether their hooks are wired up.",
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)

    # Refresh here so install.sh / install.bat status get it too. Under --json,
    # messages go to stderr to keep stdout valid JSON.
    from core.setup.assets import refresh_and_report

    with redirect_stdout(sys.stderr) if args.json else nullcontext():
        refresh_and_report()

    status = collect_status()

    if args.json:
        print(json.dumps(status, indent=2, sort_keys=True))
    else:
        print(_format_human(status))

    if status["config_error"] or (status["managed_setup"] and status["managed_setup"]["status"] == "failed"):
        return 2
    if not status["harnesses"]:
        return 1
    return 2 if status["unregistered"] else 0


if __name__ == "__main__":
    sys.exit(main())
