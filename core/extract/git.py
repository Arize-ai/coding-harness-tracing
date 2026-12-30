"""Pull requests, merge requests and commits, matched by path shape on any host."""

from __future__ import annotations

import re
from typing import Iterable, Sequence

from core.extract.types import Context, Finding
from core.extract.urls import ParsedUrl

_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
_NUMBER_RE = re.compile(r"[1-9][0-9]{0,9}")
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")


def _base(url: ParsedUrl) -> str:
    return url.value[: len(url.value) - len(url.path)]


def _repo_ok(parts: Sequence[str]) -> bool:
    return len(parts) >= 2 and all(_NAME_RE.fullmatch(p) and p not in (".", "..") for p in parts)


def _match(url: ParsedUrl) -> Finding | None:
    seg = url.segments
    # GitLab: <group>/.../<project>/-/merge_requests/<n> or /-/commit/<sha>
    if "-" in seg:
        i = seg.index("-")
        repo, rest = seg[:i], seg[i + 1 :]
        if not _repo_ok(repo) or len(rest) < 2:
            return None
        if rest[0] == "merge_requests" and _NUMBER_RE.fullmatch(rest[1]):
            return _finding("git.mr", url, repo, f"/-/merge_requests/{rest[1]}", number=int(rest[1]))
        if rest[0] == "commit" and _SHA_RE.fullmatch(rest[1]):
            return _finding("git.commit", url, repo, f"/-/commit/{rest[1].lower()}", sha=rest[1].lower())
        return None
    # GitHub: <owner>/<repo>/pull/<n> or /commit/<sha>
    if len(seg) < 4 or not _repo_ok(seg[:2]):
        return None
    if seg[2] == "pull" and _NUMBER_RE.fullmatch(seg[3]):
        return _finding("git.pr", url, seg[:2], f"/pull/{seg[3]}", number=int(seg[3]))
    if seg[2] == "commit" and _SHA_RE.fullmatch(seg[3]):
        return _finding("git.commit", url, seg[:2], f"/commit/{seg[3].lower()}", sha=seg[3].lower())
    return None


def _finding(kind: str, url: ParsedUrl, repo: Sequence[str], suffix: str, **attrs: str | int) -> Finding:
    name = "/".join(repo)
    return Finding(
        kind=kind,
        value=f"{_base(url)}/{name}{suffix}",
        attrs={"host": url.host, "repo": name, **attrs},
        origin=url.value,
    )


class GitExtractor:
    name = "git"
    sources: tuple[str, ...] = ("*",)
    samples: tuple[str, ...] = (
        "https://github.com/o/r/pull/1",
        "https://gitlab.com/g/p/-/merge_requests/2",
        "https://github.com/o/r/commit/abcdef1",
    )

    def extract(self, text: str, urls: Sequence[ParsedUrl], ctx: Context) -> Iterable[Finding]:
        for url in urls:
            found = _match(url)
            if found is not None:
                yield found
