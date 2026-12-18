#!/usr/bin/env python3
"""Single source of truth for all filesystem paths used by coding-harness-tracing.

Every module that needs a path imports it from here. Tests monkeypatch these
values via the tmp_harness_dir fixture to avoid touching the real filesystem.
"""

from pathlib import Path
from typing import TypedDict


class HarnessMetadata(TypedDict):
    service_name: str
    scope_name: str
    default_project_name: str
    state_subdir: str
    default_log_file: Path


# --- Base layout ---
BASE_DIR = Path.home() / ".arize" / "harness"
CONFIG_FILE = BASE_DIR / "config.json"
CONFIG_FILE_YAML = BASE_DIR / "config.yaml"
# macOS managed config, written by root. Takes priority over the personal config.
SYSTEM_CONFIG_FILE = Path("/Library/Application Support/Arize/harness/config.json")

# --- Runtime directories ---
PID_DIR = BASE_DIR / "run"
LOG_DIR = BASE_DIR / "logs"
BIN_DIR = BASE_DIR / "bin"
VENV_DIR = BASE_DIR / "venv"

# --- Per-harness settings (settings/<harness>.json) ---
SETTINGS_DIR = BASE_DIR / "settings"

# --- Per-harness state ---
STATE_BASE_DIR = BASE_DIR / "state"

# --- Harness metadata ---
# Used by adapters to look up service_name, scope_name, state_subdir, etc.
# Keys match the harness names used in config.json harnesses section.
HARNESSES: dict[str, HarnessMetadata] = {
    "claude-code": {
        "service_name": "claude-code",
        "scope_name": "arize-claude-plugin",
        "default_project_name": "claude-code",
        "state_subdir": "claude-code",
        "default_log_file": LOG_DIR / "claude-code.log",
    },
    "codex": {
        "service_name": "codex",
        "scope_name": "arize-codex-plugin",
        "default_project_name": "codex",
        "state_subdir": "codex",
        "default_log_file": LOG_DIR / "codex.log",
    },
    "cursor": {
        "service_name": "cursor",
        "scope_name": "arize-cursor-plugin",
        "default_project_name": "cursor",
        "state_subdir": "cursor",
        "default_log_file": LOG_DIR / "cursor.log",
    },
    "copilot": {
        "service_name": "copilot",
        "scope_name": "arize-copilot-plugin",
        "default_project_name": "copilot",
        "state_subdir": "copilot",
        "default_log_file": LOG_DIR / "copilot.log",
    },
    "gemini": {
        "service_name": "gemini",
        "scope_name": "arize-gemini-plugin",
        "default_project_name": "gemini",
        "state_subdir": "gemini",
        "default_log_file": LOG_DIR / "gemini.log",
    },
    "antigravity": {
        "service_name": "antigravity",
        "scope_name": "arize-antigravity-plugin",
        "default_project_name": "antigravity",
        "state_subdir": "antigravity",
        "default_log_file": LOG_DIR / "antigravity.log",
    },
    "opencode": {
        "service_name": "opencode",
        "scope_name": "arize-opencode-plugin",
        "default_project_name": "opencode",
        "state_subdir": "opencode",
        "default_log_file": LOG_DIR / "opencode.log",
    },
    "opencode2": {
        "service_name": "opencode2",
        "scope_name": "arize-opencode-plugin",
        "default_project_name": "opencode2",
        "state_subdir": "opencode2",
        "default_log_file": LOG_DIR / "opencode2.log",
    },
    "omp": {
        "service_name": "omp",
        "scope_name": "arize-omp-plugin",
        "default_project_name": "omp",
        "state_subdir": "omp",
        "default_log_file": LOG_DIR / "omp.log",
    },
    "kiro": {
        "service_name": "kiro",
        "scope_name": "arize-kiro-plugin",
        "default_project_name": "kiro",
        "state_subdir": "kiro",
        "default_log_file": LOG_DIR / "kiro.log",
    },
    "devin": {
        "service_name": "devin",
        "scope_name": "arize-devin-plugin",
        "default_project_name": "devin",
        "state_subdir": "devin",
        "default_log_file": LOG_DIR / "devin.log",
    },
}

# model-name substring -> OpenInference llm.system well-known value
# https://github.com/Arize-ai/openinference/blob/main/spec/semantic_conventions.md#llm-spans (llm.system table)
MODEL_FAMILY_SYSTEMS: tuple[tuple[str, str], ...] = (
    ("codex", "openai"),
    ("gpt-", "openai"),
    ("claude", "anthropic"),
    ("llama", "meta"),
    ("deepseek", "deepseek"),
    ("mixtral", "mistralai"),
    ("mistral", "mistralai"),
    ("gemini", "vertexai"),
    ("grok", "xai"),
    ("command-", "cohere"),
)
