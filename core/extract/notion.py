"""Notion pages on notion.so and *.notion.site."""

from __future__ import annotations

import re
from typing import Iterable, Sequence

from core.extract.types import Context, Finding
from core.extract.urls import ParsedUrl

_ID_RE = re.compile(
    r"(?:^|-)([0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.IGNORECASE
)


def _is_notion(host: str) -> bool:
    return host == "notion.so" or host.endswith(".notion.so") or host.endswith(".notion.site")


def _page_id(url: ParsedUrl) -> str | None:
    seg = url.segments
    if not seg:
        return None
    match = _ID_RE.search(seg[-1])
    if match is None:
        return None
    h = match.group(1).replace("-", "").lower()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


class NotionExtractor:
    name = "notion"
    sources: tuple[str, ...] = ("*",)
    samples: tuple[str, ...] = (
        "https://www.notion.so/Page-0123456789abcdef0123456789abcdef",
        "https://acme.notion.site/0123456789abcdef0123456789abcdee",
    )

    def extract(self, text: str, urls: Sequence[ParsedUrl], ctx: Context) -> Iterable[Finding]:
        for url in urls:
            if not _is_notion(url.host):
                continue
            page_id = _page_id(url)
            if page_id is None:
                continue
            yield Finding(
                kind="notion.page",
                value=f"https://www.notion.so/{page_id.replace('-', '')}",
                attrs={"host": url.host, "id": page_id},
                origin=url.value,
            )
