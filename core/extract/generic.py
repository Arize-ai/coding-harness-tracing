"""Any http(s) URL that an earlier extractor didn't claim."""

from __future__ import annotations

from typing import Iterable, Sequence

from core.extract.types import Context, Finding
from core.extract.urls import ParsedUrl


class GenericUrlExtractor:
    name = "url"
    sources: tuple[str, ...] = ("*",)
    samples: tuple[str, ...] = ("https://example.com/doc",)

    def extract(self, text: str, urls: Sequence[ParsedUrl], ctx: Context) -> Iterable[Finding]:
        for url in urls:
            yield Finding(kind="url", value=url.value, attrs={"host": url.host}, origin=url.value)
