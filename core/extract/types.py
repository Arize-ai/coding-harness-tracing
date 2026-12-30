"""Types shared by the scanner and every extractor."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping, Protocol, Sequence

from core.extract.urls import ParsedUrl


@dataclass(frozen=True)
class Context:
    """Where a scanned text came from. ``source`` is the span attribute it feeds, e.g. ``output.value``."""

    harness: str
    source: str
    tool_name: str | None = None
    path: str = ""


@dataclass(frozen=True)
class Finding:
    """One link. ``kind`` is ``<extractor name>`` or ``<extractor name>.<thing>``; ``value`` is sanitized.

    ``origin`` is the scanned URL it came from; later extractors don't see a claimed URL.
    """

    kind: str
    value: str
    attrs: Mapping[str, str | int] = field(default_factory=dict)
    origin: str = field(default="", compare=False)


class Extractor(Protocol):
    name: str
    sources: tuple[str, ...]  # fnmatch patterns over Context.source
    samples: tuple[str, ...]  # URLs it must match; the contract tests plant secrets in them

    def extract(self, text: str, urls: Sequence[ParsedUrl], ctx: Context) -> Iterable[Finding]: ...
