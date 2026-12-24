#!/usr/bin/env python3
"""opencode2 adapter — configures the shared OpenCode adapter for V2.

OpenCode V2 uses the same snapshot reconciler and session state model as V1,
but keeps separate config, state, and log namespaces. This module provides the
standard per-harness adapter entry point and delegates the implementation to
``tracing.opencode.hooks.adapter`` with the opencode2 harness selected.
"""
from __future__ import annotations

from core.common import StateManager
from tracing.opencode.hooks import adapter as _shared


def configure_harness() -> None:
    """Select the separate opencode2 config/state/log namespace."""
    _shared.configure_harness("opencode2")


def check_requirements() -> bool:
    return _shared.check_requirements()


def resolve_session(input_json: dict, *, initialize: bool = True) -> StateManager:
    return _shared.resolve_session(input_json, initialize=initialize)


def ensure_session_initialized(state: StateManager, input_json: dict) -> None:
    _shared.ensure_session_initialized(state, input_json)


def gc_stale_state_files() -> None:
    _shared.gc_stale_state_files()
