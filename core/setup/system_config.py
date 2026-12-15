"""Write the root-owned, locally readable macOS managed configuration."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

import core.config as _config
from core.config import holds_text, load_config
from core.setup import (
    _BACKEND_KEYS,
    _backend_from_env,
    ask_content_logging,
    backend_fields,
    dry_run,
    err,
    info,
    non_interactive,
    prompt_backend,
    prompt_project_name,
    prompt_user_id,
)

_MODE = 0o644
_CHMOD = "/bin/chmod"


def system_scope_supported() -> bool:
    return sys.platform == "darwin"


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _path() -> Path:
    return Path(_config.SYSTEM_CONFIG_FILE)


def _acl(path: Path) -> list:
    """The ACL entries ``ls -le`` shows for ``path``, e.g. ``["user:alice allow read"]``."""
    result = subprocess.run(["/bin/ls", "-led", str(path)], capture_output=True, text=True, check=False)
    entries = []
    for line in result.stdout.splitlines()[1:]:
        _, sep, entry = line.partition(": ")
        if sep:
            entries.append(entry.strip())
    return entries


def _clear_acl(path: Path) -> None:
    """Remove legacy named-user ACLs; ordinary mode bits now grant read access."""
    subprocess.run([_CHMOD, "-N", str(path)], check=True, capture_output=True)


def _is_current(path: Path, text: str) -> bool:
    if path.is_symlink() or not holds_text(str(path), text):
        return False
    st = path.stat()
    return st.st_uid == 0 and st.st_gid == 0 and (st.st_mode & 0o777) == _MODE and not _acl(path)


def _write(path: Path, config: dict) -> None:
    """Atomically write root:wheel 0644, without exposing a partially written policy."""
    text = json.dumps(config, indent=2, sort_keys=True)
    if dry_run():
        info(f"would write {path} (root:wheel 0644, readable by local accounts)")
        return
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    for directory in (path.parent.parent, path.parent):
        if directory.is_symlink():
            err(f"Refusing a symlinked system config directory: {directory}")
            sys.exit(1)
        os.chown(directory, 0, 0)
        os.chmod(directory, 0o755)
        _clear_acl(directory)
    if path.exists() and _is_current(path, text):
        info(f"System config is current: {path}")
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config.json.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chown(tmp, 0, 0)
        os.chmod(tmp, _MODE)
        _clear_acl(Path(tmp))
        os.replace(tmp, path)
    except (OSError, subprocess.CalledProcessError) as e:
        Path(tmp).unlink(missing_ok=True)
        err(f"Cannot write the system config {path}: {e}")
        sys.exit(1)
    info(f"Wrote the system config {path} (readable by local accounts)")


def write_system_config(harness: Optional[str], *, harnesses: Optional[list[str]] = None) -> None:
    """Write the backend, user ID and logging settings, plus ``harness``'s project, to the system config."""
    path = _path()
    try:
        config = load_config(str(path))
    except ValueError as e:
        err(f"{e}. Nothing was changed.")
        sys.exit(1)

    if non_interactive():
        target, credentials = _backend_from_env(strict="target" in config)
    else:
        target, credentials = prompt_backend()
    user_id = prompt_user_id() or str(config.get("user_id") or "")

    for key in _BACKEND_KEYS:
        config.pop(key, None)
    config.update(backend_fields(target, credentials))
    if user_id:
        config["user_id"] = user_id
    config["logging"] = ask_content_logging()
    requested = harnesses if harnesses is not None else [harness] if harness else []
    previous = config.get("harnesses")
    previous = previous if isinstance(previous, dict) else {}
    entries = {} if harnesses is not None else dict(previous)
    for name in requested:
        if harnesses is not None:
            # A complete policy must not retain obsolete per-harness credentials
            # or projects generated for a previously assigned employee.
            entry = {}
            project_config = {key: value for key, value in config.items() if key != "harnesses"}
        else:
            saved = previous.get(name)
            entry = dict(saved) if isinstance(saved, dict) else {}
            project_config = config
        entry["project_name"] = prompt_project_name(name, target, project_config, user_id)
        entries[name] = entry
    if requested or harnesses is not None:
        config["harnesses"] = entries
    _write(path, config)


def remove_system_config() -> None:
    """Remove the system config, then its folder and the Arize folder if they are left empty."""
    path = _path()
    if not path.exists() and not path.is_symlink():
        info(f"No system config at {path}")
    elif dry_run():
        info(f"would remove {path}")
        return
    else:
        path.unlink()
        info(f"Removed the system config {path}")
    for folder in (path.parent, path.parent.parent):
        try:
            folder.rmdir()
        except OSError:
            break
