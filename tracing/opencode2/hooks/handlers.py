#!/usr/bin/env python3
"""OpenCode V2 hook entry point using the shared OpenCode snapshot reconciler."""
from __future__ import annotations

from tracing.opencode.hooks import adapter

adapter.configure_harness("opencode2")

from tracing.opencode.hooks.handlers import run_harness  # noqa: E402


def main() -> None:
    """Run the shared OpenCode snapshot reconciler against opencode2 state/config."""
    run_harness("opencode2")


if __name__ == "__main__":
    main()
