"""Find http(s) URLs in text and sanitize them for export."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

MAX_URL_CHARS = 2048
MAX_URLS = 200

# Stops at whitespace, quotes, angle brackets, backslashes (escaped JSON) and table pipes.
_STOP = "<>\"'`\\|"
_URL_RE = re.compile(rf"https?://[^\s{re.escape(_STOP)}]+", re.IGNORECASE)
_TRAILING = ".,;:!?*_~"
_PAIRS = {")": "(", "]": "[", "}": "{"}
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")


@dataclass(frozen=True)
class ParsedUrl:
    """A sanitized URL: no userinfo, query or fragment; lowercase scheme and host."""

    value: str
    scheme: str
    host: str
    path: str

    @property
    def segments(self) -> tuple[str, ...]:
        return tuple(s for s in self.path.split("/") if s)


def _trim(raw: str) -> str:
    """Strip trailing punctuation and unbalanced closing brackets."""
    counts = {c: raw.count(c) for c in (*_PAIRS, *_PAIRS.values())}
    end = len(raw)
    while end:
        last = raw[end - 1]
        if last in _TRAILING:
            end -= 1
        elif last in _PAIRS and counts[last] > counts[_PAIRS[last]]:
            counts[last] -= 1
            end -= 1
        else:
            break
    return raw[:end]


def sanitize(raw: str) -> ParsedUrl | None:
    """Return the sanitized URL, or None if it isn't a usable http(s) URL."""
    raw = _trim(raw)
    if not raw or len(raw) > MAX_URL_CHARS:
        return None
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not _HOST_RE.fullmatch(host):
        return None
    netloc = f"{host}:{port}" if port is not None else host
    # ;params (e.g. jsessionid) carry session tokens.
    path = "/".join(seg.split(";", 1)[0] for seg in parts.path.split("/"))
    return ParsedUrl(value=f"{scheme}://{netloc}{path}", scheme=scheme, host=host, path=path)


def _stops(ch: str) -> bool:
    return ch.isspace() or ch in _STOP


def clip(text: str, limit: int) -> str:
    """Return at most ``limit`` chars of text, dropping a URL the cut would split."""
    if len(text) <= limit:
        return text
    if _stops(text[limit]):
        return text[:limit]
    end = limit
    while end and not _stops(text[end - 1]):
        end -= 1
    return text[:end]


def find_urls(text: str) -> list[ParsedUrl]:
    """Return sanitized URLs in text, deduped, in first-seen order."""
    seen: dict[str, ParsedUrl] = {}
    for match in _URL_RE.finditer(text):
        url = sanitize(match.group(0))
        if url is not None and url.value not in seen:
            seen[url.value] = url
            if len(seen) >= MAX_URLS:
                break
    return list(seen.values())
