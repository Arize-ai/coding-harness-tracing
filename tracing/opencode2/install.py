#!/usr/bin/env python3
"""OpenCode V2 tracing harness installer.

Handles install and uninstall for OpenCode V2 plugin tracing. Unlike Gemini /
Claude Code, OpenCode V2 loads plugins **in-process** inside its Bun runtime —
delivery is a file drop into the global plugins dir, not a JSON settings merge.

Usage (called by the shell router):
    python tracing/opencode2/install.py install
    python tracing/opencode2/install.py uninstall
"""

from __future__ import annotations

import sys

from core.setup import (
    configure_harness_backend,
    dry_run,
    ensure_shared_runtime,
    info,
    install_skills,
    load_setup_config,
    preflight_backend_replacement,
    prompt_content_logging,
    remove_harness_entry,
    remove_harness_files,
    warn,
    write_logging_config,
)
from core.setup.assets import install_plugin_ts
from tracing.opencode2.constants import HARNESS_NAME

# Header-marker the installer writes into the shim and checks on uninstall so
# we never delete a user's own plugin file.
_HEADER_MARKER = "// Arize opencode tracing plugin (shim)."


# ---------------------------------------------------------------------------
# Path helpers (re-read constants each call so tests can monkeypatch them)
# ---------------------------------------------------------------------------


def _plugin_dir():
    from tracing.opencode2.constants import PLUGIN_DIR

    return PLUGIN_DIR


def _plugin_file():
    from tracing.opencode2.constants import PLUGIN_FILE

    return PLUGIN_FILE


# ---------------------------------------------------------------------------
# Plugin file-drop / removal
# ---------------------------------------------------------------------------


def _warn_if_legacy_plugin() -> None:
    try:
        from tracing.opencode.constants import PLUGIN_FILE as legacy
    except Exception:
        return
    try:
        text = legacy.read_text(encoding="utf-8")
    except OSError:
        return
    if text.startswith(_HEADER_MARKER):
        warn(
            f"legacy opencode (V1) Arize plugin also exists at {legacy}; "
            "OpenCode V2 may try to load it. Uninstall opencode if you only use opencode2."
        )


def _install_plugin() -> None:
    """Write the generated plugin into OpenCode V2's plugins dir."""
    plugin_file = _plugin_file()
    _warn_if_legacy_plugin()
    install_plugin_ts("opencode2", plugin_file)


def _uninstall_plugin() -> None:
    """Delete the plugin file only when it carries our header marker."""
    plugin_file = _plugin_file()
    try:
        text = plugin_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return

    if not text.startswith(_HEADER_MARKER):
        return

    if dry_run():
        info(f"would remove opencode2 plugin {plugin_file}")
        return

    plugin_file.unlink()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def install(with_skills: bool = False) -> None:
    """Install the opencode2 plugin shim and register in config.json."""
    backend = preflight_backend_replacement(HARNESS_NAME)
    ensure_shared_runtime()

    config = load_setup_config()
    configure_harness_backend(HARNESS_NAME, config, backend=backend)

    # Logging settings are global. Prompt only if no `logging:` block exists yet.
    if (config.get("logging") if config else None) is None:
        logging_block = prompt_content_logging()
        write_logging_config(logging_block)
    else:
        info("Using existing logging settings from config.json")

    _install_plugin()

    if with_skills:
        install_skills(HARNESS_NAME)

    info("opencode2 tracing installed")


def uninstall() -> None:
    """Remove the opencode2 plugin shim and deregister from config.json."""
    _uninstall_plugin()

    remove_harness_entry(HARNESS_NAME)
    remove_harness_files(HARNESS_NAME)
    info("opencode2 tracing uninstalled")


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Dispatch install / uninstall from the command line."""
    if len(sys.argv) < 2 or sys.argv[1] not in ("install", "uninstall"):
        print(f"usage: {sys.argv[0]} {{install|uninstall}} [--with-skills]", file=sys.stderr)
        sys.exit(1)

    action = sys.argv[1]
    flags = set(sys.argv[2:])

    if action == "install":
        install(with_skills="--with-skills" in flags)
    else:
        uninstall()


if __name__ == "__main__":
    main()
