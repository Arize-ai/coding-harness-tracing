"""``arize-harness setup | uninstall | status | update``: install.sh's commands, run from the installed package.

Imported by ``core/cli.py`` only once one of these subcommands is chosen, never
on the ``hook`` path, so it may import ``core.setup`` (and with it ``json5``).
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import List, Optional

import core
import core.config as _config
from core import install_table
from core.config import load_config, migrate_yaml_config
from core.constants import HARNESSES
from core.runtime import is_binary
from core.setup import (
    INSTALL_DIR,
    VENV_DIR,
    NotRegistered,
    dry_run,
    err,
    info,
    is_harness_installed,
    list_installed_harnesses,
    migrate_personal_config,
    non_interactive,
    preflight_backend_replacement,
    print_color,
    set_config_scope,
    system_config,
    uses_system_config,
    warn,
)
from core.setup.runner import (
    DIST_NAME,
    INSTALL_HINT,
    SetupRefused,
    arize_harness_path,
    is_system_uv_install,
    require_setup_writes,
    setup_write_refusal,
    system_upgrade_command,
)

INSTALL_SH_UPDATE = (
    "curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- update"
)


def header(msg: str) -> None:
    print("")
    print_color(msg, "blue")
    print("")


# ---------------------------------------------------------------------------
# Install type
# ---------------------------------------------------------------------------


def on_windows() -> bool:
    return os.name == "nt"


def running_from_install_venv() -> bool:
    """True when this interpreter is ``~/.arize/harness/venv``, the venv install.sh and install.bat create."""
    try:
        return Path(sys.prefix).resolve() == VENV_DIR.resolve()
    except OSError:
        return False


def update_hint() -> str:
    """One line telling the user how to update this install, based on how it was installed."""
    if is_binary():
        return f"This is a binary install ({arize_harness_path()}); download a new arize-harness binary to replace it."
    if running_from_install_venv():
        if on_windows():
            return "This is an install.bat install; update it with `install.bat update`."
        return f"This is an install.sh install; update it by re-running install.sh: `{INSTALL_SH_UPDATE}`."
    reason = setup_write_refusal()
    if reason is None:
        prefix = Path(sys.prefix)
        if is_system_uv_install():
            return (
                f"This is a system-wide uv tool install; update it with `{system_upgrade_command()}`, "
                "run as root with the same uv environment variables it was installed with."
            )
        if (prefix / "uv-receipt.toml").is_file():
            return f"This is a uv tool install; update it with `uv tool upgrade {DIST_NAME}`."
        if (prefix / "pipx_metadata.json").is_file():
            return f"This is a pipx install; update it with `pipx upgrade {DIST_NAME}`."
    return f"{reason or 'this is not a persistent install'}; {INSTALL_HINT}."


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


def _detection_mark(key: str) -> str:
    values = install_table.detection_values(key)
    if values is None:
        return "not detected automatically"
    home, bin_name = values
    return "detected" if is_harness_installed(home_subdir=home, bin_name=bin_name) else "not detected"


def _prompt_harnesses(parser: argparse.ArgumentParser) -> List[str]:
    """List every harness with its detection mark and read a comma-separated choice.

    Every name is checked before any is set up, so a typo changes nothing.
    """
    aliases = {key: alias for alias, key in install_table.ALIASES.items()}
    print("Harnesses:")
    print("")
    for key in HARNESSES:
        name = f"{key} ({aliases[key]})" if key in aliases else key
        print(f"  {name:<22} {_detection_mark(key)}")
    print("")
    try:
        answer = input("Harnesses to set up (comma-separated): ")
    except (EOFError, KeyboardInterrupt):
        print("")
        parser.error("no harness given")
    names = [name.strip() for name in answer.split(",") if name.strip()]
    if not names:
        parser.error("no harness given")
    keys: List[str] = []
    for name in names:
        resolved = install_table.resolve(name)
        if resolved is None:
            parser.error(f"unknown harness '{name}'")
        if resolved not in keys:
            keys.append(resolved)
    return keys


def _setup_one(key: str, with_skills: bool, backend: Optional[str]) -> bool:
    """Set up one harness; returns False if its hooks could not be registered."""
    header(f"Installing {key} tracing")
    if not uses_system_config():
        # Before the YAML migration below, which writes; the installer resolves it again, with output.
        preflight_backend_replacement(key, quiet=True)
        info("Migrating legacy config.yaml to config.json (if present)...")
        if migrate_yaml_config():
            print("Migrated config.yaml -> config.json")

    if backend and not non_interactive() and not uses_system_config():
        entry = (load_config().get("harnesses") or {}).get(key)
        if isinstance(entry, dict) and "target" in entry:
            warn(f"{key} is already configured for {entry['target']}; keeping it and ignoring --backend {backend}")

    installer = install_table.load(key)
    try:
        if with_skills and "with_skills" in inspect.signature(installer.install).parameters:
            installer.install(with_skills=True)
        else:
            if with_skills:
                warn(f"{key} has no skills to install; ignoring --with-skills")
            installer.install()
        if not with_skills and os.environ.get("ARIZE_SKIP_SKILL_REFRESH") != "1":
            from core.setup.assets import refresh_existing_skills

            refresh_existing_skills(key)
    except NotRegistered as e:
        err(str(e))
        return False
    info("Setup complete!")
    return True


def _refresh_files() -> None:
    """Rewrite files recorded by a different package version, if this install may write."""
    from core.setup.assets import refresh_and_report

    refresh_and_report()


def _setup_system_config(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """``setup --scope system`` as root: write the system config, register no hooks."""
    key = None
    if args.harness is not None:
        key = install_table.resolve(args.harness)
        if key is None:
            parser.error(f"unknown harness '{args.harness}'")
    names = None
    if args.harnesses is not None:
        names = []
        for name in args.harnesses:
            resolved = install_table.resolve(name)
            if resolved is None or resolved == "copilot":
                parser.error(f"unsupported system harness '{name}'")
            if resolved not in names:
                names.append(resolved)
    system_config.write_system_config(key, harnesses=names)
    return 0


def cmd_setup(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    # Checked before any prompt: hooks registered from a temporary install would break.
    try:
        require_setup_writes()
    except SetupRefused:
        return 1
    if args.non_interactive:
        os.environ["ARIZE_NONINTERACTIVE"] = "1"
    if args.backend:
        os.environ["ARIZE_BACKEND"] = args.backend

    if args.sync and (
        args.scope != "system" or system_config.is_root() or args.harness is not None or args.harnesses is not None
    ):
        parser.error("--sync requires --scope system as a user, without a harness argument")
    if args.harnesses is not None and (
        args.scope != "system" or not system_config.is_root() or args.harness is not None
    ):
        parser.error("--harnesses is for root setup --scope system, without a harness argument")

    # Managed configuration also governs setup invoked without an explicit scope.
    if not system_config.is_root() and _config.effective_config_path() == str(_config.SYSTEM_CONFIG_FILE):
        args.scope = "system"

    if args.scope == "system":
        if not system_config.system_scope_supported():
            err("--scope system is macOS-only. Nothing was changed.")
            return 2
        if system_config.is_root():
            return _setup_system_config(args, parser)
        if args.backend:
            parser.error("--backend can't be used with --scope system: the backend comes from the system config")
        set_config_scope("system")

    if args.sync:
        from core.setup.managed import synchronize

        return synchronize(lambda key: _setup_one(key, args.with_skills, args.backend))

    if args.harness is not None:
        key = install_table.resolve(args.harness)
        if key is None:
            parser.error(f"unknown harness '{args.harness}'")
        keys = [key]
    elif args.non_interactive:
        parser.error("setup --non-interactive needs a harness name")
    else:
        keys = _prompt_harnesses(parser)

    from core.setup.managed import operation_lock

    with operation_lock() if uses_system_config() else nullcontext():
        if uses_system_config():
            migrate_personal_config()
        registered = [_setup_one(key, args.with_skills, args.backend) for key in keys]
        # also refresh files from other harnesses
        _refresh_files()
    return 0 if all(registered) else 1


# ---------------------------------------------------------------------------
# uninstall
# ---------------------------------------------------------------------------


def _uninstall_system_scope(args: argparse.Namespace) -> Optional[int]:
    """Handle ``--scope system``: as root remove the system config; else keep config files. None to continue."""
    if not system_config.system_scope_supported():
        err("--scope system is macOS-only. Nothing was changed.")
        return 2
    if args.harness is None and not args.all:
        if not system_config.is_root():
            err("uninstall --scope system without a harness or --all removes the system config; run it as root.")
            return 2
        header("Removing the system config")
        system_config.remove_system_config()
        return 0
    if system_config.is_root():
        err("Run uninstall --scope system with a harness or --all as the user whose hooks to remove, not root.")
        return 2
    set_config_scope("system")
    return None


def _system_harnesses() -> List[str]:
    """The harnesses in the system config, or [] if it can't be read."""
    try:
        harnesses = load_config(str(_config.SYSTEM_CONFIG_FILE)).get("harnesses")
    except (OSError, ValueError):
        return []
    return list(harnesses) if isinstance(harnesses, dict) else []


def cmd_uninstall(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    managed = _config.effective_config_path() == str(_config.SYSTEM_CONFIG_FILE)
    if not system_config.is_root() and managed:
        args.scope = "system"
    if args.scope == "system" and not system_config.is_root() and system_config.system_scope_supported():
        from core.setup.managed import operation_lock

        try:
            with operation_lock():
                return _cmd_uninstall(args, parser)
        except (OSError, ValueError) as e:
            err(f"Cannot remove managed setup: {e}")
            return 1
    return _cmd_uninstall(args, parser)


def _uninstall_inventory(path: Path) -> list[str]:
    """Read cleanup history strictly; only a missing file means no history."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("harnesses", {}), dict):
        raise ValueError(f"Invalid harness inventory: {path}")
    return list(data.get("harnesses", {}))


def _full_uninstall_harnesses() -> list[str]:
    from core.setup.assets import manifest_path

    if uses_system_config():
        from core.setup.managed import ManagedState

        migrate_personal_config(strict=True)
        names = _uninstall_inventory(Path(_config.CONFIG_FILE))
        names += _uninstall_inventory(Path(_config.SYSTEM_CONFIG_FILE))
        names += list(ManagedState.read().harnesses)
    else:
        names = list_installed_harnesses()
    names += _uninstall_inventory(manifest_path())
    if uses_system_config():
        for name in names:
            key = install_table.resolve(name)
            if key is None:
                raise ValueError(f"Cannot remove unknown harness: {name}")
            if key == "copilot":
                raise ValueError("Copilot needs per-repository cleanup before full managed removal")
    return list(dict.fromkeys(names))


def _cmd_uninstall(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.harness is not None and args.all:
        parser.error("give a harness name or --all, not both")
    if args.confirm_legacy_hooks_cleaned and not args.all:
        parser.error("--confirm-legacy-hooks-cleaned requires --all")
    if args.scope == "system":
        rc = _uninstall_system_scope(args)
        if rc is not None:
            return rc
    if args.harness is not None:
        key = install_table.resolve(args.harness)
        if key is None:
            parser.error(f"unknown harness '{args.harness}'")
        header(f"Uninstalling {key} tracing")
        try:
            install_table.load(key).uninstall()
        except (OSError, ValueError) as e:
            err(f"Cannot uninstall {key}: {e}")
            return 1
        _refresh_files()
        return 0
    if not args.all:
        err("uninstall needs a harness name, or --all to remove everything. Nothing was changed.")
        return 2

    if VENV_DIR.is_dir() and not args.confirm_legacy_hooks_cleaned:
        err(
            "Kept the installation: an old venv may still be used by hooks, including Copilot hooks in other "
            "repositories. Remove the hooks from each repository with `arize-harness uninstall copilot`, "
            "clean up any other hooks using the old venv, then run "
            "`arize-harness uninstall --all --confirm-legacy-hooks-cleaned`."
        )
        return 1

    from core.setup.wipe import wipe_shared_runtime

    header("Full uninstall")
    # Each harness's uninstall first, so registrations outside the install dir
    # (settings.json hooks, config.toml notify, ...) go before the runtime does.
    failed = []
    try:
        names = _full_uninstall_harnesses()
    except (OSError, ValueError) as e:
        err(f"Cannot read uninstall inventory; kept ~/.arize/harness for retry: {e}")
        return 1
    for name in names:
        key = install_table.resolve(name)
        if key is None:
            warn(f"Unknown harness: {name} (skipping)")
            continue
        info(f"Uninstalling {key} tracing...")
        try:
            install_table.load(key).uninstall()
        except (Exception, SystemExit) as e:
            warn(f"{key} uninstall failed (continuing): {e}")
            failed.append(key)
    if failed:
        err(f"Kept ~/.arize/harness so a re-run can retry: {', '.join(failed)}.")
        return 1
    # Keep the running package, which may live under ~/.arize/harness.
    wipe_shared_runtime(keep_running_package=True, keep_config=uses_system_config())
    return 0


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    from core.setup.status import main as status_main

    return status_main(["--json"] if args.json else [])


def _tracing_harness(name: str) -> str:
    key = install_table.resolve(name)
    if key is None:
        raise argparse.ArgumentTypeError(f"unknown harness '{name}'")
    return key


def cmd_tracing(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Change tracing for integrations installed for the current user."""
    from core.common import set_harness_tracing
    from core.setup.status import _registration_state

    try:
        configured = _config.load_effective_config().get("harnesses", {})
    except (OSError, ValueError):
        err("Cannot read the active harness configuration.")
        return 1
    if not isinstance(configured, dict):
        err("Invalid harness configuration.")
        return 1
    name = args.harness
    candidates = sorted(HARNESSES) if args.all else [name]
    targets = []
    for key in candidates:
        if not isinstance(configured.get(key), dict):
            continue
        # A configured harness can be awaiting setup. A hook still counts as
        # installed if it points to an executable that has since gone missing.
        registered, _, missing_command = _registration_state(key)
        if registered or missing_command:
            targets.append(key)
    if not targets:
        if name:
            err(f"{name}: tracing integration is not installed.")
            return 1
        print("No tracing integrations installed.")
        return 0

    failed = False
    for key in targets:
        try:
            set_harness_tracing(key, args.enabled)
        except (OSError, ValueError):
            err(f"{key}: could not update tracing settings.")
            failed = True
        else:
            print(f"{key}: tracing {'enabled' if args.enabled else 'disabled'}.")
    return int(failed)


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def cmd_update(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Print how to update this install and exit 1 without changing anything.

    Setup needn't be re-run: hooks run the command link, which follows the upgrade.
    """
    err(f"{update_hint()} Nothing was changed.")
    return 1


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arize-harness", description="Arize coding harness tracing.")
    parser.add_argument("--version", action="store_true", help="print the installed version and exit")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # Dispatched by core/cli.py before this parser runs; listed for --help only.
    sub.add_parser("hook", help="run a harness hook (arize-harness hook --list)", add_help=False)

    harness_names = ", ".join([*install_table.ALIASES, *install_table.INSTALLERS])
    setup = sub.add_parser("setup", help="set up tracing for a harness", description=f"Harnesses: {harness_names}.")
    setup.add_argument("harness", nargs="?", help="harness to set up; omit to choose from a list")
    setup.add_argument("--backend", choices=("arize", "phoenix"), help="skip the backend menu")
    setup.add_argument(
        "--non-interactive",
        "-y",
        action="store_true",
        help="ask nothing; read settings from the environment",
    )
    setup.add_argument(
        "--scope",
        choices=("user", "system"),
        default="user",
        help="config file to set up: user (~/.arize/harness/config.json) or system (macOS; root writes it, "
        "users register hooks against it)",
    )
    setup.add_argument("--sync", action="store_true", help="as a user, reconcile hooks with the system harness list")
    setup.add_argument("--harnesses", nargs="*", help="as root with --scope system, replace the complete harness list")
    setup.add_argument("--with-skills", action="store_true", help="copy harness skills into .agents/skills/")
    setup.set_defaults(func=cmd_setup, parser=setup)

    uninstall = sub.add_parser(
        "uninstall", help="remove tracing for one harness, or everything", description=f"Harnesses: {harness_names}."
    )
    uninstall.add_argument("harness", nargs="?", help="harness to remove")
    uninstall.add_argument(
        "--all", action="store_true", help="remove every harness, then ~/.arize/harness config, state and logs"
    )
    uninstall.add_argument(
        "--confirm-legacy-hooks-cleaned",
        action="store_true",
        help="confirm hooks in all repositories that use the old venv have been removed before full uninstall",
    )
    uninstall.add_argument(
        "--scope",
        choices=("user", "system"),
        default="user",
        help="system: as root, remove the system config; with a harness or --all, keep ~/.arize/harness/config.json",
    )
    uninstall.set_defaults(func=cmd_uninstall, parser=uninstall)

    status = sub.add_parser("status", help="report configured harnesses and whether their hooks are wired up")
    status.add_argument(
        "--json",
        action="store_true",
        help="machine-readable JSON; exit 0 all wired up, 1 nothing configured, 2 hooks missing",
    )
    status.set_defaults(func=cmd_status, parser=status)

    for name, enabled in (("enable-tracing", True), ("disable-tracing", False)):
        toggle = sub.add_parser(name, help=f"{'enable' if enabled else 'disable'} tracing for installed harnesses")
        target = toggle.add_mutually_exclusive_group(required=True)
        target.add_argument("harness", nargs="?", type=_tracing_harness, help="installed harness to change")
        target.add_argument("--all", action="store_true", help="change every installed tracing integration")
        toggle.set_defaults(func=cmd_tracing, parser=toggle, enabled=enabled)

    update = sub.add_parser("update", help="print the command that updates this install")
    update.set_defaults(func=cmd_update, parser=update)
    return parser


def run(argv: List[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(f"arize-harness {core.version()}")
        return 0
    if getattr(args, "func", None) is None:
        parser.print_help()
        return 0
    if args.command in {"enable-tracing", "disable-tracing"} or (
        args.command in {"setup", "uninstall"} and not dry_run()
    ):
        from core.common import FileLock

        # Keep the lock outside the user's installation: failed validation and
        # system-wide setup must not create files in their home directory.
        # A private per-user directory prevents other users replacing the lock.
        identity = str(INSTALL_DIR.parent).encode("utf-8")
        uid = str(os.getuid()) if hasattr(os, "getuid") else os.environ.get("USERNAME", "user")
        lock_dir = Path(tempfile.gettempdir()) / f"arize-harness-locks-{uid}"
        lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if hasattr(os, "getuid") and (
            lock_dir.is_symlink() or lock_dir.stat().st_uid != os.getuid() or lock_dir.stat().st_mode & 0o077
        ):
            err("Cannot use tracing setup lock directory.")
            return 1
        lock = lock_dir / (hashlib.sha256(identity).hexdigest() + ".lock")
        try:
            with FileLock(lock, break_on_timeout=False):
                return args.func(args, args.parser)
        except TimeoutError:
            err("Another tracing setup command is in progress. Try again.")
            return 1
    return args.func(args, args.parser)
