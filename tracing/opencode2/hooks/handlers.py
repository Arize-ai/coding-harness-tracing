#!/usr/bin/env python3
"""OpenCode V2 hook entry point using the shared OpenCode snapshot reconciler."""
from __future__ import annotations

import os

os.environ.setdefault("ARIZE_OPENCODE_HARNESS", "opencode2")

from tracing.opencode.hooks.handlers import main as _main  # noqa: E402


def main() -> None:
    """Run the shared OpenCode snapshot reconciler against opencode2 state/config."""
    _main()


if __name__ == "__main__":
    main()
