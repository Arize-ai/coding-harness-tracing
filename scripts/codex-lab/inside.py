#!/usr/bin/env python3
"""Initialize the isolated home and run non-billable readiness checks."""

import json
import signal
import subprocess
import sys
import time
import tomllib
import urllib.request
import uuid
from pathlib import Path

WORK = Path("/work")

EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PermissionRequest",
    "PreCompact",
    "PostCompact",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "Interrupt",
    "PreModelRequest",
    "PostModelRequest",
    "SessionEnd",
)


def validate_config(codex: Path) -> None:
    config = tomllib.loads((codex / "config.toml").read_text())
    if config.get("notify") != ["python3", "/opt/lab/notify.py"]:
        raise RuntimeError("conflicting notify configuration, inspect lab home")
    hooks = json.loads((codex / "hooks.json").read_text())
    if not isinstance(hooks, dict) or not isinstance(hooks.get("hooks"), dict):
        raise RuntimeError("invalid observer configuration, inspect lab home")
    for rules in hooks["hooks"].values():
        if not isinstance(rules, list):
            raise RuntimeError("invalid observer rules, inspect lab home")
        for rule in rules:
            if (
                not isinstance(rule, dict)
                or not isinstance(rule.get("hooks"), list)
                or ("matcher" in rule and not isinstance(rule["matcher"], str))
            ):
                raise RuntimeError("invalid observer rule, inspect lab home")
            for hook in rule["hooks"]:
                if (
                    not isinstance(hook, dict)
                    or hook.get("type") != "command"
                    or not isinstance(hook.get("command"), str)
                    or not hook["command"].strip()
                ):
                    raise RuntimeError("invalid observer command (lab supports command hooks only)")
                for field in ("timeout",):
                    if field in hook and (type(hook[field]) not in (int, float) or hook[field] <= 0):
                        raise RuntimeError("invalid observer timeout, inspect lab home")
                if "async" in hook and type(hook["async"]) is not bool:
                    raise RuntimeError("invalid observer async setting, inspect lab home")
    for event in EVENTS:
        rules = hooks["hooks"].get(event, [])
        expected = {"type": "command", "command": "python3 /opt/lab/record.py"}
        if not any(
            isinstance(rule, dict) and not rule.get("matcher") and expected in rule.get("hooks", []) for rule in rules
        ):
            raise RuntimeError("missing observer configuration, inspect lab home")


def initialize() -> None:
    home = Path.home()
    codex = home / ".codex"
    codex.mkdir(parents=True, exist_ok=True)
    files = {
        "hooks.json": json.dumps(
            {
                "hooks": {
                    event: [{"hooks": [{"type": "command", "command": "python3 /opt/lab/record.py"}]}]
                    for event in EVENTS
                }
            },
            indent=2,
        )
        + "\n",
        "config.toml": 'notify = ["python3", "/opt/lab/notify.py"]\n',
    }
    for name, content in files.items():
        try:
            with (codex / name).open("x") as output:
                output.write(content)
        except FileExistsError:
            pass
    validate_config(codex)
    if not (WORK / ".git").exists():
        subprocess.run(["git", "init", "--quiet", str(WORK)], check=True)
        (WORK / "README.md").write_text("# Disposable Codex lifecycle test repository\n")
    (home / ".lab-ready").write_text("1\n")


def ready() -> None:
    if not (Path.home() / ".lab-ready").is_file():
        raise RuntimeError("initialization incomplete")
    validate_config(Path.home() / ".codex")
    version = subprocess.check_output(["codex", "--version"], text=True).strip()
    if version != "codex-cli 0.179.0":
        raise RuntimeError("unexpected Codex version")
    # Invoke the real recorder entry point, but keep startup probes out of the event log.
    subprocess.run(
        [
            "python3",
            "-c",
            "import record; import tempfile; from pathlib import Path; "
            "record.record({'hook_event_name':'Readiness'}, Path(tempfile.gettempdir())/'recorder-ready.jsonl')",
        ],
        cwd="/opt/lab",
        check=True,
    )


def graphql(query: str) -> dict:
    request = urllib.request.Request(
        "http://127.0.0.1:6006/graphql",
        data=json.dumps({"query": query}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        result = json.load(response)
    if result.get("errors"):
        raise RuntimeError("Phoenix query failed")
    return result["data"]


def smoke() -> None:
    ready()
    subprocess.run(
        ["codex", "sandbox", "--", "/bin/sh", "-c", "printf sandbox-ok"], check=True, stdout=subprocess.DEVNULL
    )
    session = "lab-smoke-" + uuid.uuid4().hex
    payload = {
        "type": "agent-turn-complete",
        "thread-id": session,
        "turn-id": "smoke",
        "input-messages": ["Synthetic lab readiness check"],
        "last-assistant-message": "Synthetic baseline. No model call.",
    }
    subprocess.run(["python3", "/opt/lab/notify.py", json.dumps(payload)], check=True)
    query = (
        "{ projects(first: 100) { edges { node { name "
        "spans(first: 100, sort: {col: startTime, dir: desc}) "
        "{ edges { node { attributes } } } } } } }"
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        data = graphql(query)
        for edge in data["projects"]["edges"]:
            project = edge["node"]
            matches = [
                span
                for span in project["spans"]["edges"]
                if json.loads(span["node"]["attributes"]).get("session", {}).get("id") == session
            ]
            if project["name"] == "codex-lifecycle-lab" and len(matches) == 1:
                print("PASS: Codex 0.179.0, sandbox, recorder, notify export and Phoenix query. No model calls.")
                print("Events: /home/codex/lab-events.jsonl")
                return
        time.sleep(1)
    raise RuntimeError("synthetic baseline not found in Phoenix")


def main() -> int:
    try:
        command = sys.argv[1]
        if command == "serve":
            initialize()
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            while True:
                signal.pause()
        elif command == "ready":
            ready()
        elif command == "smoke":
            smoke()
        else:
            raise ValueError
        return 0
    except Exception as error:
        detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(f"lab container: check failed ({detail})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
