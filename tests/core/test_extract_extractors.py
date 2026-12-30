"""Positive and negative cases for each built-in link extractor."""

import pytest

from core.extract import Context
from core.extract.generic import GenericUrlExtractor
from core.extract.git import GitExtractor
from core.extract.notion import NotionExtractor
from core.extract.urls import find_urls

CTX = Context(harness="claude-code", source="output.value")


def _run(extractor, text):
    return [(f.kind, f.value, dict(f.attrs)) for f in extractor.extract(text, find_urls(text), CTX)]


class TestGit:
    @pytest.mark.parametrize(
        "text, kind, value, attrs",
        [
            (
                "https://github.com/Arize-ai/coding-harness-tracing/pull/212",
                "git.pr",
                "https://github.com/Arize-ai/coding-harness-tracing/pull/212",
                {"host": "github.com", "repo": "Arize-ai/coding-harness-tracing", "number": 212},
            ),
            (
                "https://github.com/o/r/pull/9/files#diff-1",
                "git.pr",
                "https://github.com/o/r/pull/9",
                {"host": "github.com", "repo": "o/r", "number": 9},
            ),
            (
                "https://ghe.corp.example/o/r/pull/3",
                "git.pr",
                "https://ghe.corp.example/o/r/pull/3",
                {"host": "ghe.corp.example", "repo": "o/r", "number": 3},
            ),
            (
                "https://gitlab.com/g/sub/p/-/merge_requests/7/diffs",
                "git.mr",
                "https://gitlab.com/g/sub/p/-/merge_requests/7",
                {"host": "gitlab.com", "repo": "g/sub/p", "number": 7},
            ),
            (
                "https://github.com/o/r/commit/ABCDEF0123",
                "git.commit",
                "https://github.com/o/r/commit/abcdef0123",
                {"host": "github.com", "repo": "o/r", "sha": "abcdef0123"},
            ),
            (
                "https://gitlab.example.com/g/p/-/commit/abcdef1",
                "git.commit",
                "https://gitlab.example.com/g/p/-/commit/abcdef1",
                {"host": "gitlab.example.com", "repo": "g/p", "sha": "abcdef1"},
            ),
        ],
    )
    def test_matches(self, text, kind, value, attrs):
        assert _run(GitExtractor(), text) == [(kind, value, attrs)]

    def test_gh_pr_create_output(self):
        out = "Creating pull request for feat into main in o/r\n\nhttps://github.com/o/r/pull/42\n"
        assert [f[1] for f in _run(GitExtractor(), out)] == ["https://github.com/o/r/pull/42"]

    def test_git_push_hint(self):
        out = "remote: Create a pull request for 'feat' on GitHub by visiting:\nremote:      https://github.com/o/r/pull/new/feat\n"
        assert _run(GitExtractor(), out) == []

    @pytest.mark.parametrize(
        "text",
        [
            "https://github.com/o/r/pulls",
            "https://github.com/o/r/pull/0",
            "https://github.com/o/r/pull/abc",
            "https://github.com/o/r/issues/5",
            "https://github.com/o/pull/5",
            "https://github.com/o/r/commit/xyz1234",
            "https://github.com/o/r/commit/abc12",
            "https://gitlab.com/p/-/merge_requests/1",
            "https://gitlab.com/g/p/-/issues/1",
            "https://github.com/../r/pull/1",
        ],
    )
    def test_no_match(self, text):
        assert _run(GitExtractor(), text) == []


class TestNotion:
    ID = "0123456789abcdef0123456789abcdef"
    DASHED = "01234567-89ab-cdef-0123-456789abcdef"

    @pytest.mark.parametrize(
        "url, host",
        [
            (f"https://www.notion.so/team/Roadmap-{ID}", "www.notion.so"),
            (f"https://notion.so/{ID.upper()}", "notion.so"),
            (f"https://www.notion.so/{DASHED}", "www.notion.so"),
            (f"https://acme.notion.site/Public-Page-{ID}?pvs=4", "acme.notion.site"),
        ],
    )
    def test_matches(self, url, host):
        assert _run(NotionExtractor(), url) == [
            ("notion.page", f"https://www.notion.so/{self.ID}", {"host": host, "id": self.DASHED})
        ]

    @pytest.mark.parametrize(
        "text",
        [
            "https://www.notion.so/",
            "https://www.notion.so/product",
            f"https://notnotion.so/{ID}",
            f"https://www.notion.so/{ID}0",
            f"https://www.notion.so/{ID}/settings",
        ],
    )
    def test_no_match(self, text):
        assert _run(NotionExtractor(), text) == []


class TestGeneric:
    def test_every_url(self):
        assert _run(GenericUrlExtractor(), "a https://x.com/a b http://y.org/") == [
            ("url", "https://x.com/a", {"host": "x.com"}),
            ("url", "http://y.org/", {"host": "y.org"}),
        ]
