"""Exercise detached worker imports from an installed wheel, outside the checkout."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.common import FileLock
from tests.core.test_otlp_proto import _pb_attrs, _pb_decode
from tests.core.test_wheel_install import wheel_dir  # noqa: F401
from tests.tracing.codex.test_notify_free_parity import hint, turn_records, write_rollout

pytestmark = [pytest.mark.slow, pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")]


@pytest.mark.parametrize("pythonpath", [False, True])
def test_installed_worker_ignores_project_shadow_packages(wheel_dir, tmp_path, pythonpath):  # noqa: F811
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", str(venv)], check=True, capture_output=True)
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    wheel = next(wheel_dir.glob("coding_harness_tracing-*.whl"))
    subprocess.run(
        ["uv", "pip", "install", "--python", str(python), "--no-deps", str(wheel)],
        check=True,
        capture_output=True,
    )
    project = tmp_path / "project"
    project.mkdir()
    marker = tmp_path / "shadow-executed"
    for package in ("core", "tracing"):
        directory = project / package
        directory.mkdir()
        (directory / "__init__.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise RuntimeError('project shadow imported')\n"
        )
    received = queue.Queue()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.put(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".codex").mkdir()
    state = tmp_path / "state"
    path = write_rollout(tmp_path / "rollout.jsonl", turn_records())
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(("ARIZE_", "PHOENIX_", "OTEL_", "PYTHON"))
    }
    environment.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "CODEX_HOME": str(home / ".codex"),
            "ARIZE_CODEX_LIFECYCLE_STATE": str(state),
            "PHOENIX_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
            "PHOENIX_PROJECT": "wheel-test",
            "ARIZE_TRACE_ENABLED": "true",
            "ARIZE_LOG_PROMPTS": "false",
            "ARIZE_LOG_TOOL_DETAILS": "false",
            "ARIZE_LOG_TOOL_CONTENT": "false",
            "ARIZE_LOG_FILE": str(tmp_path / "hook.log"),
        }
    )
    if pythonpath:
        environment["PYTHONPATH"] = str(project)
    try:
        # Isolate the parent hook explicitly so only the detached child's import
        # policy is under test. The child inherits project cwd and environment.
        result = subprocess.run(
            [str(python), "-I", "-m", "tracing.codex.hooks.lifecycle"],
            cwd=project,
            env=environment,
            input=json.dumps(hint(path)),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        assert len(list((state / "sessions").glob("*.json"))) == 1
        payload = received.get(timeout=8)
        resource = _pb_decode(_pb_decode(payload)[1][0])
        entries = [_pb_decode(span) for span in _pb_decode(resource[2][0])[2]]
        assert len(entries) == 2
        assert entries[1][4] == entries[0][2]  # TOOL parentSpanId matches the root spanId.
        assert _pb_attrs(entries[0][9])[b"openinference.span.kind"][1] == [b"LLM"]
        assert _pb_attrs(entries[1][9])[b"openinference.span.kind"][1] == [b"TOOL"]
        assert not marker.exists()
        assert b"distinctive-private" not in payload
        assert "queue-must-not-retain" not in result.stderr
        with pytest.raises(queue.Empty):
            received.get(timeout=0.2)
    finally:
        subprocess.run(
            [
                str(python),
                "-I",
                "-c",
                "from tracing.codex.hooks.lifecycle import set_installation_enabled; set_installation_enabled(False)",
            ],
            cwd=project,
            env=environment,
            check=True,
            capture_output=True,
            timeout=20,
        )
        for lock in (state / "locks").glob("*.worker.lock"):
            with FileLock(lock, timeout=5, break_on_timeout=False):
                pass
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
