"""Constants for the Kiro CLI tracing harness."""

from __future__ import annotations

from pathlib import Path

HARNESS_NAME = "kiro"
DISPLAY_NAME = "Kiro"

# Soft install detection (presence check + binary lookup fallback).
HARNESS_HOME = ".kiro"
HARNESS_BIN = "kiro-cli"

# Where Kiro looks for global agent configs. Per-workspace dir
# (`<workspace>/.kiro/agents/`) is out of scope for v1.
KIRO_AGENTS_DIR = Path.home() / ".kiro" / "agents"

# CLI 2.x per-session JSON sidecars used to enrich LLM spans.
KIRO_SESSIONS_DIR = Path.home() / ".kiro" / "sessions" / "cli"

# CLI 3.x session directory root; sessions are nested under workspace hashes.
KIRO_V3_SESSIONS_DIR = Path.home() / ".kiro" / "sessions"

# Default agent name when the user doesn't specify one during install.
DEFAULT_AGENT_NAME = "arize-traced"

# Single hook binary; the handler dispatches by hook_event_name.
HOOK_BIN_NAME = "arize-hook-kiro"

# Five lifecycle events shared by Kiro CLI 2.x and 3.x. The event names here
# are the legacy keys used by the 2.x object-form hooks configuration.
HOOK_EVENTS = (
    "agentSpawn",
    "userPromptSubmit",
    "preToolUse",
    "postToolUse",
    "stop",
)

# Kiro CLI 3.x uses PascalCase trigger names and an array of hook definitions.
HOOK_EVENTS_V3 = {
    "agentSpawn": "SessionStart",
    "userPromptSubmit": "UserPromptSubmit",
    "preToolUse": "PreToolUse",
    "postToolUse": "PostToolUse",
    "stop": "Stop",
    "sessionEnd": "SessionEnd",
}

# Default body for a freshly-created `arize-traced` agent. The `hooks` field
# is filled in by install.py.  Shape verified 2026-05-08 against
# `kiro-cli agent create` output.
AGENT_SKELETON: dict = {
    "name": DEFAULT_AGENT_NAME,
    "description": "Kiro agent with Arize tracing hooks installed.",
    "prompt": None,
    "mcpServers": {},
    "tools": ["*"],
    "toolAliases": {},
    "allowedTools": [],
    "resources": [],
    "hooks": {},  # populated by install.py
    "toolsSettings": {},
    "includeMcpJson": True,
    "model": None,
}
