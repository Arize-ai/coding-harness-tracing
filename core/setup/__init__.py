#!/usr/bin/env python3
"""Shared setup utilities for the harness installers."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from getpass import getpass
from pathlib import Path
from typing import Callable, Optional

import core.config as _config
from core.config import delete_value, load_config, save_config, set_value

# ---------------------------------------------------------------------------
# Shared path constants
# ---------------------------------------------------------------------------

INSTALL_DIR = Path.home() / ".arize" / "harness"
VENV_DIR = INSTALL_DIR / "venv"
CONFIG_FILE = INSTALL_DIR / "config.json"
BIN_DIR = INSTALL_DIR / "bin"
RUN_DIR = INSTALL_DIR / "run"
LOG_DIR = INSTALL_DIR / "logs"
STATE_DIR = INSTALL_DIR / "state"

# Legacy collector artefacts to clean up
_LEGACY_ARTEFACTS = ("bin/arize-collector", "run/collector.pid", "logs/collector.log")

# "user": setup writes personal config. "system": system policy applies; personal values are preserved.
_scope = "user"


def set_config_scope(scope: str) -> None:
    """Choose which config file setup and uninstall act on: ``"user"`` or ``"system"``."""
    global _scope
    if scope not in ("user", "system"):
        raise ValueError(f"unknown scope {scope!r}")
    _scope = scope


def uses_system_config() -> bool:
    """True when this run registers hooks against system policy and preserves personal settings."""
    return _scope == "system"


def load_setup_config(config_path: Optional[str] = None) -> dict:
    """Read setup's selected source without inspecting an ignored personal file."""
    return load_config(str(_config.SYSTEM_CONFIG_FILE) if uses_system_config() else config_path)


def migrate_personal_config(*, strict: bool = False) -> None:
    """Convert legacy personal settings once, without applying managed policy to them."""
    if not dry_run() and _config.migrate_yaml_config(strict=strict):
        info("Migrated personal config.yaml to config.json; kept config.yaml.bak")


# ---------------------------------------------------------------------------
# Output helpers (unchanged)
# ---------------------------------------------------------------------------


def print_color(msg: str, color: str = "") -> None:
    """Print with ANSI color. No-op on Windows if terminal doesn't support it."""
    codes = {
        "green": "\033[0;32m",
        "yellow": "\033[1;33m",
        "blue": "\033[0;34m",
        "red": "\033[0;31m",
    }
    nc = "\033[0m"

    use_color = color in codes and sys.stdout.isatty() and os.name != "nt"
    if use_color:
        print(f"{codes[color]}{msg}{nc}")
    else:
        print(msg)


def info(msg: str, quiet: bool = False) -> None:
    """Print an info message with [arize] prefix, unless ``quiet``."""
    if quiet:
        return
    if sys.stdout.isatty() and os.name != "nt":
        print(f"\033[0;32m[arize]\033[0m {msg}")
    else:
        print(f"[arize] {msg}")


def err(msg: str) -> None:
    """Print an error message with [arize] prefix to stderr."""
    if sys.stderr.isatty() and os.name != "nt":
        sys.stderr.write(f"\033[0;31m[arize]\033[0m {msg}\n")
    else:
        sys.stderr.write(f"[arize] {msg}\n")


def warn(msg: str, quiet: bool = False) -> None:
    """Print a yellow ``[arize] warning:`` line to stderr, unless ``quiet``."""
    if quiet:
        return
    if sys.stderr.isatty() and os.name != "nt":
        sys.stderr.write(f"\033[1;33m[arize] warning: {msg}\033[0m\n")
    else:
        sys.stderr.write(f"[arize] warning: {msg}\n")


class NotRegistered(Exception):
    """Raised by an installer that finished but could not register its hooks."""


# ---------------------------------------------------------------------------
# Harness presence check (soft signal)
# ---------------------------------------------------------------------------


def is_harness_installed(
    home_subdir: Optional[str] = None,
    bin_name: Optional[str] = None,
) -> bool:
    """True if ``~/<home_subdir>`` exists OR ``<bin_name>`` is on PATH.

    ``Path.home()`` is resolved at call time so tests can monkeypatch it.
    """
    if home_subdir and (Path.home() / home_subdir).exists():
        return True
    if bin_name and shutil.which(bin_name):
        return True
    return False


def ensure_harness_installed(
    display_name: str,
    home_subdir: Optional[str] = None,
    bin_name: Optional[str] = None,
) -> bool:
    """Soft check that the harness appears installed on this machine.

    If yes, return ``True`` silently.  If no, warn and either prompt the user
    (interactive) or proceed with a note (non-interactive).  Return ``True`` to
    proceed with install, ``False`` to abort.
    """
    if is_harness_installed(home_subdir=home_subdir, bin_name=bin_name):
        return True

    print_color(f"warning: {display_name} does not appear to be installed", "yellow")
    checks = []
    if home_subdir:
        checks.append(str(Path.home() / home_subdir))
    if bin_name:
        checks.append(f"'{bin_name}' on PATH")
    if checks:
        info(f"  (not found: {', '.join(checks)})")

    if non_interactive() or not sys.stdout.isatty():
        info("  non-interactive — proceeding anyway")
        return True

    try:
        reply = input(f"Install tracing for {display_name} anyway? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return reply in ("y", "yes")


# ---------------------------------------------------------------------------
# Interactive prompts (unchanged)
# ---------------------------------------------------------------------------


def prompt_backend(
    existing_harnesses: dict | None = None,
) -> tuple[str, dict]:
    """Interactive backend selection with optional copy-from.

    existing_harnesses is the value of cfg['harnesses'] (or None).  After the
    user picks a target ("phoenix" or "arize"), find entries in
    existing_harnesses whose ``target`` matches.  If any exist, offer a menu
    to copy credentials from one.

    Returns (target, credentials).  credentials keys:
      phoenix: {"endpoint", "api_key"}
      arize:   {"endpoint", "api_key", "space_id"}
    """
    if non_interactive():
        return _backend_from_env()

    # ARIZE_BACKEND (set by ``arize-harness setup --backend``) answers the menu;
    # the copy-from menu and credential prompts below still run.
    target = _backend_choice()
    if target:
        info(f"Backend: {'Phoenix' if target == 'phoenix' else 'Arize AX'} (from {_source_of('ARIZE_BACKEND')})")
    else:
        print("Which backend do you want to use?")
        print("")
        print("  1) Phoenix (self-hosted)")
        print("  2) Arize AX (cloud)")
        print("")
        choice = input("Enter choice [1/2]: ").strip()

        if choice in ("1", "phoenix", "Phoenix", ""):
            target = "phoenix"
        elif choice in ("2", "arize", "ax", "AX"):
            target = "arize"
        else:
            err("Invalid choice. Run setup again.")
            sys.exit(1)

    # --- copy-from logic ---
    copied = _try_copy_from(target, existing_harnesses)
    if copied is not None:
        return (target, copied)

    # --- fresh credential prompts ---
    if target == "phoenix":
        print("")
        phoenix_endpoint = input("Phoenix endpoint [http://localhost:6006]: ").strip()
        if not phoenix_endpoint:
            phoenix_endpoint = "http://localhost:6006"
        api_key = getpass("Phoenix API Key (blank for no auth): ").strip()
        return ("phoenix", {"endpoint": phoenix_endpoint, "api_key": api_key})

    # arize
    print("")
    api_key = getpass("Arize API Key: ").strip()
    space_id = input("Arize Space ID: ").strip()

    if not api_key or not space_id:
        err("API key and Space ID are required for Arize AX")
        sys.exit(1)

    print("")
    if sys.stdout.isatty() and os.name != "nt":
        print("\033[1;33mOTLP Endpoint\033[0m (for hosted Arize instances, leave blank for default):")
    else:
        print("OTLP Endpoint (for hosted Arize instances, leave blank for default):")
    otlp_endpoint = input("OTLP Endpoint [otlp.arize.com:443]: ").strip()
    if not otlp_endpoint:
        otlp_endpoint = "otlp.arize.com:443"

    return (
        "arize",
        {
            "endpoint": otlp_endpoint,
            "api_key": api_key,
            "space_id": space_id,
        },
    )


@dataclass(frozen=True)
class _BackendSettings:
    """The six backend-selection settings, read once through ``_env``; empty is None."""

    backend: str | None
    arize_api_key: str | None
    arize_space_id: str | None
    arize_otlp_endpoint: str | None
    phoenix_endpoint: str | None
    phoenix_api_key: str | None

    @classmethod
    def load(cls) -> "_BackendSettings":
        def read(name: str) -> str | None:
            return _env(name) or None

        return cls(
            backend=read("ARIZE_BACKEND"),
            arize_api_key=read("ARIZE_API_KEY"),
            arize_space_id=read("ARIZE_SPACE_ID"),
            arize_otlp_endpoint=read("ARIZE_OTLP_ENDPOINT"),
            phoenix_endpoint=read("PHOENIX_ENDPOINT"),
            phoenix_api_key=read("PHOENIX_API_KEY"),
        )


def _backend_choice(settings: _BackendSettings | None = None) -> str:
    """``ARIZE_BACKEND`` as ``"arize"`` or ``"phoenix"``, or ``""`` when unset. Exits on any other value."""
    if settings is None:
        settings = _BackendSettings.load()
    target = (settings.backend or "").lower()
    if target in ("ax", "arize"):
        return "arize"
    if target and target != "phoenix":
        err(f"Unknown ARIZE_BACKEND '{target}' — use 'arize' or 'phoenix'.")
        sys.exit(1)
    return target


_DEFAULT_PHOENIX_ENDPOINT = "http://localhost:6006"
_DEFAULT_ARIZE_ENDPOINT = "otlp.arize.com:443"
_NO_PHOENIX_KEY_WARNING = (
    "PHOENIX_API_KEY is not set; if your Phoenix server has auth turned on, "
    "it will reject every span (logged as HTTP 401 in ~/.arize/harness/logs)."
)


def _backend_from_env(strict: bool = False, quiet: bool = False) -> tuple[str, dict]:
    """Resolve backend + credentials from the environment, for non-interactive installs.

    Backend selection is explicit via ``ARIZE_BACKEND``, otherwise inferred: a
    space ID means Arize AX, a Phoenix endpoint means Phoenix. Nothing is
    inferred from the API key alone — both backends use one.

    ``strict`` (replacing a saved backend) requires ``ARIZE_BACKEND`` and
    ``PHOENIX_ENDPOINT`` and warns about values left unset or defaulted.
    ``quiet`` prints only errors.

    Exits with an actionable message when a required value is missing; this
    path must never fall back to a prompt, because there is nobody to answer it.
    """
    settings = _BackendSettings.load()
    target = _backend_choice(settings)

    if not target and strict:
        err(
            "Replacing a saved backend needs ARIZE_BACKEND (or --backend) set to 'arize' or 'phoenix'. "
            "Nothing was changed."
        )
        sys.exit(1)

    if not target:
        if settings.arize_space_id and settings.phoenix_endpoint:
            # Both backends signalled. Picking one would silently discard the
            # other's credentials — a dev running Phoenix locally for their app
            # has PHOENIX_ENDPOINT in its .env while wanting Arize AX here.
            err(
                "Both an Arize space ID and a Phoenix endpoint are configured, so the "
                "backend is ambiguous. Set ARIZE_BACKEND to 'arize' or 'phoenix'."
            )
            sys.exit(1)
        if settings.arize_space_id:
            target = "arize"
        elif settings.arize_api_key and settings.phoenix_endpoint:
            # An Arize key with only a Phoenix endpoint: inferring Phoenix would
            # throw the key away, which is never what the caller meant.
            err(
                "Found an Arize API key but only a Phoenix endpoint. Add ARIZE_SPACE_ID "
                "for Arize AX, or set ARIZE_BACKEND=phoenix to use Phoenix deliberately."
            )
            sys.exit(1)
        elif settings.phoenix_endpoint:
            target = "phoenix"
        elif settings.arize_api_key:
            # Both backends take an API key, so a key on its own is ambiguous.
            err(
                "Found an API key but cannot tell which backend it is for. Add "
                "ARIZE_SPACE_ID for Arize AX, or PHOENIX_ENDPOINT for Phoenix."
            )
            sys.exit(1)
        else:
            err(
                "No credentials found. Set ARIZE_API_KEY and ARIZE_SPACE_ID for Arize AX, "
                "or PHOENIX_ENDPOINT for Phoenix."
            )
            sys.exit(1)

    if target == "phoenix":
        if strict:
            endpoint = _require_env(settings.phoenix_endpoint, "PHOENIX_ENDPOINT", "A Phoenix endpoint")
        else:
            endpoint = settings.phoenix_endpoint or _DEFAULT_PHOENIX_ENDPOINT
        api_key = settings.phoenix_api_key or ""
        info(f"Backend: Phoenix at {endpoint} (from {_source_of('PHOENIX_ENDPOINT', fallback='default')})", quiet)
        info(
            f"  API key: {'found' if api_key else 'none'} (from {_source_of('PHOENIX_API_KEY', fallback='unset')})",
            quiet,
        )
        if strict and not api_key:
            warn(_NO_PHOENIX_KEY_WARNING, quiet)
        return ("phoenix", {"endpoint": endpoint, "api_key": api_key})

    # Arize AX. Read the key but never echo it — only report that it was found
    # and where from, so a wrong-credentials install is diagnosable.
    api_key = _require_env(settings.arize_api_key, "ARIZE_API_KEY", "An Arize API key")
    space_id = _require_env(settings.arize_space_id, "ARIZE_SPACE_ID", "An Arize space ID")
    endpoint = settings.arize_otlp_endpoint or ""
    if not endpoint:
        endpoint = _DEFAULT_ARIZE_ENDPOINT
        if strict:
            warn(f"ARIZE_OTLP_ENDPOINT is not set; using the default Arize endpoint {endpoint}.", quiet)
    info(f"Backend: Arize AX at {endpoint} (from {_source_of('ARIZE_OTLP_ENDPOINT', fallback='default')})", quiet)
    info(f"  space ID: {space_id} (from {_source_of('ARIZE_SPACE_ID')})", quiet)
    info(f"  API key: found (from {_source_of('ARIZE_API_KEY')})", quiet)
    return ("arize", {"endpoint": endpoint, "api_key": api_key, "space_id": space_id})


def _try_copy_from(target: str, existing_harnesses: dict | None) -> dict | None:
    """Show copy-from menu if matching harnesses exist.  Returns credentials or None."""
    if not existing_harnesses:
        return None

    # Required fields per target
    if target == "phoenix":
        # api_key must be present but may be empty string
        def _valid(entry: dict) -> bool:
            return "endpoint" in entry and "api_key" in entry

    else:
        _required_arize = {"endpoint", "api_key", "space_id"}

        def _valid(entry: dict) -> bool:
            return all(k in entry and entry[k] for k in _required_arize)

    matches: list[tuple[str, dict]] = []
    for name, entry in existing_harnesses.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("target") != target:
            continue
        if not _valid(entry):
            continue
        matches.append((name, entry))

    if not matches:
        return None

    # Display menu
    target_label = "Phoenix" if target == "phoenix" else "Arize AX"
    print("")
    print(f"Found existing harnesses using {target_label}:")
    for i, (name, entry) in enumerate(matches, 1):
        detail = f"endpoint: {entry.get('endpoint', '')}"
        if target == "arize":
            detail += f", space_id: {entry.get('space_id', '')}"
        print(f"  {i}) {name}  ({detail})")
    last = len(matches) + 1
    print(f"  {last}) Enter new credentials")
    print("")

    attempts = 0
    while attempts < 2:
        raw = input(f"Copy from [1-{last}]: ").strip()
        try:
            idx = int(raw)
            if idx == last:
                return None  # fall through to fresh prompts
            if 1 <= idx <= len(matches):
                name, entry = matches[idx - 1]
                info(f"Reusing {target} credentials from '{name}'.")
                creds: dict = {"endpoint": entry["endpoint"], "api_key": entry["api_key"]}
                if target == "arize":
                    creds["space_id"] = entry["space_id"]
                return creds
        except (ValueError, TypeError):
            pass
        attempts += 1
        if attempts < 2:
            print("Invalid input, please try again.")

    # Two invalid attempts — default to new credentials
    return None


def prompt_project_name(harness_name: str, target: str, config: dict, user_id: str = "") -> str:
    """Prompt for the install project name using backend and identity defaults.

    The environment's project variables are ignored: harness settings export them into every session.
    """
    default = ""
    source = "default"
    harnesses = config.get("harnesses") if isinstance(config, dict) else None
    entry = harnesses.get(harness_name) if isinstance(harnesses, dict) else None
    for saved_project, label in (
        (entry.get("project_name") if isinstance(entry, dict) else None, "saved project"),
        (config.get("project_name") if isinstance(config, dict) else None, "config project_name"),
    ):
        if isinstance(saved_project, str) and saved_project.strip():
            default = saved_project
            source = label
            break

    if not default and target == "arize":
        identities = (
            user_id,
            _env("ARIZE_USER_ID"),
            entry.get("user_id") if isinstance(entry, dict) else "",
            config.get("user_id") if isinstance(config, dict) else "",
        )
        email = ""
        for identity in identities:
            candidate = str(identity or "").strip()
            if re.fullmatch(r"[^@\s]+@[^@\s]+", candidate):
                email = candidate
                break
        if not email:
            try:
                result = subprocess.run(
                    ["git", "config", "--get", "user.email"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                candidate = result.stdout.strip() if result.returncode == 0 else ""
                if re.fullmatch(r"[^@\s]+@[^@\s]+", candidate):
                    email = candidate
            except (OSError, subprocess.SubprocessError):
                pass
        if email:
            default = f"{harness_name}/{email}"
        else:
            default = harness_name
            info(
                "Could not find an email for the Arize project default. "
                "Set ARIZE_USER_ID to your email address or run "
                "git config --global user.email you@example.com."
            )

    default = default or harness_name
    if non_interactive():
        info(f"Project name: {default} (from {source})")
        return default

    print("")
    name = input(f"Project name [{default}]: ").strip()
    return name if name else default


def prompt_content_logging() -> Optional[dict]:
    """The logging block to write under `logging:`; None when this run uses the system config."""
    if uses_system_config():
        return None
    return ask_content_logging()


def ask_content_logging() -> dict:
    """Prompt for content logging settings. Returns the dict to write under `logging:`.

    Interactively, all three default to True — the questions below are ``[Y/n]``
    and users opt out per category, matching the kit's capture-everything
    behaviour.

    Non-interactively they default to **False**. That asymmetry is the point: a
    ``[Y/n]`` default is a human declining to change an answer they were shown,
    which is consent; the same default with nobody watching is capture of
    prompts, commands and file contents that no one agreed to. Reaching it
    needs no malice — ``update`` forces non-interactive mode whenever there is no
    terminal, so a cron job or CI run against a config with no ``logging`` block
    would have switched capture on silently. Each category now requires its
    ``ARIZE_LOG_*`` setting to say so explicitly.
    """
    if non_interactive():
        block = {
            "prompts": env_flag("ARIZE_LOG_PROMPTS", default=False),
            "tool_details": env_flag("ARIZE_LOG_TOOL_DETAILS", default=False),
            "tool_content": env_flag("ARIZE_LOG_TOOL_CONTENT", default=False),
            "skill_details": env_flag("ARIZE_LOG_SKILL_DETAILS", default=False),
            "skill_names": env_flag("ARIZE_LOG_SKILL_NAMES", default=False),
        }
        enabled = ", ".join(f"{k}={'on' if v else 'off'}" for k, v in block.items())
        info(f"Content logging: {enabled}")
        if not any(block.values()):
            info("No ARIZE_LOG_* settings given, so no content is captured — span structure only.")
            info(
                "Set ARIZE_LOG_PROMPTS, ARIZE_LOG_TOOL_DETAILS, ARIZE_LOG_TOOL_CONTENT, ARIZE_LOG_SKILL_DETAILS or ARIZE_LOG_SKILL_NAMES to true to capture it."
            )
        return block

    print("")
    if sys.stdout.isatty() and os.name != "nt":
        print("\033[1;33mSecurity:\033[0m Traces can contain sensitive data — credentials, PII, file contents.")
    else:
        print("Security: Traces can contain sensitive data — credentials, PII, file contents.")
    print("Prompts and tool content are logged by default; skill names, arguments and output are not.")
    print("Choose per category to match your security needs.")
    print("")

    log_prompts = input("  Log user prompts? [Y/n]: ").strip().lower()
    log_tool_details = input("  Log what tools were asked to do (commands, file paths, URLs)? [Y/n]: ").strip().lower()
    log_tool_content = input("  Log what tools returned (file contents, command output)? [Y/n]: ").strip().lower()
    log_skill_details = input("  Log skill arguments and output? [y/N]: ").strip().lower()
    log_skill_names = input("  Log skill names? [y/N]: ").strip().lower()

    return {
        "prompts": log_prompts not in ("n", "no"),
        "tool_details": log_tool_details not in ("n", "no"),
        "tool_content": log_tool_content not in ("n", "no"),
        "skill_details": log_skill_details in ("y", "yes"),
        "skill_names": log_skill_names in ("y", "yes"),
    }


def write_logging_config(logging_block: Optional[dict], config_path: str | None = None) -> None:
    """Merge a logging block into the top-level `logging:` key in config.json; None writes nothing."""
    if logging_block is None:
        return
    config = load_config(config_path)
    if not config:
        config = {}
    set_value(config, "logging", logging_block)
    if dry_run():
        info("would write logging block to config.json")
        return
    save_config(config, config_path)


def prompt_user_id() -> str:
    """Optional user ID prompt. Returns "" if skipped."""
    if non_interactive():
        return _env("ARIZE_USER_ID")

    print("")
    if sys.stdout.isatty() and os.name != "nt":
        print("\033[0;34mOptional:\033[0m Set a user ID to identify your spans (useful for teams).")
    else:
        print("Optional: Set a user ID to identify your spans (useful for teams).")
    user_id = input("User ID (leave blank to skip): ").strip()
    return user_id


def write_config(
    target: str,
    credentials: dict,
    harness_name: str,
    project_name: str,
    user_id: str = "",
    collector: dict | None = None,
    config_path: Optional[str] = None,
) -> None:
    """Write or merge config.json with a fully-flattened harnesses.<name> entry.

    Writes harnesses.<harness_name>.{project_name, target, endpoint, api_key,
    [space_id], [collector]}.  If user_id is non-empty, sets top-level user_id.
    Read-merge-write: preserves other harnesses and top-level keys.
    """
    config = load_config(config_path)

    if not config:
        config = {"harnesses": {}}

    # Strip legacy top-level keys if they leaked in from a prior save
    config.pop("backend", None)
    config.pop("collector", None)

    entry: dict = {"project_name": project_name, **backend_fields(target, credentials)}
    if collector is not None:
        entry["collector"] = collector

    set_value(config, f"harnesses.{harness_name}", entry)

    if user_id:
        set_value(config, "user_id", user_id)

    save_config(config, config_path)


_BACKEND_KEYS = ("target", "endpoint", "api_key", "space_id")


def backend_fields(target: str, credentials: dict, always_space_id: bool = False) -> dict:
    """A harness entry's backend fields; Arize's ``space_id`` only if given, unless ``always_space_id``."""
    fields = {"target": target, "endpoint": credentials.get("endpoint", ""), "api_key": credentials.get("api_key", "")}
    if target == "arize" and (always_space_id or "space_id" in credentials):
        fields["space_id"] = credentials.get("space_id", "")
    return fields


def _saved_config() -> dict:
    """config.json, else the legacy config.yaml, read without migrating it."""
    from core.config import parse_yaml_config

    yaml_file = CONFIG_FILE.with_name("config.yaml")
    try:
        if CONFIG_FILE.is_file():
            return load_config(str(CONFIG_FILE)) or {}
        if yaml_file.is_file():
            return parse_yaml_config(yaml_file.read_text()) or {}
    except Exception:
        pass
    return {}


def preflight_backend_replacement(harness_name: str, quiet: bool = False) -> Optional[tuple[str, dict]]:
    """Before any write, resolve the backend a non-interactive run will replace; exits 1 if it can't.

    Returns None when nothing will be replaced.
    """
    if not non_interactive() or uses_system_config() or env_flag("ARIZE_KEEP_SAVED_BACKEND", default=False):
        return None
    harnesses = _saved_config().get("harnesses")
    entry = harnesses.get(harness_name) if isinstance(harnesses, dict) else None
    if isinstance(entry, dict) and "target" in entry:
        return _backend_from_env(strict=True, quiet=quiet)
    return None


def configure_harness_backend(harness_name: str, config: dict, backend: Optional[tuple[str, dict]] = None) -> str:
    """Write ``harnesses.<harness_name>``'s backend and project; return the user ID it uses.

    A saved entry keeps its backend, except that a non-interactive run replaces it from the environment,
    or with ``backend`` from ``preflight_backend_replacement``. With the system scope, writes nothing.
    """
    _write_trace_setting(harness_name)
    if uses_system_config():
        return _system_user_id(harness_name)
    config = config if isinstance(config, dict) else {}
    harnesses = config.get("harnesses")
    harnesses = harnesses if isinstance(harnesses, dict) else {}
    entry = harnesses.get(harness_name)
    saved_user_id = str(config.get("user_id") or "")

    if isinstance(entry, dict) and "target" in entry:
        if non_interactive():
            # install.sh/install.bat update re-register with this set and keep saved backends.
            if not env_flag("ARIZE_KEEP_SAVED_BACKEND", default=False):
                return _replace_saved_backend(harness_name, entry, config, saved_user_id, backend)
            info(
                f"Keeping the saved {harness_name} backend (ARIZE_KEEP_SAVED_BACKEND is set); "
                "unset it to replace the backend from the environment."
            )
        project_name = prompt_project_name(harness_name, entry["target"], config)
        merge_harness_entry(harness_name, project_name)
        return saved_user_id

    target, credentials = prompt_backend(harnesses or None)
    user_id = prompt_user_id()
    project_name = prompt_project_name(harness_name, target, config, user_id)
    if dry_run():
        info("would write config.json with backend credentials")
    else:
        write_config(target, credentials, harness_name, project_name, user_id=user_id)
    return user_id


def _write_trace_setting(harness_name: str) -> None:
    """Add ARIZE_TRACE_ENABLED to settings/<harness>.json if missing; Claude Code and Codex installers do their own."""
    from core.common import LEGACY_ENV_HARNESSES, initial_trace_value, trace_settings_path, update_harness_env

    if harness_name in LEGACY_ENV_HARNESSES:
        return
    if dry_run():
        info(f"would write {trace_settings_path(harness_name)}")
        return
    update_harness_env(harness_name, defaults={"ARIZE_TRACE_ENABLED": initial_trace_value()})


def _system_user_id(harness_name: str) -> str:
    """Check the system config is readable and return its user ID for ``harness_name``; exits 1 if it isn't."""
    path = Path(_config.SYSTEM_CONFIG_FILE)
    try:
        config = load_config(str(path)) if path.is_file() else None
    except (OSError, ValueError) as e:
        err(f"Cannot read the system config {path}: {e}")
        sys.exit(1)
    if config is None:
        err(f"No system config at {path}; root writes it with `arize-harness setup --scope system`.")
        sys.exit(1)
    info(f"Using the system config {path}")
    if CONFIG_FILE.exists():
        info(f"Preserved {CONFIG_FILE}; the system config takes priority.")
    harnesses = config.get("harnesses")
    entry = harnesses.get(harness_name) if isinstance(harnesses, dict) else None
    user_id = entry.get("user_id") if isinstance(entry, dict) else None
    return str(user_id or config.get("user_id") or "")


def _replace_saved_backend(
    harness_name: str, entry: dict, config: dict, saved_user_id: str, backend: Optional[tuple[str, dict]]
) -> str:
    """Rewrite a saved entry's backend from the environment, keeping its other fields."""
    info(f"Replacing the saved {harness_name} backend from the environment")
    target, credentials = backend or _backend_from_env(strict=True)
    user_id = _env("ARIZE_USER_ID") or saved_user_id
    project_name = prompt_project_name(harness_name, target, config, user_id)

    new_entry: dict = {"project_name": project_name, **backend_fields(target, credentials, always_space_id=True)}
    new_entry.update({k: v for k, v in entry.items() if k not in _BACKEND_KEYS and k != "project_name"})

    if dry_run():
        info(f"would replace the backend of harness entry '{harness_name}' in {CONFIG_FILE}")
        return user_id
    current = load_config(str(CONFIG_FILE)) or {"harnesses": {}}
    set_value(current, f"harnesses.{harness_name}", new_entry)
    if _env("ARIZE_USER_ID"):
        set_value(current, "user_id", user_id)
    save_config(current, str(CONFIG_FILE))
    return user_id


# ---------------------------------------------------------------------------
# New shared helpers
# ---------------------------------------------------------------------------


def dry_run() -> bool:
    """True when ARIZE_DRY_RUN env var is set to a truthy value ('1','true','yes')."""
    return os.environ.get("ARIZE_DRY_RUN", "").lower() in ("1", "true", "yes")


def non_interactive() -> bool:
    """True when ARIZE_NONINTERACTIVE is set to a truthy value ('1','true','yes').

    In this mode the harness installers never call ``input()``/``getpass()``: every
    value is resolved from the environment and a missing required value is a
    hard error instead of a prompt. Deliberately opt-in — without it, an exported ``ARIZE_API_KEY``
    would silently stop the interactive installer from asking its questions.
    """
    return os.environ.get("ARIZE_NONINTERACTIVE", "").lower() in ("1", "true", "yes")


def _source_of(name: str, fallback: str = "unset") -> str:
    """Name where a value was resolved from, for reporting back to the user."""
    if os.environ.get(name, "").strip():
        return f"${name}"
    return fallback


def _env(name: str) -> str:
    """A setting from the environment, stripped; "" when unset."""
    return os.environ.get(name, "").strip()


def env_value(name: str) -> str:
    """Resolve a setting from the environment.

    Public entry point for harness installers that have a prompt of their own
    to resolve (currently only Kiro's agent name).
    """
    return _env(name)


def env_flag(name: str, default: bool = True) -> bool:
    """Read a boolean setting from the environment.

    Only explicit falsey words turn a default-on setting off, and only explicit
    truthy words turn a default-off setting on.
    """
    raw = _env(name).lower()
    if not raw:
        return default
    if default:
        return raw not in ("0", "false", "no", "n", "off")
    return raw in ("1", "true", "yes", "y", "on")


def _require_env(value: str | None, name: str, what: str) -> str:
    """Return the required ``name`` setting's ``value``, or exit with an actionable message."""
    if not value:
        err(f"{what} is required for a non-interactive install — set {name}.")
        sys.exit(1)
    return value


def ensure_shared_runtime() -> None:
    """Create ~/.arize/harness/{bin,run,logs,state} if missing. Idempotent.

    Also removes any legacy collector artefacts (bin/arize-collector,
    run/collector.pid, logs/collector.log) left over from pre-buffer-service
    installs.
    """
    install_dir = INSTALL_DIR
    subdirs = [BIN_DIR, RUN_DIR, LOG_DIR, STATE_DIR]

    for d in subdirs:
        if not d.exists():
            if dry_run():
                info(f"would create {d}")
            else:
                d.mkdir(parents=True, exist_ok=True)

    # Remove legacy collector artefacts
    for rel in _LEGACY_ARTEFACTS:
        legacy = install_dir / rel
        if legacy.exists():
            if dry_run():
                info(f"would remove legacy artefact {legacy}")
            else:
                legacy.unlink()


# ---------------------------------------------------------------------------
# Hook commands
# ---------------------------------------------------------------------------

_COMMAND_NAMES = ("arize-harness", "arize-harness.exe")
_OLD_HOOK_NAME = re.compile(r"arize-hook-[a-z0-9]+(?:-[a-z0-9]+)*(?:\.exe)?", re.IGNORECASE)


def _windows() -> bool:
    return os.name == "nt"


def _hook_target(harness: str, entry_point: str) -> tuple:
    """Map an ``arize-hook-*`` entry point to its ``(harness, event)``; raises ValueError if unknown."""
    from core.hook_table import canonical_harness, iter_hooks, legacy_entry_point

    name = canonical_harness(harness)
    for table_harness, event, _target in iter_hooks():
        if table_harness == name and legacy_entry_point(table_harness, event) == entry_point:
            return table_harness, event
    raise ValueError(f"no hook for entry point {entry_point!r} in harness '{harness}'")


# Paths every shell runs unquoted (the same rule VS Code uses).
_UNQUOTED_PATH = re.compile(r"[A-Za-z0-9_./:-]+")


def _powershell_command(harness: str, entry_point: str) -> str:
    """The hook command for PowerShell: unquoted when safe, else ``& '<path>' hook ...``.

    The unquoted form also runs under cmd.exe.
    """
    from core.setup.runner import hook_argv

    path, *rest = hook_argv(*_hook_target(harness, entry_point))
    path = Path(path).as_posix()
    if _UNQUOTED_PATH.fullmatch(path):
        return " ".join([path, *rest])
    return " ".join(["&", "'" + path.replace("'", "''") + "'", *rest])


def hook_command_for(harness: str, entry_point: str, shell: str = "posix") -> str:
    """The hook command for an ``arize-hook-*`` entry point, quoted for the harness's Windows shell.

    ``shell`` is ``"posix"``, ``"powershell"`` or ``"cmd"``; macOS and Linux always get POSIX.
    """
    from core.setup.runner import hook_argv, hook_command

    if shell not in ("posix", "powershell", "cmd"):
        raise ValueError(f"unknown shell {shell!r}")
    target = _hook_target(harness, entry_point)
    if shell == "posix" or not _windows():
        return hook_command(*target)
    if shell == "powershell":
        return _powershell_command(harness, entry_point)
    path, *rest = hook_argv(*target)
    return " ".join(['"' + Path(path).as_posix() + '"', *rest])


def hook_command_fields(harness: str, entry_point: str) -> dict:
    """The ``command``/``bash`` (POSIX) and ``windows``/``powershell`` fields Copilot reads.

    Identical on every OS, so setup writes the same entry everywhere.
    """
    from core.setup.runner import hook_command

    posix = hook_command(*_hook_target(harness, entry_point))
    windows = _powershell_command(harness, entry_point)
    return {"command": posix, "bash": posix, "windows": windows, "powershell": windows}


def _powershell_words(command: str) -> list[str]:
    """Split ``& '<path>' ...`` by PowerShell rules (``''`` is a literal ``'``); [] if unclosed."""
    path, i = [], 3  # after "& '"
    while i < len(command):
        if command[i] == "'":
            if command.startswith("''", i):
                path.append("'")
                i += 2
                continue
            return ["&", "".join(path), *command[i + 1 :].split()]
        path.append(command[i])
        i += 1
    return []


def command_words(command: object) -> list[str]:
    """Split a registered command into words; [] if it can't be parsed.

    Argv lists pass through, ``& '...'`` uses PowerShell rules, other strings POSIX rules.
    """
    if isinstance(command, (list, tuple)):
        return list(command) if all(isinstance(word, str) for word in command) else []
    if not isinstance(command, str):
        return []
    if command.startswith("& '"):
        return _powershell_words(command)
    try:
        return shlex.split(command)
    except ValueError:
        return []


def is_arize_hook_command(command: object, harness: str | None = None) -> bool:
    """Whether ``command`` runs ``arize-harness hook <harness>``, from any ``arize-harness`` path."""
    from core.hook_table import canonical_harness

    words = command_words(command)
    if words and words[0] == "&":  # PowerShell's call operator
        words = words[1:]
    if len(words) < 3 or words[1] != "hook":
        return False
    if re.split(r"[\\/]", words[0])[-1].lower() not in _COMMAND_NAMES:
        return False
    return harness is None or words[2] == canonical_harness(harness.replace("_", "-"))


def _old_venv_path(command: object) -> str | None:
    """The path of an old ``~/.arize/harness/venv`` ``arize-hook-*`` command, quoted or not; else None."""
    if isinstance(command, (list, tuple)):
        if len(command) != 1:
            return None
        command = command[0]
    if not isinstance(command, str):
        return None
    raw = command.strip()
    candidates = [raw]
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        candidates.append(raw[1:-1])
    words = command_words(raw)
    if len(words) == 1:
        candidates.append(words[0])

    windows = os.name == "nt"
    venv = VENV_DIR.as_posix().rstrip("/")
    for candidate in candidates:
        path = candidate.replace("\\", "/")
        for sub in ("bin", "Scripts"):
            prefix = f"{venv}/{sub}/"
            head = path[: len(prefix)]
            if (head.casefold() == prefix.casefold()) if windows else (head == prefix):
                rest = path[len(prefix) :]
                if _OLD_HOOK_NAME.fullmatch(rest):
                    return candidate
    return None


def is_old_venv_hook(command: object) -> bool:
    """Whether ``command`` is an ``arize-hook-*`` command from the old ``~/.arize/harness/venv``."""
    return _old_venv_path(command) is not None


def is_our_hook_command(command: object, harness: str | None = None) -> bool:
    """Whether ``command`` is ours: an ``arize-harness hook`` command or an old venv one."""
    return is_arize_hook_command(command, harness) or is_old_venv_hook(command)


def filter_our_hooks(entries: list, harness: str, keep: str | None = None) -> list:
    """Drop our hook entries from ``entries``, keeping the first one whose command is ``keep``."""
    kept_keep = False
    result = []
    for entry in entries:
        command = entry.get("command") if isinstance(entry, dict) else None
        if not is_our_hook_command(command, harness):
            result.append(entry)
        elif keep is not None and command == keep and not kept_keep:
            kept_keep = True
            result.append(entry)
    return result


def filter_our_nested_hooks(
    entries: list,
    harness: str,
    keep: str | None = None,
    is_ours: Callable[[dict], bool] | None = None,
) -> list:
    """``filter_our_hooks`` inside each ``{"hooks": [...]}`` group.

    A group is dropped only when removing ours empties it.
    """
    if is_ours is None:

        def is_ours(hook: dict) -> bool:
            return is_our_hook_command(hook.get("command"), harness)

    kept_keep = False
    result = []
    for entry in entries:
        inner = entry.get("hooks") if isinstance(entry, dict) else None
        if not isinstance(inner, list):
            result.append(entry)
            continue
        kept = []
        for hook in inner:
            if not (isinstance(hook, dict) and is_ours(hook)):
                kept.append(hook)
            elif keep is not None and hook.get("command") == keep and not kept_keep:
                kept_keep = True
                kept.append(hook)
        if len(kept) == len(inner):
            result.append(entry)
        elif kept:
            result.append({**entry, "hooks": kept})
    return result


def registered_command_path(command: object) -> str | None:
    """The executable our hook entry runs, or None if the entry isn't ours."""
    if is_arize_hook_command(command):
        words = command_words(command)
        return words[1] if words[0] == "&" else words[0]
    return _old_venv_path(command)


def merge_harness_entry(
    name: str,
    project_name: str,
    target: str | None = None,
    credentials: dict | None = None,
    collector: dict | None = None,
) -> None:
    """Read config.json, add/update harnesses.<name>, write back with 0o600.

    If target + credentials are provided, writes the full entry.
    If only project_name, updates only that field (leaves other fields alone).
    If the file doesn't exist, creates it with just this entry under
    harnesses:.
    """
    config_path = str(CONFIG_FILE)
    config = load_config(config_path)

    if not config:
        config = {"harnesses": {}}

    if target is not None and credentials is not None:
        entry: dict = {"project_name": project_name, **backend_fields(target, credentials)}
        if collector is not None:
            entry["collector"] = collector
        set_value(config, f"harnesses.{name}", entry)
    else:
        set_value(config, f"harnesses.{name}.project_name", project_name)
        if collector is not None:
            set_value(config, f"harnesses.{name}.collector", collector)

    if dry_run():
        info(f"would write harness entry '{name}' to {config_path}")
        return

    save_config(config, config_path)


def remove_harness_entry(name: str) -> None:
    """Remove user tracing settings and remove harnesses.<name> from personal config.

    Managed configuration stays in place.
    """
    if not dry_run():
        from core.common import remove_harness_env

        # The tracing switch lives outside config.json. Clear the user's
        # previous choice so a later installation starts with a fresh default.
        remove_harness_env(name)
    if uses_system_config():
        return
    config_path = str(CONFIG_FILE)
    config = load_config(config_path)

    if not config:
        return

    harnesses = config.get("harnesses")
    if not isinstance(harnesses, dict) or name not in harnesses:
        return

    if dry_run():
        info(f"would remove harness entry '{name}' from {config_path}")
        return

    delete_value(config, f"harnesses.{name}")
    save_config(config, config_path)


def list_installed_harnesses() -> list[str]:
    """Return the list of keys under harnesses.* in config.json.

    Returns empty list if config is missing.
    """
    config_path = str(CONFIG_FILE)
    config = load_config(config_path)

    if not config:
        return []

    harnesses = config.get("harnesses")
    if not isinstance(harnesses, dict):
        return []

    return list(harnesses.keys())


def harness_dir(harness: str) -> Path:
    """Where install.sh put a harness: ``~/.arize/harness/tracing/<harness>``.

    Only used to clean up what older installs registered there.
    """
    sub_name = harness.replace("-", "_")
    return INSTALL_DIR / "tracing" / sub_name


def install_skills(harness: str, target_dir: Path | None = None) -> None:
    """Copy a harness's packaged skills into ``target_dir/.agents/skills/`` (default: cwd)."""
    from core.setup.assets import install_skills as _install_skills

    _install_skills(harness, target_dir)


def remove_harness_files(harness: str, target_dir: Path | None = None) -> None:
    """Remove the files setup wrote for a harness, plus skill symlinks from older installs.

    Exits 1 if a file can't be removed; it stays in the manifest so uninstall can retry.
    """
    from core.setup.assets import AssetError, manifest_path, remove_old_skill_links, uninstall_files

    remove_old_skill_links(harness, target_dir)
    if not uninstall_files(harness):
        message = (
            f"some files setup wrote for {harness} could not be removed (listed above); they stay in "
            f"{manifest_path()} so `arize-harness uninstall {harness}` can retry"
        )
        err(message)
        raise AssetError(message)
