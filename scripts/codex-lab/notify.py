#!/usr/bin/env python3
"""Observe the notify boundary, then call the unmodified production callback."""

import json
import subprocess
import sys

from record import record


def main() -> int:
    try:
        payload = json.loads(sys.argv[1])
        if not isinstance(payload, dict):
            raise ValueError
        record(
            {
                "hook_event_name": "Notify",
                "session_id": payload.get("thread-id"),
                "turn_id": payload.get("turn-id"),
                "payload_keys": sorted(payload),
            }
        )
    except Exception:
        # Recorder failures must not change the baseline callback's behavior.
        print("lab notify: observation failed", file=sys.stderr)
    if len(sys.argv) < 2:
        return 1
    return subprocess.run(["arize-harness", "hook", "codex", "notify", sys.argv[1]]).returncode


if __name__ == "__main__":
    raise SystemExit(main())
