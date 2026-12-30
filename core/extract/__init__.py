"""Extract links from span text before it is redacted.

Stdlib only: hooks import ``core``. Add an extractor by implementing ``Extractor``
in its own module and appending it to ``REGISTRY``; ``scan`` and the output shape don't change.
``GENERIC`` always runs last, so it only sees URLs no registered extractor claimed.
"""

from __future__ import annotations

import json
from fnmatch import fnmatchcase
from itertools import islice
from typing import Collection, Iterator

from core.extract.generic import GenericUrlExtractor
from core.extract.git import GitExtractor
from core.extract.notion import NotionExtractor
from core.extract.types import Context, Extractor, Finding
from core.extract.urls import MAX_URL_CHARS, ParsedUrl, clip, find_urls

__all__ = [
    "Context",
    "DEFAULT_EXTRACTORS",
    "Extractor",
    "Finding",
    "Findings",
    "GENERIC",
    "REGISTRY",
    "all_extractors",
    "ParsedUrl",
    "extract_links",
    "scan",
    "scan_value",
]

# Order matters: a URL claimed by an earlier extractor is withheld from later ones.
REGISTRY: tuple[Extractor, ...] = (GitExtractor(), NotionExtractor())
GENERIC: Extractor = GenericUrlExtractor()
# ``url`` exports any host and path, so it runs only when named.
DEFAULT_EXTRACTORS: frozenset[str] = frozenset({"git", "notion"})

MAX_SCAN_CHARS = 256 * 1024
MAX_PER_KIND = 20
MAX_TOTAL = 50
MAX_PER_EXTRACT = 100
_MAX_DEPTH = 20
_RESERVED = frozenset({"value", "sources"})


def all_extractors() -> tuple[Extractor, ...]:
    """Return every extractor in run order: ``REGISTRY``, then ``GENERIC``."""
    return (*REGISTRY, GENERIC)


class Findings:
    """Per-span links, deduped on (kind, value) in first-seen order, capped per kind and in total."""

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], tuple[Finding, list[str]]] = {}
        self._per_kind: dict[str, int] = {}

    def __len__(self) -> int:
        return len(self._items)

    def add(self, finding: Finding, source: str) -> None:
        key = (finding.kind, finding.value)
        entry = self._items.get(key)
        if entry is not None:
            if source not in entry[1]:
                entry[1].append(source)
            return
        if len(self._items) >= MAX_TOTAL or self._per_kind.get(finding.kind, 0) >= MAX_PER_KIND:
            return
        self._items[key] = (finding, [source])
        self._per_kind[finding.kind] = self._per_kind.get(finding.kind, 0) + 1

    def to_metadata(self) -> dict[str, list[dict]] | None:
        """Return ``{kind: [{"value", <attrs>, "sources"}]}``, or None when empty."""
        if not self._items:
            return None
        out: dict[str, list[dict]] = {}
        for finding, sources in self._items.values():
            entry: dict = {k: v for k, v in finding.attrs.items() if k not in _RESERVED}
            entry["value"] = finding.value
            entry["sources"] = list(sources)
            out.setdefault(finding.kind, []).append(entry)
        return out


def _allowed(source: str, patterns: Collection[str]) -> bool:
    return any(fnmatchcase(source, p) for p in patterns)


def _valid(finding: object, name: str) -> bool:
    return (
        isinstance(finding, Finding)
        and (finding.kind == name or finding.kind.startswith(name + "."))
        and isinstance(finding.value, str)
        and 0 < len(finding.value) <= MAX_URL_CHARS
    )


def scan(
    text: object,
    ctx: Context,
    sink: Findings,
    *,
    extractors: Collection[str] = DEFAULT_EXTRACTORS,
    sources: Collection[str] = ("*",),
) -> None:
    """Add links found in text to sink. Callers gate on the master switch and skip skill spans. Never raises."""
    try:
        if not isinstance(text, str) or not text or not _allowed(ctx.source, sources):
            return
        text = clip(text, MAX_SCAN_CHARS)
        urls = find_urls(text)
        for extractor in all_extractors():
            if extractor.name not in extractors or not _allowed(ctx.source, extractor.sources):
                continue
            try:
                found = [
                    f
                    for f in islice(extractor.extract(text, tuple(urls), ctx), MAX_PER_EXTRACT)
                    if _valid(f, extractor.name)
                ]
            except Exception:
                continue
            for f in found:
                sink.add(f, ctx.source)
            claimed = {f.origin for f in found if f.origin}
            urls = [u for u in urls if u.value not in claimed]
    except Exception:
        return


def _leaves(value: object, path: str, depth: int) -> Iterator[tuple[str, str]]:
    if depth > _MAX_DEPTH:
        return
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(v, f"{path}.{k}" if path else str(k), depth + 1)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            yield from _leaves(v, f"{path}[{i}]", depth + 1)


def scan_value(
    value: object,
    ctx: Context,
    sink: Findings,
    *,
    extractors: Collection[str] = DEFAULT_EXTRACTORS,
    sources: Collection[str] = ("*",),
) -> None:
    """Scan a dict, list or JSON string leaf by leaf; other strings are scanned as text. Never raises."""
    try:
        if isinstance(value, str):
            stripped = value.lstrip()
            if stripped[:1] in ("{", "["):
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
        budget = MAX_SCAN_CHARS
        for path, leaf in _leaves(value, ctx.path, 0):
            if budget <= 0:
                return
            used = min(len(leaf), budget)
            leaf = clip(leaf, budget)
            budget -= used
            leaf_ctx = Context(ctx.harness, ctx.source, ctx.tool_name, path)
            scan(leaf, leaf_ctx, sink, extractors=extractors, sources=sources)
    except Exception:
        return


def extract_links(value: object, ctx: Context, sink: Findings) -> None:
    """Scan value into sink when ``ARIZE_EXTRACT`` is on, with the configured extractors and sources. Never raises.

    Callers skip skill spans.
    """
    try:
        from core.common import env

        if env.extract_enabled:
            scan_value(value, ctx, sink, extractors=env.extractors, sources=env.extract_sources)
    except Exception:
        return
