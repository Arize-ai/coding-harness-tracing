"""Write and remove the macOS system config, which only root and one reader can read."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

if sys.platform != "win32":  # system scope is macOS-only
    import pwd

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

_MODE = 0o400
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


def _set_reader(path: Path, reader: str) -> None:
    """Replace ``path``'s ACL with read access for ``reader``."""
    subprocess.run([_CHMOD, "-N", str(path)], check=True, capture_output=True)
    subprocess.run([_CHMOD, "+a", f"{reader} allow read", str(path)], check=True, capture_output=True)


def _is_current(path: Path, text: str, reader: str) -> bool:
    if path.is_symlink() or not holds_text(str(path), text):
        return False
    st = path.stat()
    return (
        st.st_uid == 0
        and st.st_gid == 0
        and (st.st_mode & 0o777) == _MODE
        and _acl(path) == [f"user:{reader} allow read"]
    )


def _write(path: Path, config: dict, reader: str) -> None:
    """Write ``config`` to ``path`` as root:wheel 0400 with a read ACL for ``reader``; skips an unchanged file."""
    text = json.dumps(config, indent=2)
    if dry_run():
        info(f"would write {path} (root:wheel 0400, readable by {reader})")
        return
    if path.exists() and _is_current(path, text, reader):
        info(f"System config is current: {path}")
        return
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config.json.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chown(tmp, 0, 0)
        os.chmod(tmp, _MODE)
        # Owner, mode and ACL go on before the move, so the file is never readable by anyone else.
        _set_reader(Path(tmp), reader)
        os.replace(tmp, path)
    except (OSError, subprocess.CalledProcessError) as e:
        Path(tmp).unlink(missing_ok=True)
        err(f"Cannot write the system config {path}: {e}")
        sys.exit(1)
    info(f"Wrote the system config {path} (readable by {reader})")


def write_system_config(harness: Optional[str], reader: str) -> None:
    """Write the backend, user ID and logging settings, plus ``harness``'s project, to the system config."""
    try:
        pwd.getpwnam(reader)
    except KeyError:
        err(f"--reader {reader}: no such user. Nothing was changed.")
        sys.exit(2)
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
    if harness:
        harnesses = config.get("harnesses")
        if not isinstance(harnesses, dict):
            harnesses = config["harnesses"] = {}
        entry = harnesses.get(harness)
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry["project_name"] = prompt_project_name(harness, target, config, user_id)
        harnesses[harness] = entry
    _write(path, config, reader)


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
