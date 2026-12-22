"""A version-only Codex client for installer tests that do not run model tasks."""

import os
from pathlib import Path


def fake_codex_client(directory: Path, version: str = "0.179.0") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    client = directory / ("codex.cmd" if os.name == "nt" else "codex")
    content = (
        f"@echo off\necho codex-cli {version}\n" if os.name == "nt" else f"#!/bin/sh\nprintf 'codex-cli {version}\\n'\n"
    )
    if not client.exists():
        client.write_text(content)
        client.chmod(0o755)
    return directory
