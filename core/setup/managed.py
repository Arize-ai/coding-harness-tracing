"""Reconcile one user's registrations with the complete system policy."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import TextIOBase
from pathlib import Path
from typing import Callable, Iterator, Literal, TextIO, cast

import core.config as config
import core.setup as setup
from core import install_table

Outcome = Literal["pending", "ready", "error"]


@contextmanager
def operation_lock() -> Iterator[None]:
    """Serialize managed setup and removal; keep the lock outside the removable runtime directory."""
    if setup.dry_run():
        yield
        return
    import fcntl

    path = setup.INSTALL_DIR.parent / "setup.lock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


class _LogStream(TextIOBase):
    def __init__(self, original: TextIO, log: TextIO):
        self.original, self.log = original, log

    def write(self, text: str) -> int:
        self.original.write(text)
        self.log.write(text)
        self.log.flush()
        return len(text)

    def flush(self) -> None:
        self.original.flush()
        if not self.log.closed:
            self.log.flush()


@contextmanager
def _log_output() -> Iterator[None]:
    if setup.dry_run():
        yield
        return
    path = setup.INSTALL_DIR / "logs" / "mdm.log"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 1_000_000:
        path.replace(path.with_suffix(".log.1"))
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as log:
        stdout = cast(TextIO, _LogStream(sys.stdout, log))
        stderr = cast(TextIO, _LogStream(sys.stderr, log))
        with redirect_stdout(stdout), redirect_stderr(stderr):
            yield


def state_path() -> Path:
    return setup.INSTALL_DIR / "state" / "mdm.json"


def desired_harnesses(policy: dict) -> list[str]:
    """Validate the managed set before any user files are changed."""
    entries = policy.get("harnesses")
    if not isinstance(entries, dict):
        raise ValueError("System config needs a harnesses mapping")
    result = []
    for name, entry in entries.items():
        key = install_table.resolve(name)
        if key is None or key == "copilot" or not isinstance(entry, dict):
            raise ValueError("System config contains an unsupported harness entry")
        backend = {**policy, **entry}
        target = backend.get("target")
        if target not in ("arize", "phoenix"):
            raise ValueError("System config needs a supported backend target")
        for field in ("endpoint", "api_key", "space_id"):
            if field in backend and not isinstance(backend[field], str):
                raise ValueError(f"System config needs a string {field}")
        required = ("api_key", "space_id") if target == "arize" else ("endpoint",)
        if any(not backend.get(field) for field in required):
            raise ValueError("System config has incomplete backend settings")
        if key not in result:
            result.append(key)
    return result


@dataclass
class ManagedState:
    revision: int
    harnesses: dict[str, Outcome]

    @classmethod
    def read(cls) -> ManagedState:
        path = state_path()
        if not path.exists():
            return cls(0, {})
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise ValueError("Unsupported managed setup state")
        revision, entries = data.get("revision"), data.get("harnesses")
        if not isinstance(revision, int) or not isinstance(entries, dict):
            raise ValueError("Invalid managed setup state")
        for name, outcome in entries.items():
            if (
                name not in install_table.INSTALLERS
                or name == "copilot"
                or outcome not in ("pending", "ready", "error")
            ):
                raise ValueError("Invalid managed setup state entry")
        return cls(revision, cast(dict[str, Outcome], entries))

    def save(self) -> None:
        if setup.dry_run():
            return
        path = state_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        text = json.dumps({"schema": 1, "revision": self.revision, "harnesses": self.harnesses}, indent=2) + "\n"
        if config.holds_text(path, text):
            return
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".mdm.")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(text)
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)


def eligible_user() -> bool:
    import pwd

    account = pwd.getpwuid(os.geteuid())
    return (
        account.pw_uid >= 501
        and not account.pw_name.startswith("_")
        and account.pw_shell.rsplit("/", 1)[-1] not in ("", "false", "nologin")
    )


def synchronize(install: Callable[[str], bool]) -> int:
    """Attempt every operation; retain failed and partial registrations for the next run."""
    path = Path(config.SYSTEM_CONFIG_FILE)
    try:
        if not path.is_file():
            raise ValueError(f"No system config at {path}")
        desired = desired_harnesses(config.load_config(str(path)))
        # Validate the same policy snapshot that this synchronization will apply.
        # Do this before the per-user lock, log, migration, or state writes.
        if "codex" in desired:
            from tracing.codex.install import preflight_client_compatibility

            try:
                preflight_client_compatibility()
            except setup.NotRegistered as e:
                setup.err(str(e))
                return 1
        revision = path.stat().st_mtime_ns
        if not eligible_user():
            raise ValueError("Managed setup requires a regular user account")
        with operation_lock():
            with _log_output():
                try:
                    setup.migrate_personal_config()
                    state = ManagedState.read()
                    return _synchronize(state, desired, revision, install)
                except (OSError, ValueError) as e:
                    setup.err(f"Cannot synchronize managed setup: {e}")
                    return 1
    except (OSError, ValueError) as e:
        setup.err(f"Cannot synchronize managed setup: {e}")
        return 1


def _synchronize(state: ManagedState, desired: list[str], revision: int, install: Callable[[str], bool]) -> int:
    failed = False
    operations = [(name, False) for name in state.harnesses if name not in desired]
    operations += [(name, True) for name in desired]
    for name, enabled in operations:
        # Persist before mutation: even an interrupted installer can leave hooks.
        state.harnesses[name] = "pending"
        state.save()
        try:
            if enabled:
                if not install(name):
                    raise ValueError("Hooks could not be registered")
            else:
                install_table.load(name).uninstall()
        except (Exception, SystemExit) as e:
            setup.err(f"Managed {'setup' if enabled else 'removal'} failed for {name}: {e}")
            state.harnesses[name] = "error"
            failed = True
        else:
            if enabled:
                state.harnesses[name] = "ready"
            else:
                state.harnesses.pop(name)
        state.save()
    state.revision = revision
    state.save()
    return 1 if failed else 0


def status(policy: dict) -> dict:
    """Describe this user's last sync without including policy values or credentials."""
    try:
        desired = desired_harnesses(policy)
        state = ManagedState.read()
        revision = Path(config.SYSTEM_CONFIG_FILE).stat().st_mtime_ns
        ready = (
            state.revision == revision
            and set(state.harnesses) == set(desired)
            and all(value == "ready" for value in state.harnesses.values())
        )
        outcome = "ready" if ready else "failed" if "error" in state.harnesses.values() else "pending"
        return {"status": outcome, "harnesses": state.harnesses}
    except (OSError, ValueError):
        return {"status": "failed", "harnesses": {}}
