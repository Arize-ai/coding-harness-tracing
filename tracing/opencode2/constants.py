"""Constants for the OpenCode V2 tracing harness installer."""

from __future__ import annotations

from pathlib import Path

HARNESS_NAME = "opencode2"
DISPLAY_NAME = "opencode2"

# OpenCode V2 discovers plugins in ~/.config/opencode/plugins/.
OPENCODE_CONFIG_DIR = Path.home() / ".config" / "opencode"
PLUGIN_DIR = OPENCODE_CONFIG_DIR / "plugins"
PLUGIN_FILE = PLUGIN_DIR / "arize-tracing.ts"
PLUGIN_SOURCE = Path(__file__).parent / "plugin" / "arize-tracing.ts"

HARNESS_HOME = ".config/opencode"
HARNESS_BIN = "opencode"
