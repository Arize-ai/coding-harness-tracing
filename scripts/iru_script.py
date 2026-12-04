"""Push a stable release's macOS MDM script to its Iru custom script, for publish.yml.

    python scripts/iru_script.py <version> <install.sh>

Reads IRU_API_URL, IRU_SCRIPT_ID and IRU_API_TOKEN from the environment. Never prints the
token or any Settings value.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VERSION_KEY = "PACKAGE_VERSION"
_PRERELEASE = re.compile(r"(?:a|b|rc)\d+|\.dev\d+")
_ASSIGNMENT = re.compile(r"\s*[A-Z][A-Z0-9_]*=")
_FILLER = re.compile(r"\s*(?:#.*)?")
# Bash double-quoted text without expansions: \-escapes allowed, raw " $ ` not.
_SETTING = re.compile(r'(?P<indent>\s*)(?P<key>[A-Z][A-Z0-9_]*)="(?P<value>(?:[^"\\$`]|\\.)*)"(?P<rest>\s*(?:#.*)?)')


class ScriptError(Exception):
    """A script, response or setting that can't be used; the message holds no values."""


def parse_settings(script: str) -> tuple[list[str], int, int, dict[str, str]]:
    """Return (lines, start, end, key -> raw value) for the Settings block.

    The block runs from the first ``KEY=`` line to the last one before a line that is neither
    an assignment, blank nor a comment.
    """
    lines = script.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if _ASSIGNMENT.match(line)), None)
    if start is None:
        raise ScriptError("no Settings block")
    settings: dict[str, str] = {}
    end = i = start
    while i < len(lines):
        text = lines[i].rstrip("\r\n")
        if _ASSIGNMENT.match(text):
            m = _SETTING.fullmatch(text)
            if not m:
                raise ScriptError(f'line {i + 1} of the Settings block is not KEY="value"')
            settings.setdefault(m["key"], m["value"])
            end = i + 1
        elif not _FILLER.fullmatch(text):
            break
        i += 1
    return lines, start, end, settings


def build_body(repo: str, live: str, version: str) -> tuple[str, list[str]]:
    """Return the new script body and the names of live settings it drops."""
    lines, start, end, repo_settings = parse_settings(repo)
    if VERSION_KEY not in repo_settings:
        raise ScriptError(f"no {VERSION_KEY} line in the repo script")
    live_settings = parse_settings(live)[3]
    block = []
    for line in lines[start:end]:
        text = line.rstrip("\r\n")
        m = _SETTING.fullmatch(text)
        if m:
            key = m["key"]
            value = version if key == VERSION_KEY else live_settings.get(key, m["value"])
            line = f'{m["indent"]}{key}="{value}"{m["rest"]}{line[len(text):]}'
        block.append(line)
    dropped = sorted(set(live_settings) - set(repo_settings))
    return "".join(lines[:start] + block + lines[end:]), dropped


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turn redirects into HTTPError, so the bearer token never goes to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_open = urllib.request.build_opener(_NoRedirect).open


def _request(method: str, url: str, token: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _open(req, timeout=30) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise ScriptError(f"{method} returned HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise ScriptError(f"{method} failed: {type(reason).__name__}") from None
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        raise ScriptError(f"{method} returned a body that is not JSON") from None


def _live_script(url: str, token: str) -> str:
    script = _request("GET", url, token).get("script")
    if not isinstance(script, str) or not script:
        raise ScriptError("the fetched custom script has no script")
    return script


def run(version: str, install_sh: Path, env: dict[str, str]) -> int:
    if _PRERELEASE.search(version):
        print(f"::notice::{version} is a pre-release; Iru script not updated")
        return 0
    token = env.get("IRU_API_TOKEN", "")
    if not token:
        print("::notice::IRU_API_TOKEN is not set; Iru script not updated")
        return 0
    base, script_id = env.get("IRU_API_URL", ""), env.get("IRU_SCRIPT_ID", "")
    missing = [n for n, v in (("IRU_API_URL", base), ("IRU_SCRIPT_ID", script_id)) if not v]
    if missing:
        raise ScriptError(f"{' and '.join(missing)} not set")
    if not install_sh.is_file():
        raise ScriptError(f"the tag has no {install_sh.name}")
    repo = install_sh.read_text()
    if VERSION_KEY not in parse_settings(repo)[3]:
        raise ScriptError(f"no {VERSION_KEY} line in the repo script")

    url = f"{base.rstrip('/')}/api/v1/library/custom-scripts/{urllib.parse.quote(script_id, safe='')}"
    live = _live_script(url, token)
    body, dropped = build_body(repo, live, version)
    for name in dropped:
        print(f"::notice::dropped setting {name}, which the new script doesn't have")
    if body == live:
        print(f"::notice::Iru script already installs {version}; not updated")
        return 0
    _request("PATCH", url, token, {"script": body})
    if parse_settings(_live_script(url, token))[3].get(VERSION_KEY) != version:
        raise ScriptError(f"the updated Iru script does not set {VERSION_KEY} to {version}")
    print(f"Iru script updated to {version}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        return run(argv[0], Path(argv[1]), dict(os.environ))
    except ScriptError as e:
        print(f"::error::{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
