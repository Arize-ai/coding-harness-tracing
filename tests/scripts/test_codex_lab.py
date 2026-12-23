"""Safety and lifecycle checks for the isolated Codex lab."""

import importlib.util
import json
import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Codex lab requires POSIX host and Linux containers")
LAB = Path(__file__).resolve().parents[2] / "scripts" / "codex-lab"


def load(name):
    spec = importlib.util.spec_from_file_location(name, LAB / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_record_metadata_excludes_content_and_arguments(tmp_path):
    recorder = load("record")
    payload = {
        "hook_event_name": "PostModelRequest",
        "session_id": "abc-123",
        "turn_id": "turn-1",
        "prompt": "DISTINCT_PRIVATE_PROMPT",
        "tool_input": {"key": "DISTINCT_CREDENTIAL"},
        "usage": {"input_tokens": 4, "output_tokens": 2, "secret": "DISTINCT_SECRET"},
    }
    path = tmp_path / "events.jsonl"
    recorder.record(payload, path)
    event = json.loads(path.read_text())
    assert event["hook_event_name"] == "PostModelRequest"
    assert event["usage"] == {"input_tokens": 4, "output_tokens": 2}
    assert event["time_ns"] > 0
    assert "DISTINCT_" not in path.read_text()


def test_recorder_concurrent_and_malformed_input(tmp_path):
    recorder = load("record")
    path = tmp_path / "events.jsonl"
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda n: recorder.record({"turn_id": str(n)}, path), range(100)))
    recorded_ids = [json.loads(line)["turn_id"] for line in path.read_text().splitlines()]
    assert Counter(recorded_ids) == Counter({str(n): 1 for n in range(100)})
    result = subprocess.run(
        [sys.executable, str(LAB / "record.py")], input="bad secret", text=True, capture_output=True
    )
    assert result.returncode != 0
    assert "secret" not in result.stderr + result.stdout


def test_staging_excludes_host_files_and_symlinks(tmp_path):
    lab = load("lab")
    source = tmp_path / "source"
    source.mkdir()
    for name in ("core", "tracing"):
        (source / name).mkdir()
        (source / name / "__init__.py").write_text("")
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        (source / name).write_text("test")
    (source / "core" / "secret.py").symlink_to("/etc/passwd")
    (source / "core" / "__pycache__").mkdir()
    (source / "core" / "__pycache__" / "bad.pyc").write_text("private")
    (source / ".env").write_text("private")
    with lab.build_context(source) as staged:
        files = [p.relative_to(staged).as_posix() for p in staged.rglob("*")]
        assert "core/__init__.py" in files
        assert "core/secret.py" not in files
        assert not any("__pycache__" in name or ".env" in name for name in files)


def test_foreign_pod_is_not_removed(monkeypatch):
    lab = load("lab")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps([{"Labels": {"foreign": "yes"}}]))

    monkeypatch.setattr(lab, "run", run)
    with pytest.raises(RuntimeError, match="ownership"):
        lab.down()
    assert not any("rm" in call for call in calls)


def test_up_failure_cleans_pod_but_not_volumes(monkeypatch):
    lab = load("lab")
    calls = []
    monkeypatch.setattr(lab, "inspect_pod", lambda: None)
    monkeypatch.setattr(lab, "ensure_volume", lambda name: None)

    def run(args, **kwargs):
        calls.append(args)
        if args[:2] == ["run", "-d"]:
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, "created-id\n")

    monkeypatch.setattr(lab, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        lab.up()
    assert ["pod", "rm", "-f", "created-id"] in calls
    assert not any(call[:2] == ["volume", "rm"] for call in calls)


def test_cli_unknown_command_does_not_echo_private_argument():
    result = subprocess.run([sys.executable, str(LAB / "lab.py"), "PRIVATE_UNKNOWN"], capture_output=True, text=True)
    assert result.returncode != 0
    assert "PRIVATE_UNKNOWN" not in result.stderr + result.stdout


def test_recorder_transcript_snapshot_has_no_content(tmp_path, monkeypatch):
    recorder = load("record")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    sessions = tmp_path / ".codex" / "sessions"
    sessions.mkdir(parents=True)
    transcript = sessions / "rollout-test-session-1.jsonl"
    transcript.write_text(
        json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "message": "PRIVATE"}}) + "\n"
    )
    path = tmp_path / "events.jsonl"
    recorder.record({"hook_event_name": "Stop", "session_id": "session-1", "transcript_path": str(transcript)}, path)
    snapshot = json.loads(path.read_text())["transcript"]
    assert snapshot["records"] == 1
    assert snapshot["task_complete"] == 1
    assert "PRIVATE" not in path.read_text()


def test_repeated_up_waits_without_creating_resources(monkeypatch):
    lab = load("lab")
    monkeypatch.setattr(
        lab,
        "inspect_pod",
        lambda: {
            "Id": "owned-id",
            "InfraConfig": {"PortBindings": {"6006/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(lab.port())}]}},
        },
    )
    calls = []
    monkeypatch.setattr(lab, "wait_ready", lambda timeout: calls.append(timeout))
    monkeypatch.setattr(lab, "run", lambda *a, **k: pytest.fail("unexpected mutation"))
    lab.up()
    assert calls == [10]


def test_container_initialization_preserves_existing_config(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(LAB))
    inside = load("inside")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(inside, "WORK", tmp_path / "work")
    inside.WORK.mkdir()
    inside.initialize()
    config = tmp_path / ".codex" / "config.toml"
    config.write_text(config.read_text() + "# user addition\n")
    inside.initialize()
    assert "# user addition" in config.read_text()


def test_notify_forwards_when_recorder_fails(monkeypatch):
    monkeypatch.syspath_prepend(str(LAB))
    notify = load("notify")
    monkeypatch.setattr(notify, "record", lambda *a: (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(sys, "argv", ["notify.py", json.dumps({"type": "agent-turn-complete"})])
    calls = []
    monkeypatch.setattr(
        notify.subprocess, "run", lambda args: calls.append(args) or subprocess.CompletedProcess(args, 7)
    )
    assert notify.main() == 7
    assert calls[0][:4] == ["arize-harness", "hook", "codex", "notify"]


def test_snapshot_is_bounded_and_turn_scoped(tmp_path, monkeypatch):
    recorder = load("record")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(recorder, "MAX_SNAPSHOT_BYTES", 2048)
    folder = tmp_path / ".codex" / "sessions"
    folder.mkdir(parents=True)
    transcript = folder / "rollout-test-session-1.jsonl"
    records = [
        {"payload": {"type": "task_started", "turn_id": "old"}},
        {"payload": {"type": "task_complete", "turn_id": "old"}},
        {"payload": {"type": "task_started", "turn_id": "new"}},
        {"payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 3}}}},
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    path = tmp_path / "events.jsonl"
    recorder.record(
        {
            "session_id": "session-1",
            "turn_id": "new",
            "attempt_number": 2,
            "status": "success",
            "response_id": "resp-1",
            "thread_id": "session-1",
        },
        path,
    )
    event = json.loads(path.read_text())
    assert event["attempt_number"] == 2
    assert event["status"] == "success"
    assert event["response_id"] == "resp-1"
    assert event["transcript"]["task_complete"] == 0
    assert event["transcript"]["token_count"] == 1
    transcript.write_bytes(b" " * 4096)
    recorder.record({"session_id": "session-1", "turn_id": "new"}, path)
    assert json.loads(path.read_text().splitlines()[-1])["transcript"]["partial"]


def test_down_uses_immutable_observed_id(monkeypatch):
    lab = load("lab")
    monkeypatch.setattr(lab, "inspect_pod", lambda: {"Id": "owned-id"})
    calls = []
    monkeypatch.setattr(lab, "run", lambda args, **kwargs: calls.append(args))
    lab.down()
    assert calls == [["pod", "rm", "-f", "owned-id"]]


def test_port_is_parsed_at_edge(monkeypatch):
    lab = load("lab")
    monkeypatch.setenv("CODEX_LAB_PORT", "6007")
    assert lab.port() == 6007
    monkeypatch.setenv("CODEX_LAB_PORT", "PRIVATE_NOT_A_PORT")
    with pytest.raises(ValueError):
        lab.port()


def test_up_rejects_mismatched_port(monkeypatch):
    lab = load("lab")
    monkeypatch.setenv("CODEX_LAB_PORT", "6007")
    monkeypatch.setattr(
        lab,
        "inspect_pod",
        lambda: {
            "Id": "owned-id",
            "InfraConfig": {"PortBindings": {"6006/tcp": [{"HostIp": "127.0.0.1", "HostPort": "6006"}]}},
        },
    )
    with pytest.raises(RuntimeError, match="port"):
        lab.up()


@pytest.mark.parametrize("name", ["pyproject.toml", "README.md", "LICENSE"])
def test_staging_rejects_symlink_top_inputs(tmp_path, name):
    lab = load("lab")
    for item in ("pyproject.toml", "README.md", "LICENSE"):
        (tmp_path / item).write_text("metadata")
    (tmp_path / name).unlink()
    (tmp_path / name).symlink_to("/etc/passwd")
    with pytest.raises(RuntimeError, match="regular"):
        with lab.build_context(tmp_path):
            pass


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_nonregular_transcript_cannot_block_recorder(tmp_path, kind):
    candidate = tmp_path / "bad.jsonl"
    if kind == "fifo":
        os.mkfifo(candidate)
    else:
        candidate.mkdir()
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import record; "
        "from pathlib import Path; print(record.snapshot(Path(sys.argv[2]), None))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(LAB), str(candidate)], capture_output=True, text=True, timeout=2
    )
    assert result.returncode == 0
    assert "'regular': False" in result.stdout


@pytest.mark.parametrize(
    "filename,content",
    [
        ("hooks.json", "{}"),
        ("config.toml", "notify = ['stale-command']\n"),
        ("config.toml", "invalid toml = ["),
    ],
)
def test_initialization_rejects_stale_config_without_overwrite(tmp_path, monkeypatch, filename, content):
    inside = load("inside")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(inside, "WORK", tmp_path / "work")
    inside.WORK.mkdir()
    codex = tmp_path / ".codex"
    codex.mkdir()
    target = codex / filename
    target.write_text(content)
    with pytest.raises((RuntimeError, ValueError)):
        inside.initialize()
    assert target.read_text() == content


def test_exec_requires_codex_member_before_reading_login_key(monkeypatch):
    lab = load("lab")
    monkeypatch.setattr(lab, "inspect_pod", lambda: {"Containers": []})
    monkeypatch.setattr(lab, "run", lambda *a, **k: pytest.fail("foreign name must not receive stdin"))
    assert lab.main(["login", "--with-api-key"]) == 1


def test_login_exec_uses_observed_owned_container_id(monkeypatch):
    lab = load("lab")
    monkeypatch.setattr(lab, "inspect_pod", lambda: {"Containers": [{"Id": "owned-id", "Name": lab.CODEX}]})
    calls = []
    monkeypatch.setattr(lab, "run", lambda args, **k: calls.append(args))
    assert lab.main(["login", "--with-api-key"]) == 0
    assert calls == [["exec", "-i", "owned-id", "codex", "login", "--with-api-key"]]


def test_thread_rollout_preferred_over_parent_session(tmp_path, monkeypatch):
    recorder = load("record")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    folder = tmp_path / ".codex" / "sessions"
    folder.mkdir(parents=True)
    (folder / "rollout-test-parent.jsonl").write_text('{"payload":{"type":"task_complete"}}\n')
    (folder / "rollout-test-child.jsonl").write_text("")
    path = tmp_path / "events.jsonl"
    recorder.record({"session_id": "parent", "thread_id": "child"}, path)
    assert json.loads(path.read_text())["transcript"]["bytes"] == 0


@pytest.mark.parametrize(
    "session_batches,completes",
    [
        pytest.param([("stale",), ("stale", "current")], True, id="stale-then-current"),
        pytest.param([("stale",)], False, id="stale-only"),
        pytest.param([("current", "current")], False, id="duplicate-current"),
    ],
)
def test_smoke_checks_newest_unique_session_and_probes_sandbox(monkeypatch, session_batches, completes):
    inside = load("inside")
    monkeypatch.setattr(inside, "ready", lambda: None)
    clock = [0.0]
    monkeypatch.setattr(inside.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(inside.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    commands = []
    notifications = []

    def run(args, **kwargs):
        commands.append(args)
        if args[:2] == ["python3", "/opt/lab/notify.py"]:
            notifications.append(json.loads(args[-1]))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(inside.subprocess, "run", run)
    queries = []

    def project(name, sessions):
        return {
            "node": {
                "name": name,
                "spans": {
                    "edges": [
                        {"node": {"attributes": json.dumps({"session": {"id": session}})}} for session in sessions
                    ]
                },
            }
        }

    def query(text):
        batch = session_batches[min(len(queries), len(session_batches) - 1)]
        queries.append(text)
        assert "sort: {col: startTime, dir: desc}" in text
        assert len(notifications) == 1
        session = notifications[0]["thread-id"]
        sessions = [session if marker == "current" else "old-smoke-session" for marker in batch]
        clock[0] += 1  # Service time also bounds the loop if polling does not sleep.
        return {
            "projects": {
                "edges": [
                    project("unrelated-project", [session]),
                    project("codex-lifecycle-lab", sessions),
                ]
            }
        }

    monkeypatch.setattr(inside, "graphql", query)
    if completes:
        inside.smoke()
        assert clock[0] < 30
    else:
        with pytest.raises(RuntimeError):
            inside.smoke()
        assert clock[0] >= 30
    assert len(queries) >= 2
    assert any(command[:2] == ["codex", "sandbox"] for command in commands)


def test_malformed_hook_sibling_rejected(tmp_path, monkeypatch):
    inside = load("inside")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(inside, "WORK", tmp_path / "work")
    inside.WORK.mkdir()
    inside.initialize()
    path = tmp_path / ".codex" / "hooks.json"
    data = json.loads(path.read_text())
    data["hooks"]["Stop"][0]["hooks"].append({"type": "command"})
    path.write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match="invalid"):
        inside.validate_config(path.parent)
