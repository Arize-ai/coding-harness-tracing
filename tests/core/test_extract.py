"""Tests for core.extract: URL sanitizing, the Findings sink, scan and scan_value."""

import json

import pytest

import core.extract as extract
from core.extract import Context, Finding, Findings, scan, scan_value
from core.extract.urls import MAX_URL_CHARS, MAX_URLS, clip, find_urls, sanitize

CTX = Context(harness="claude-code", source="output.value", tool_name="Bash")
PR = "https://github.com/o/r/pull/1"
NOTION = "https://www.notion.so/Page-0123456789abcdef0123456789abcdef"


def _values(text):
    return [u.value for u in find_urls(text)]


def _scan(text, ctx=CTX, **kw):
    sink = Findings()
    scan(text, ctx, sink, **kw)
    return sink.to_metadata() or {}


class _Spy:
    """Extractor that records what it was called with."""

    name = "spy"
    sources = ("*",)

    def __init__(self, findings=(), raises=False):
        self.calls = []
        self._findings = findings
        self._raises = raises

    def extract(self, text, urls, ctx):
        self.calls.append((text, tuple(u.value for u in urls), ctx))
        if self._raises:
            raise RuntimeError("boom")
        return list(self._findings)


class TestUrls:
    @pytest.mark.parametrize(
        "text, expected",
        [
            ("see https://a.com/x.", ["https://a.com/x"]),
            ("(https://a.com/x)", ["https://a.com/x"]),
            ("[t](https://a.com/x) done", ["https://a.com/x"]),
            ("**https://a.com/x**", ["https://a.com/x"]),
            ("https://en.wikipedia.org/wiki/A_(b)", ["https://en.wikipedia.org/wiki/A_(b)"]),
            ('{"u": "https://a.com/x\\"}', ["https://a.com/x"]),
            ('"https://a.com/x\\nnext"', ["https://a.com/x"]),
            ("| https://a.com/x | y |", ["https://a.com/x"]),
            ("HTTPS://A.COM/Path", ["https://a.com/Path"]),
            ("https://a.com:8443/x", ["https://a.com:8443/x"]),
            ("https://a.com/x https://a.com/x", ["https://a.com/x"]),
        ],
    )
    def test_find(self, text, expected):
        assert _values(text) == expected

    def test_strips_userinfo_query_fragment(self):
        assert _values("https://user:SECRET1@a.com/p?token=SECRET2#SECRET3") == ["https://a.com/p"]

    def test_strips_path_params(self):
        assert _values("https://a.com/x;jsessionid=SECRET1/y;v=SECRET2") == ["https://a.com/x/y"]

    @pytest.mark.parametrize("limit", [0, 5, 13, 14, 15, 40])
    def test_clip_never_splits_a_url(self, limit):
        text = "see https://a.com/long/path done"
        clipped = clip(text, limit)
        assert len(clipped) <= limit
        assert _values(clipped) in ([], ["https://a.com/long/path"])
        assert text.startswith(clipped)

    def test_clip_keeps_text_ending_at_a_stop(self):
        assert clip("https://a.com/x rest", 15) == "https://a.com/x"

    @pytest.mark.parametrize(
        "raw",
        [
            "ftp://a.com/x",
            "https://",
            "https://-bad.com/",
            "https://a_b.com/",
            "https://[::1]/x",
            "https://a.com:99999/",
        ],
    )
    def test_rejects(self, raw):
        assert sanitize(raw) is None

    def test_url_length_boundary(self):
        base = "https://a.com/"
        assert sanitize(base + "x" * (MAX_URL_CHARS - len(base))) is not None
        assert sanitize(base + "x" * (MAX_URL_CHARS - len(base) + 1)) is None

    def test_url_count_cap(self):
        text = " ".join(f"https://a.com/{i}" for i in range(MAX_URLS + 10))
        assert len(find_urls(text)) == MAX_URLS


class TestFindings:
    def test_empty_is_none(self):
        assert Findings().to_metadata() is None

    def test_dedupes_and_tracks_sources(self):
        sink = Findings()
        f = Finding("git.pr", PR, {"number": 1})
        sink.add(f, "input.value")
        sink.add(Finding("git.pr", PR, {"number": 1}), "output.value")
        sink.add(f, "input.value")
        assert sink.to_metadata() == {
            "git.pr": [{"number": 1, "value": PR, "sources": ["input.value", "output.value"]}]
        }

    def test_first_seen_order(self):
        sink = Findings()
        for i in (3, 1, 2):
            sink.add(Finding("url", f"https://a.com/{i}"), "s")
        assert [e["value"] for e in sink.to_metadata()["url"]] == [f"https://a.com/{i}" for i in (3, 1, 2)]

    def test_per_kind_cap(self):
        sink = Findings()
        for i in range(extract.MAX_PER_KIND + 5):
            sink.add(Finding("url", f"https://a.com/{i}"), "s")
        sink.add(Finding("git.pr", PR), "s")
        out = sink.to_metadata()
        assert len(out["url"]) == extract.MAX_PER_KIND
        assert len(out["git.pr"]) == 1

    def test_total_cap(self):
        sink = Findings()
        for i in range(extract.MAX_TOTAL + 5):
            sink.add(Finding(f"k{i % 10}", f"https://a.com/{i}"), "s")
        assert len(sink) == extract.MAX_TOTAL

    def test_attrs_cannot_override_reserved_keys(self):
        sink = Findings()
        sink.add(Finding("url", "https://a.com/", {"value": "x", "sources": "y", "host": "a.com"}), "s")
        assert sink.to_metadata() == {"url": [{"host": "a.com", "value": "https://a.com/", "sources": ["s"]}]}

    def test_serializes_to_json(self):
        sink = Findings()
        scan(f"{PR} {NOTION}", CTX, sink)
        json.dumps(sink.to_metadata())


class TestScan:
    def test_defaults_skip_generic_url(self):
        out = _scan(f"{PR} https://internal.example.com/doc")
        assert set(out) == {"git.pr"}

    def test_named_generic_url(self):
        out = _scan(f"{PR} https://internal.example.com/doc", extractors={"git", "url"})
        assert [e["value"] for e in out["url"]] == ["https://internal.example.com/doc"]

    def test_claimed_urls_not_repeated_as_generic(self):
        out = _scan(f"{PR} {NOTION}", extractors={"git", "notion", "url"})
        assert set(out) == {"git.pr", "notion.page"}

    def test_unclaimed_when_owner_disabled(self):
        out = _scan(PR, extractors={"url"})
        assert out == {"url": [{"host": "github.com", "value": PR, "sources": ["output.value"]}]}

    def test_source_patterns(self):
        assert _scan(PR, sources=("input.*",)) == {}
        assert "git.pr" in _scan(PR, sources=("input.*", "output.value"))

    def test_extractor_sources(self, monkeypatch):
        spy = _Spy()
        spy.sources = ("tool.*",)
        monkeypatch.setattr(extract, "REGISTRY", (spy,))
        _scan("x", extractors={"spy"})
        _scan("x", ctx=Context("h", "tool.command"), extractors={"spy"})
        assert [c[2].source for c in spy.calls] == ["tool.command"]

    @pytest.mark.parametrize("text", [None, "", 42, b"https://github.com/o/r/pull/1"])
    def test_non_text_is_ignored(self, text):
        assert _scan(text) == {}

    def test_unknown_extractor_names_ignored(self):
        assert set(_scan(PR, extractors={"git", "nope"})) == {"git.pr"}

    def test_scan_cap_boundary(self):
        pad = "x " * ((extract.MAX_SCAN_CHARS - len(PR) - 1) // 2)
        inside = pad + " " * (extract.MAX_SCAN_CHARS - len(pad) - len(PR)) + PR
        assert len(inside) == extract.MAX_SCAN_CHARS
        assert "git.pr" in _scan(inside)
        assert _scan(inside + " https://github.com/o/r/pull/2")["git.pr"][-1]["number"] == 1
        assert _scan(" " + inside) == {}

    def test_url_straddling_the_cap_is_dropped(self):
        long_pr = "https://github.com/o/r/pull/12345"
        text = " " * (extract.MAX_SCAN_CHARS - len(long_pr) + 3) + long_pr
        assert _scan(text) == {}

    def test_raising_extractor_drops_only_its_own(self, monkeypatch):
        monkeypatch.setattr(extract, "REGISTRY", (_Spy(raises=True), *extract.REGISTRY))
        assert set(_scan(PR, extractors={"spy", "git"})) == {"git.pr"}

    def test_invalid_findings_dropped(self, monkeypatch):
        bad = [
            Finding("other.kind", "https://a.com/"),
            Finding("spy", ""),
            Finding("spy", "x" * (MAX_URL_CHARS + 1)),
            "not a finding",
            Finding("spy.ok", "https://a.com/ok"),
        ]
        monkeypatch.setattr(extract, "REGISTRY", (_Spy(bad),))
        assert _scan("x", extractors={"spy"}) == {
            "spy.ok": [{"value": "https://a.com/ok", "sources": ["output.value"]}]
        }

    def test_new_extractor_needs_only_registry(self, monkeypatch):
        """A new extractor registered in core changes nothing else: scan runs it and its kind appears."""

        class Linear:
            name = "linear"
            sources = ("*",)
            samples = ("https://linear.app/t/issue/ENG-1",)

            def extract(self, text, urls, ctx):
                for u in urls:
                    if u.host == "linear.app":
                        yield Finding("linear.issue", u.value, origin=u.value)

        monkeypatch.setattr(extract, "REGISTRY", (*extract.REGISTRY, Linear()))
        out = _scan(f"{PR} https://linear.app/t/issue/ENG-1", extractors={"git", "linear", "url"})
        assert set(out) == {"git.pr", "linear.issue"}


class TestScanValue:
    def _run(self, value, **kw):
        sink = Findings()
        scan_value(value, Context("h", "input.value"), sink, **kw)
        return sink.to_metadata() or {}

    def test_dict_and_nested_list(self):
        out = self._run({"a": PR, "b": [{"c": NOTION}], "n": 5, "x": None})
        assert set(out) == {"git.pr", "notion.page"}

    def test_json_string_scanned_per_leaf(self):
        out = self._run(json.dumps({"cmd": f"gh pr view {PR}"}))
        assert out["git.pr"][0]["value"] == PR

    def test_invalid_json_scanned_as_text(self):
        assert "git.pr" in self._run("{not json " + PR)

    def test_plain_string(self):
        assert "git.pr" in self._run(PR)

    def test_leaf_paths(self, monkeypatch):
        spy = _Spy()
        monkeypatch.setattr(extract, "REGISTRY", (spy,))
        self._run({"a": "x", "b": [{"c": "y"}]}, extractors={"spy"})
        assert [c[2].path for c in spy.calls] == ["a", "b[0].c"]
        assert {c[2].source for c in spy.calls} == {"input.value"}

    def test_total_budget(self, monkeypatch):
        spy = _Spy()
        monkeypatch.setattr(extract, "REGISTRY", (spy,))
        big = "a" * (extract.MAX_SCAN_CHARS - 10)
        self._run([big, "b " * 10, "c"], extractors={"spy"})
        assert sum(len(c[0]) for c in spy.calls) == extract.MAX_SCAN_CHARS
        assert len(spy.calls) == 2

    def test_url_straddling_the_budget_is_dropped(self):
        long_pr = "https://github.com/o/r/pull/12345"
        assert self._run(["x " * ((extract.MAX_SCAN_CHARS - 30) // 2), long_pr]) == {}

    def test_deep_nesting_does_not_raise(self):
        value: object = PR
        for _ in range(1000):
            value = [value]
        assert self._run(value) == {}
