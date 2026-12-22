"""Inspect complete oversized records before attempting full-turn extraction."""

import json

import pytest

from tests.tracing.codex.test_notify_free_parity import processes  # noqa: F401
from tests.tracing.codex.test_notify_free_parity import canonical, hint, record, spans, turn_records, write_rollout
from tests.tracing.codex.test_session_watcher import session
from tracing.codex.hooks import handlers, lifecycle


def append(path, rows):
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def test_pending_large_outputs_never_extract_full_history(watcher, tmp_path, monkeypatch):
    monkeypatch.setenv("ARIZE_LOG_PROMPTS", "true")
    monkeypatch.setenv("ARIZE_LOG_TOOL_DETAILS", "true")
    monkeypatch.setenv("ARIZE_LOG_TOOL_CONTENT", "true")
    path = write_rollout(tmp_path / "rollout.jsonl", [])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    namespace = session(watcher)
    state_path = watcher / "sessions" / f"{namespace}.watcher.json"
    sent, calls = [], []
    extract = handlers._extract_turn_from_rollout

    def counted(*args, **kwargs):
        calls.append(args[1])
        return extract(*args, **kwargs)

    monkeypatch.setattr(handlers, "_extract_turn_from_rollout", counted)
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    append(path, turn_records(terminal=False)[:3])
    outputs = []
    for index in range(16):
        output = f"private-output-{index}-" + "x" * (128 * 1024)
        outputs.append(output)
        append(
            path,
            [
                record(
                    "response_item",
                    {"type": "function_call", "name": "exec_command", "call_id": str(index), "arguments": "{}"},
                    2,
                ),
                record("response_item", {"type": "function_call_output", "call_id": str(index), "output": output}, 3),
            ],
        )
        lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
        assert sent == []
    assert calls == []  # Explicit performance invariant, not a timing threshold.
    append(path, turn_records()[5:])
    lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    assert calls == ["t1"]
    assert len(sent) == 1
    root, *tools = spans(sent[0])
    assert len(tools) == 16
    assert all(tool["parentSpanId"] == root["spanId"] and tool["traceId"] == root["traceId"] for tool in tools)
    attributes = {attribute["key"]: attribute["value"] for attribute in root["attributes"]}
    assert attributes["input.value"] == {"stringValue": "distinctive-private-prompt"}
    assert attributes["output.value"] == {"stringValue": "distinctive-private-response"}
    assert attributes["llm.token_count.total"] == {"intValue": 13}
    for tool, output in zip(tools, outputs, strict=True):
        attributes = {attribute["key"]: attribute["value"] for attribute in tool["attributes"]}
        assert attributes["output.value"] == {"stringValue": output}
    expected = handlers._build_turn_payload("s1", "t1", extract(path, "t1", completed_only=True, session_id="s1"))
    assert canonical(sent[0]) == canonical(expected)
    lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    assert len(sent) == 1
    assert "private-output" not in state_path.read_text()


@pytest.mark.parametrize("legacy_cursor", [False, True])
def test_split_oversized_record_preserves_forward_cursor(watcher, tmp_path, monkeypatch, legacy_cursor):
    path = write_rollout(tmp_path / "rollout.jsonl", [])
    lifecycle.handle_lifecycle_event(hint(path, "SessionStart", turn_id=None))
    namespace = session(watcher)
    sent = []
    monkeypatch.setattr(lifecycle, "send_span_to_backend", lambda payload: sent.append(payload) or True)
    for turn_id in ("first", "second"):
        append(path, turn_records(turn_id))
        lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    assert len(sent) == 2
    append(path, turn_records("third", terminal=False))
    terminal = turn_records("third")[-1]
    # Both identifying keys follow the large string, including a split UTF-8 tail.
    terminal = {
        "padding": "private-padding-" + "x" * (128 * 1024) + "€",
        "payload": terminal["payload"],
        "timestamp": terminal["timestamp"],
        "type": "event_msg",
    }
    encoded = json.dumps(terminal, ensure_ascii=False).encode()
    split = encoded.index("€".encode()) + 1
    with path.open("ab") as stream:
        stream.write(encoded[:split])
    lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    state_path = watcher / "sessions" / f"{namespace}.watcher.json"
    state = lifecycle._read(state_path)
    assert state["cursor"]["skipping"]
    before = state["cursor"]["offset"]
    if legacy_cursor:
        # A pre-upgrade scanner knew only the consumed offset, not the record start.
        state["cursor"].pop("record_start", None)
        lifecycle._write(state_path, state)
    with path.open("ab") as stream:
        stream.write(encoded[split:])
    lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    assert len(sent) == 2
    with path.open("ab") as stream:
        stream.write(b"\n")
    lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    assert len(sent) == (2 if legacy_cursor else 3)
    assert lifecycle._read(state_path)["cursor"]["offset"] > before
    # Unknown legacy partial records are dropped, not replayed or fully extracted.
    if legacy_cursor:
        append(path, turn_records("fourth"))
        lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    assert len(sent) == 3
    expected_turns = ["first", "second", "fourth" if legacy_cursor else "third"]
    assert [
        next(a["value"]["stringValue"] for a in spans(p)[0]["attributes"] if a["key"] == "codex.turn_id") for p in sent
    ] == expected_turns
    assert all(len(spans(payload)) == 2 for payload in sent)
    lifecycle.watch_session(namespace, state_root=watcher, timeout_seconds=0)
    assert len(sent) == 3
    assert "private-padding" not in state_path.read_text()


def test_large_partial_terminal_survives_real_worker_restarts(processes):  # noqa: F811
    state, path, _, _, start = processes
    write_rollout(path, turn_records(terminal=False))
    setup = start(
        "-c",
        f"from tracing.codex.hooks import lifecycle as l; l._start_worker=lambda *a: None; l.handle_lifecycle_event({hint(path)!r})",
    )
    _, stderr = setup.communicate(timeout=5)
    assert setup.returncode == 0, stderr.decode()
    namespace = next((state / "sessions").glob("*.watcher.json")).name.removesuffix(".watcher.json")
    terminal = turn_records()[-1]
    terminal["payload"]["last_agent_message"] = "private-giant-response-" + "x" * (128 * 1024) + "€"
    encoded = json.dumps(terminal, ensure_ascii=False).encode()
    split = encoded.index("€".encode()) + 1
    output = state / "captured-spans.jsonl"
    worker = f"""
import json
from pathlib import Path
from tracing.codex.hooks import lifecycle as l

def send(payload):
    with Path({str(output)!r}).open("a") as stream:
        stream.write(json.dumps(payload) + "\\n")
    return True

l.send_span_to_backend = send
l._SCAN_BYTES = 64 * 1024
l.watch_session({namespace!r}, timeout_seconds=0)
"""

    def restart():
        child = start("-c", worker)
        _, stderr = child.communicate(timeout=5)
        assert child.returncode == 0, stderr.decode()

    with path.open("ab") as stream:
        stream.write(encoded[:split])
    state_path = state / "sessions" / f"{namespace}.watcher.json"
    for _ in range(20):
        restart()
        if lifecycle._read(state_path)["cursor"]["offset"] == path.stat().st_size:
            break
    else:
        pytest.fail("worker cursor did not reach the partial tail")
    assert not output.exists()
    with path.open("ab") as stream:
        stream.write(encoded[split:])
    restart()
    assert not output.exists()
    with path.open("ab") as stream:
        stream.write(b"\n")
    restart()
    payload = json.loads(output.read_text())
    root, tool = spans(payload)
    assert tool["parentSpanId"] == root["spanId"]
    attributes = {attribute["key"]: attribute["value"] for attribute in root["attributes"]}
    assert attributes["output.value"] == {"stringValue": terminal["payload"]["last_agent_message"]}
    assert attributes["input.value"] == {"stringValue": "distinctive-private-prompt"}
    assert attributes["llm.token_count.total"] == {"intValue": 13}
    restart()
    assert len(output.read_text().splitlines()) == 1
    metadata = "".join(p.read_text() for p in (state / "sessions").glob("*.json"))
    assert "private-giant-response" not in metadata
