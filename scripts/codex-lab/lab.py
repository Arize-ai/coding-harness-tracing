#!/usr/bin/env python3
"""Manage an isolated, loopback-only Codex investigation pod using Podman."""

import contextlib
import fcntl
import functools
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
POD = "arize-codex-lab"
CODEX = POD + "-codex"
PHOENIX = POD + "-phoenix"
IMAGE = "localhost/arize-codex-lab:codex-0.179.0"
PHOENIX_IMAGE = "docker.io/arizephoenix/phoenix:version-23.2.0"
LABEL_KEY = "io.arize.codex-lab"
LABEL = LABEL_KEY + "=v1"
HOME_VOLUME = POD + "-home"
PHOENIX_VOLUME = POD + "-data"


def port() -> int:
    value = int(os.environ.get("CODEX_LAB_PORT", "6006"))
    if not 1 <= value <= 65535:
        raise ValueError("invalid lab port")
    return value


def url() -> str:
    return f"http://127.0.0.1:{port()}"


def locked(function):
    """Serialize helper resource mutations across checkouts and processes."""

    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        path = Path(tempfile.gettempdir()) / f"arize-codex-lab-{os.getuid()}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return function(*args, **kwargs)

    return wrapped


def check_port(pod: dict) -> None:
    bindings = pod.get("InfraConfig", {}).get("PortBindings", {}).get("6006/tcp", [])
    if bindings != [{"HostIp": "127.0.0.1", "HostPort": str(port())}]:
        raise RuntimeError("existing pod port conflict, use its CODEX_LAB_PORT or down first")


def run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    kwargs.setdefault("check", True)
    return subprocess.run(["podman", *args], text=True, **kwargs)


def copy_regular(source: Path, target: Path) -> None:
    fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW) if not source.is_symlink() else None
    if fd is None:
        raise RuntimeError("build input must be a regular file")
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise RuntimeError("build input must be a regular file")
    with os.fdopen(fd, "rb") as source_file, target.open("wb") as target_file:
        shutil.copyfileobj(source_file, target_file)


@contextlib.contextmanager
def build_context(source: Path = ROOT):
    """Copy only package sources and declared package assets. Never follow links."""
    with tempfile.TemporaryDirectory(prefix="codex-lab-build-") as directory:
        staged = Path(directory)
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            copy_regular(source / name, staged / name)
        for package in ("core", "tracing"):
            for file in (source / package).rglob("*"):
                relative = file.relative_to(source)
                if any(p.startswith(".") or p in ("__pycache__", "node_modules") for p in relative.parts):
                    # The Claude plugin descriptor is an installed package asset.
                    if relative.as_posix() != "tracing/claude_code/.claude-plugin/plugin.json":
                        continue
                if file.is_symlink() or any(parent.is_symlink() for parent in file.parents if parent != source):
                    continue
                if not file.is_file() or file.suffix not in (".py", ".json", ".md", ".ts"):
                    continue
                target = staged / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                copy_regular(file, target)
        target = staged / "lab"
        target.mkdir()
        for name in ("record.py", "notify.py", "inside.py"):
            copy_regular(HERE / name, target / name)
        copy_regular(HERE / "Containerfile", staged / "Containerfile")
        yield staged


def build() -> None:
    with build_context() as staged:
        run(["build", "--tag", IMAGE, str(staged)])


def inspect_pod():
    exists = run(["pod", "exists", POD], capture_output=True, check=False)
    if exists.returncode == 1:
        return None
    if exists.returncode != 0:
        raise RuntimeError("Podman is unavailable")
    data = json.loads(run(["pod", "inspect", POD], capture_output=True).stdout)
    pod = data[0] if isinstance(data, list) else data
    if pod.get("Labels", {}).get(LABEL_KEY) != "v1":
        raise RuntimeError("pod ownership conflict")
    for container in pod.get("Containers", []):
        if container["Id"] == pod.get("InfraContainerID"):
            continue
        info = json.loads(run(["inspect", container["Id"]], capture_output=True).stdout)[0]
        if info.get("Config", {}).get("Labels", {}).get(LABEL_KEY) != "v1":
            raise RuntimeError("container ownership conflict")
    return pod


def ensure_volume(name: str) -> None:
    existing = run(["volume", "exists", name], capture_output=True, check=False)
    if existing.returncode == 0:
        volume = json.loads(run(["volume", "inspect", name], capture_output=True).stdout)[0]
        if volume.get("Labels", {}).get(LABEL_KEY) != "v1":
            raise RuntimeError("volume ownership conflict")
    elif existing.returncode == 1:
        run(["volume", "create", "--label", LABEL, name], capture_output=True)
    else:
        raise RuntimeError("Podman volume check failed")


def codex_id(pod: dict | None = None) -> str:
    observed = inspect_pod() if pod is None else pod
    if observed is not None:
        for container in observed.get("Containers", []):
            if container.get("Name") == CODEX:
                return container["Id"]
    raise RuntimeError("owned Codex container missing from lab pod")


def wait_ready(timeout: float = 120) -> None:
    container_id = codex_id()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url() + "/healthz", timeout=2) as response:
                if response.status == 200:
                    run(["exec", container_id, "python3", "/opt/lab/inside.py", "ready"], capture_output=True)
                    return
        except (OSError, subprocess.CalledProcessError):
            time.sleep(1)
    raise RuntimeError("lab readiness timed out")


@locked
def up() -> None:
    requested_port = port()
    existing = inspect_pod()
    if existing is not None:
        check_port(existing)
        wait_ready(10)
        print("Lab already running: " + url())
        return
    ensure_volume(HOME_VOLUME)
    ensure_volume(PHOENIX_VOLUME)
    pod_id = run(
        ["pod", "create", "--name", POD, "--label", LABEL, "--publish", f"127.0.0.1:{requested_port}:6006"],
        capture_output=True,
    ).stdout.strip()
    try:
        run(
            [
                "run",
                "-d",
                "--pod",
                pod_id,
                "--name",
                PHOENIX,
                "--label",
                LABEL,
                "--env",
                "PHOENIX_ENABLE_AUTH=false",
                "--env",
                "PHOENIX_WORKING_DIR=/data",
                "--volume",
                PHOENIX_VOLUME + ":/data",
                PHOENIX_IMAGE,
            ],
            capture_output=True,
        )
        run(
            [
                "run",
                "-d",
                "--pod",
                pod_id,
                "--name",
                CODEX,
                "--label",
                LABEL,
                "--security-opt",
                "label=disable",
                "--volume",
                HOME_VOLUME + ":/home/codex",
                IMAGE,
            ],
            capture_output=True,
        )
        wait_ready()
    except BaseException:
        run(["pod", "rm", "-f", pod_id], capture_output=True)
        raise
    print("Lab ready: " + url())


@locked
def down() -> None:
    existing = inspect_pod()
    if existing is not None:
        run(["pod", "rm", "-f", existing["Id"]], capture_output=True)
    print("Lab pod removed. Named volumes preserved.")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in {"build", "up", "down", "shell", "codex", "login", "status", "smoke"}:
        print("usage: lab.py build|up|down|shell|codex|login|status|smoke", file=sys.stderr)
        return 2
    command, *extra = args
    if command not in {"codex", "login"} and extra:
        print("lab: unexpected arguments", file=sys.stderr)
        return 2
    if command == "login" and extra not in ([], ["--with-api-key"]):
        print("lab: use login or login --with-api-key (key on stdin)", file=sys.stderr)
        return 2
    try:
        if command in {"build", "up", "down"}:
            {"build": build, "up": up, "down": down}[command]()
        elif command == "status":
            existing = inspect_pod()
            if existing is None:
                print("Lab is down")
            else:
                check_port(existing)
                wait_ready(5)
                print("Lab ready: " + url())
        else:
            container_id = codex_id()
            if command == "smoke":
                run(["exec", container_id, "python3", "/opt/lab/inside.py", "smoke"])
            elif command == "shell":
                run(["exec", "-it", container_id, "bash"])
            elif command == "login":
                options = ["-i"] if extra else ["-it"]
                run(["exec", *options, container_id, "codex", "login", *(extra or ["--device-auth"])])
            else:
                options = ["-it"] if sys.stdin.isatty() else ["-i"]
                run(["exec", *options, container_id, "codex", *extra])
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        # Never print subprocess argv: user-supplied Codex args can contain secrets.
        detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(f"lab: operation failed ({detail})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
