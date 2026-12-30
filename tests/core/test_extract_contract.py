"""Contract every registered link extractor must meet; new extractors get these checks unchanged."""

import time

import pytest

from core.extract import Context, all_extractors
from core.extract.urls import find_urls, sanitize

CTX = Context(harness="claude-code", source="output.value", tool_name="Bash")
SECRET = "zzSECRETzz"

# URL shapes every built-in extractor recognizes, each carrying the secret where sanitizing must drop it.
_SHAPES = [
    "https://github.com/o/r/pull/1",
    "https://gitlab.com/g/p/-/merge_requests/2",
    "https://github.com/o/r/commit/abcdef1",
    "https://www.notion.so/Page-0123456789abcdef0123456789abcdef",
    "https://acme.notion.site/0123456789abcdef0123456789abcdee",
    "https://example.com/doc",
]
SECRET_TEXT = " ".join(
    f"{u.replace('https://', f'https://user:{SECRET}@')}?token={SECRET}&a=1#{SECRET} ({u}?k={SECRET})" for u in _SHAPES
)

PATHOLOGICAL = [
    "",
    "https://" * 40_000,
    "/" * 300_000,
    ":" * 300_000,
    "a" * 300_000,
    "(" * 100_000 + "https://a.com/" + ")" * 100_000,
    "https://a.com/" + "-" * 300_000,
    "https://" + "a." * 100_000 + "com/",
    "https://github.com/" + "o/" * 100_000 + "pull/1",
    "https://www.notion.so/" + "-" * 100_000 + "0" * 32,
    "\x00\udcff\u202e https://a.com/\u00e9 " * 1000,
]


def _run(extractor, text):
    return list(extractor.extract(text, find_urls(text), CTX))


@pytest.fixture(params=all_extractors(), ids=lambda e: e.name)
def extractor(request):
    return request.param


def test_name_and_sources(extractor):
    assert isinstance(extractor.name, str) and extractor.name.isidentifier()
    assert isinstance(extractor.sources, tuple) and all(isinstance(p, str) for p in extractor.sources)


def test_names_unique():
    names = [e.name for e in all_extractors()]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("text", PATHOLOGICAL, ids=range(len(PATHOLOGICAL)))
def test_pathological_input(extractor, text):
    start = time.monotonic()
    _run(extractor, text)
    assert time.monotonic() - start < 2.0


def test_finds_something(extractor):
    assert _run(extractor, SECRET_TEXT)


def test_kinds_are_namespaced(extractor):
    for f in _run(extractor, SECRET_TEXT):
        assert f.kind == extractor.name or f.kind.startswith(extractor.name + ".")


def test_deterministic(extractor):
    assert _run(extractor, SECRET_TEXT) == _run(extractor, SECRET_TEXT)


def test_values_sanitized(extractor):
    for f in _run(extractor, SECRET_TEXT):
        parsed = sanitize(f.value)
        assert parsed is not None and parsed.value == f.value
        assert SECRET not in f.value and SECRET not in repr(dict(f.attrs))
