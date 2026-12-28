#!/usr/bin/env python3
"""Codex adapter -- shared constants for the notify handler.

The earlier hook-based architecture (SessionStart, UserPromptSubmit, PreToolUse,
PostToolUse, Stop) is gone -- the notify handler now derives everything from
Codex's rollout JSONL on disk. What remains here is the minimum: harness
constants.
"""
from __future__ import annotations

import os

from core.common import env, redirect_stderr_to_log_file
from core.constants import HARNESSES

_HARNESS = HARNESSES["codex"]
SERVICE_NAME = _HARNESS["service_name"]  # "codex"
SCOPE_NAME = _HARNESS["scope_name"]  # "arize-codex-plugin"

# Route hook stderr to a per-harness log file unless the user already set one.
os.environ.setdefault("ARIZE_LOG_FILE", str(_HARNESS["default_log_file"]))
redirect_stderr_to_log_file()


def check_requirements() -> bool:
    """Return True if tracing is enabled. Hooks should early-return on False."""
    return env.trace_enabled(SERVICE_NAME)
