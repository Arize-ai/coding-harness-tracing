"""Contract every registered link extractor must meet; new extractors get these checks unchanged."""

import time

import pytest

from core.extract import Context, Finding, all_extractors
from core.extract.urls import find_urls, sanitize

CTX = Context(harness="claude-code", source="output.value", tool_name="Bash")
SECRET = "zzSECRETzz"


def _with_secrets(url):
    """The URL with the secret in userinfo, path params, query and fragment, bare and in parentheses."""
    planted = url.replace("://", f"://user:{SECRET}@", 1) + f";s={SECRET}?token={SECRET}&a=1#{SECRET}"
    return f"{planted} ({url}?k={SECRET})"


def _secret_text(extractor):
    return " ".join(_with_secrets(u) for u in extractor.samples)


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
    assert extractor.samples and all(sanitize(u) is not None for u in extractor.samples)


def test_names_unique():
    names = [e.name for e in all_extractors()]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("text", PATHOLOGICAL, ids=range(len(PATHOLOGICAL)))
def test_pathological_input(extractor, text):
    start = time.monotonic()
    _run(extractor, text)
    assert time.monotonic() - start < 2.0


def test_matches_each_sample_with_secrets(extractor):
    for url in extractor.samples:
        assert _run(extractor, _with_secrets(url)), url


def test_kinds_are_namespaced(extractor):
    for f in _run(extractor, _secret_text(extractor)):
        assert f.kind == extractor.name or f.kind.startswith(extractor.name + ".")


def test_deterministic(extractor):
    text = _secret_text(extractor)
    assert _run(extractor, text) == _run(extractor, text)


def test_values_sanitized(extractor):
    for f in _run(extractor, _secret_text(extractor)):
        parsed = sanitize(f.value)
        assert parsed is not None and parsed.value == f.value
        assert SECRET not in f.value and SECRET not in repr(dict(f.attrs))


class _Linear:
    name = "linear"
    sources = ("*",)
    samples = ("https://linear.app/acme/issue/ENG-1",)

    def extract(self, text, urls, ctx):
        for u in urls:
            if u.host == "linear.app":
                yield Finding("linear.issue", u.value, {"host": u.host}, origin=u.value)


def test_contract_runs_unchanged_on_a_new_extractor():
    new = _Linear()
    test_name_and_sources(new)
    test_matches_each_sample_with_secrets(new)
    test_kinds_are_namespaced(new)
    test_deterministic(new)
    test_values_sanitized(new)
    for text in PATHOLOGICAL:
        test_pathological_input(new, text)
