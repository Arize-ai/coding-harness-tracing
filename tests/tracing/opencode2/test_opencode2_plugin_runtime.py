from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[3] / "tracing" / "opencode2" / "plugin" / "arize-tracing.ts"


def _node_flags() -> list[str]:
    for flags in (["--experimental-transform-types"], ["--experimental-strip-types"], []):
        result = subprocess.run(
            ["node", *flags, "--input-type=module", "-e", "console.log('ok')"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return flags
    pytest.skip("node does not support running TypeScript")


def _run_node(script: str, env: dict[str, str] | None = None) -> dict:
    full_env = {**os.environ, **(env or {})}
    result = subprocess.run(
        ["node", *_node_flags(), "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        env=full_env,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _instrumented_plugin(tmp_path: Path) -> Path:
    """Copy the plugin with only its process boundary replaced by a sink."""
    source = PLUGIN.read_text(encoding="utf-8")
    marker = "function forward(payload: unknown): void {\n"
    assert source.count(marker) == 1
    source = source.replace(marker, marker + "  globalThis.__payloads.push(payload)\n  return\n")
    target = tmp_path / "arize-tracing-instrumented.ts"
    target.write_text(source, encoding="utf-8")
    return target


def test_v2_maps_nested_children_failure_and_sanitizes_private_fields(tmp_path: Path) -> None:
    plugin = _instrumented_plugin(tmp_path)
    result = _run_node(
        f"""
        globalThis.__payloads = [];
        const plugin = (await import({json.dumps(plugin.as_uri())})).default;
        const sessions = {{
          root: {{ id: "root", time: {{ created: 1, updated: 2 }} }},
          child: {{ id: "child", parentID: "root", time: {{ created: 2, updated: 3 }} }},
          grand: {{ id: "grand", parentID: "child", time: {{ created: 3, updated: 4 }} }},
        }};
        const messages = {{
          root: [
            {{ type: "user", id: "u1", text: "hello", time: {{ created: 1 }},
               files: [
                 {{ data: "YWJj", mime: "text/plain", source: {{ type: "inline" }}, name: "inline.txt" }},
                 {{ data: "", mime: "text/plain", source: {{ type: "uri", uri: "https://example.com/notes.md?token=SECRET" }}, name: "notes.md" }},
               ] }},
            {{ type: "assistant", id: "a1", time: {{ created: 2, completed: 3 }}, model: {{ id: "m", providerID: "p" }},
               tokens: {{ input: 1, output: 2, reasoning: 3, cache: {{ read: 0, write: 0 }} }}, content: [
                 {{ type: "reasoning", text: "think" }},
                 {{ type: "text", text: "answer" }},
                 {{ type: "tool", id: "call-sub", name: "subagent", time: {{ created: 2, ran: 2, completed: 3 }},
                    state: {{ status: "completed", input: {{}}, content: [{{ type: "text", text: "done" }}], metadata: {{ sessionID: "child" }} }} }},
                 {{ type: "tool", id: "call-err", name: "shell", time: {{ created: 2, ran: 2, completed: 3 }},
                    state: {{ status: "error", input: {{}}, error: {{ type: "tool-error", message: "failed", response: {{ body: "SECRET_TOOL_BODY" }} }} }} }},
               ] }},
          ],
          child: [
            {{ type: "user", id: "cu1", text: "child", time: {{ created: 2 }} }},
            {{ type: "assistant", id: "ca1", time: {{ created: 2, completed: 3 }}, model: {{ id: "cm", providerID: "cp" }},
               content: [{{ type: "tool", id: "call-grand", name: "subagent", time: {{ created: 2, ran: 2, completed: 3 }},
                    state: {{ status: "completed", input: {{}}, content: [], metadata: {{ sessionID: "grand" }} }} }}] }},
          ],
          grand: [
            {{ type: "user", id: "gu1", text: "grand", time: {{ created: 3 }} }},
            {{ type: "assistant", id: "ga1", time: {{ created: 3, completed: 4 }}, model: {{ id: "gm", providerID: "gp" }},
               content: [{{ type: "text", text: "grand answer" }}] }},
          ],
        }};
        let contextHook = null;
        const ctx = {{
          location: {{ directory: "/tmp" }},
          sessionHook: {{}},
          event: {{ subscribe: async function*() {{
            yield {{ type: "session.step.ended", data: {{ sessionID: "root" }} }};
            yield {{ type: "session.execution.failed", data: {{ sessionID: "root", error: {{
              type: "provider-error", message: "boom", status: 500, response: {{ body: "SECRET_PROVIDER_BODY" }}
            }} }} }};
          }} }},
          session: {{
            hook: async (name, callback) => {{
              if (name === "context") contextHook = callback;
            }},
            get: async ({{ sessionID }}) => sessions[sessionID],
            context: async ({{ sessionID }}) => messages[sessionID] ?? [],
          }},
        }};
        await plugin.setup(ctx);
        if (!contextHook) throw new Error("context hook not registered");
        contextHook({{
          sessionID: "root",
          system: [{{ type: "text", text: "SYSTEM PROMPT" }}],
          tools: {{ shell: {{ description: "run a command" }} }},
        }});
        await new Promise((resolve) => setTimeout(resolve, 150));
        console.log(JSON.stringify({{ payloads: globalThis.__payloads }}));
        """,
        env={"ARIZE_OPENCODE2_CAPTURE_CONTEXT": "true"},
    )
    payloads = result["payloads"]
    assert len(payloads) == 2
    close = next(p for p in payloads if p["type"] == "close")
    assert close["executionError"] == {"message": "boom", "status": 500, "type": "provider-error"}
    assert "SECRET" not in json.dumps(close)
    assert close["requestContext"] == {
        "system": [{"type": "text", "text": "SYSTEM PROMPT"}],
        "tools": {"shell": {"description": "run a command"}},
    }

    child_ids = {c["sessionID"] for c in close["childSessions"]}
    assert child_ids == {"child", "grand"}
    grand = next(c for c in close["childSessions"] if c["sessionID"] == "grand")
    assert grand["parentSessionID"] == "child"

    root_user = close["messages"][0]
    assert "files" not in root_user["info"]
    root_assistant = close["messages"][1]
    assert [p["type"] for p in root_assistant["parts"]] == ["reasoning", "text", "tool", "tool"]
    tool_error = root_assistant["parts"][3]["state"]["error"]
    assert "failed" in tool_error and "SECRET_TOOL_BODY" not in tool_error


def test_attachment_text_capture_requires_explicit_limit(tmp_path: Path) -> None:
    plugin = _instrumented_plugin(tmp_path)
    result = _run_node(
        f"""
        globalThis.__payloads = [];
        const plugin = (await import({json.dumps(plugin.as_uri())})).default;
        const ctx = {{
          location: {{ directory: "/tmp" }},
          session: {{
            hook: async () => {{}},
            get: async () => ({{ id: "root", time: {{ created: 1, updated: 2 }} }}),
            context: async () => [{{
              type: "user", id: "u1", text: "hello", time: {{ created: 1 }},
              files: [{{ data: "YWJj", mime: "text/plain", source: {{ type: "inline" }}, name: "inline.txt" }}],
            }}],
          }},
          event: {{ subscribe: async function*() {{
            yield {{ type: "session.idle", data: {{ sessionID: "root" }} }};
          }} }},
        }};
        await plugin.setup(ctx);
        await new Promise((resolve) => setTimeout(resolve, 100));
        console.log(JSON.stringify({{ payloads: globalThis.__payloads }}));
        """,
        env={
            "ARIZE_OPENCODE2_CAPTURE_ATTACHMENTS": "true",
            "ARIZE_OPENCODE2_ATTACHMENT_TEXT_MAX_CHARS": "2",
        },
    )
    assert "requestContext" not in result["payloads"][0]
    files = result["payloads"][0]["messages"][0]["info"]["files"]
    assert files[0]["text"] == "ab\n[truncated]"
