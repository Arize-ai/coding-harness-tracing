#!/usr/bin/env python3
"""OpenCode V2 hook entry point using the shared OpenCode snapshot reconciler."""
from __future__ import annotations

from tracing.opencode2.hooks import adapter
from tracing.opencode.hooks.handlers import run_harness


def main() -> None:
    """Run the shared OpenCode snapshot reconciler against opencode2 state/config."""
    adapter.configure_harness()
    run_harness("opencode2")


if __name__ == "__main__":
    main()
