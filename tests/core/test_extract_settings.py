"""Tests for the ARIZE_EXTRACT* settings, extract_links, and links in build_span metadata."""

import json

import pytest

from core.common import build_span, env
from core.extract import DEFAULT_EXTRACTORS, Context, Finding, Findings, extract_links

PR = "https://github.com/o/r/pull/3"
NOTION = "https://www.notion.so/Page-0123456789abcdef0123456789abcdef"
CTX = Context(harness="claude-code", source="output.value", tool_name="Bash")


@pytest.fixture(autouse=True)
def _version(monkeypatch):
    monkeypatch.setattr("core.version", lambda: "1.2.3")


def _config(monkeypatch, extract):
    monkeypatch.setattr(
        "core.config.load_effective_config",
        lambda config_path=None: {} if extract is None else {"extract": extract},
    )
    env.invalidate_caches()


def _metadata(links=None, attrs=None):
    result = build_span(name="t", kind="TOOL", span_id="aa", trace_id="bb", start_ms=1000, attrs=attrs, links=links)
    span = result["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    by_key = {a["key"]: a["value"] for a in span["attributes"]}
    return json.loads(by_key["metadata"]["stringValue"])


def _collect(text, ctx=CTX):
    sink = Findings()
    extract_links(text, ctx, sink)
    return sink


class TestSettings:
    def test_defaults(self, monkeypatch):
        _config(monkeypatch, None)
        assert env.extract_enabled is False
        assert env.extractors == DEFAULT_EXTRACTORS == frozenset({"git", "notion"})
        assert env.extract_sources == ("*",)

    def test_config(self, monkeypatch):
        _config(monkeypatch, {"enabled": True, "extractors": ["git", "url"], "sources": ["output.value", "tool.*"]})
        assert env.extract_enabled is True
        assert env.extractors == {"git", "url"}
        assert env.extract_sources == ("output.value", "tool.*")

    def test_config_comma_strings(self, monkeypatch):
        _config(monkeypatch, {"extractors": "git, url", "sources": "output.value,tool.*"})
        assert env.extractors == {"git", "url"}
        assert env.extract_sources == ("output.value", "tool.*")

    def test_env_beats_config(self, monkeypatch):
        _config(monkeypatch, {"enabled": True, "extractors": ["url"], "sources": ["input.value"]})
        monkeypatch.setenv("ARIZE_EXTRACT", "false")
        monkeypatch.setenv("ARIZE_EXTRACTORS", " Notion , git,,git ")
        monkeypatch.setenv("ARIZE_EXTRACT_SOURCES", "output.value")
        assert env.extract_enabled is False
        assert env.extractors == {"notion", "git"}
        assert env.extract_sources == ("output.value",)

    @pytest.mark.parametrize("raw, expected", [("true", True), ("TRUE", True), ("1", False), ("", False)])
    def test_env_flag_values(self, monkeypatch, raw, expected):
        _config(monkeypatch, {"enabled": True})
        monkeypatch.setenv("ARIZE_EXTRACT", raw)
        assert env.extract_enabled is expected

    @pytest.mark.parametrize("raw", ["", "  ", ",", " , "])
    def test_blank_env_lists_fall_back(self, monkeypatch, raw):
        _config(monkeypatch, {"extractors": ["url"]})
        monkeypatch.setenv("ARIZE_EXTRACTORS", raw)
        monkeypatch.setenv("ARIZE_EXTRACT_SOURCES", raw)
        assert env.extractors == {"url"}
        assert env.extract_sources == ("*",)

    @pytest.mark.parametrize(
        "block",
        [{"enabled": "yes", "extractors": 5, "sources": [1, None]}, {"extractors": [], "sources": []}, "on", []],
    )
    def test_invalid_config_uses_defaults(self, monkeypatch, block):
        _config(monkeypatch, block)
        assert env.extract_enabled is False
        assert env.extractors == DEFAULT_EXTRACTORS
        assert env.extract_sources == ("*",)


class TestExtractLinks:
    def test_off_by_default(self):
        assert _collect(PR).to_metadata() is None

    def test_on_uses_default_extractors(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")
        out = _collect(f"{PR} {NOTION} https://internal.example.com/doc").to_metadata()
        assert set(out) == {"git.pr", "notion.page"}

    def test_url_only_when_named(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")
        monkeypatch.setenv("ARIZE_EXTRACTORS", "git,url")
        out = _collect(f"{PR} https://internal.example.com/doc").to_metadata()
        assert set(out) == {"git.pr", "url"}

    def test_sources_setting(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")
        monkeypatch.setenv("ARIZE_EXTRACT_SOURCES", "output.value")
        assert _collect(PR, Context("claude-code", "input.value")).to_metadata() is None
        assert _collect(PR).to_metadata() is not None

    def test_structured_value(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")
        out = _collect({"command": f"gh pr view {PR}"}).to_metadata()
        assert out["git.pr"][0]["value"] == PR

    def test_settings_failure_does_not_raise(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")

        def boom(self):
            raise RuntimeError("bad settings")

        monkeypatch.setattr(type(env), "extractors", property(boom))
        assert _collect(PR).to_metadata() is None


class TestBuildSpanLinks:
    def _sink(self, *values):
        sink = Findings()
        for v in values:
            sink.add(Finding("git.pr", v, {"number": int(v.rsplit("/", 1)[1])}), "output.value")
        return sink

    def test_links_added_when_on(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")
        assert _metadata(self._sink(PR)) == {
            "coding-harness-tracing": {
                "links": {"git.pr": [{"number": 3, "sources": ["output.value"], "value": PR}]},
                "version": "1.2.3",
            }
        }

    @pytest.mark.parametrize("enabled", [None, "false"])
    def test_byte_identical_when_off(self, monkeypatch, enabled):
        if enabled is not None:
            monkeypatch.setenv("ARIZE_EXTRACT", enabled)
        without = build_span(name="t", kind="TOOL", span_id="aa", trace_id="bb", start_ms=1000)
        with_links = build_span(name="t", kind="TOOL", span_id="aa", trace_id="bb", start_ms=1000, links=self._sink(PR))
        assert json.dumps(with_links) == json.dumps(without)

    def test_empty_links_omitted(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")
        assert _metadata(Findings()) == {"coding-harness-tracing": {"version": "1.2.3"}}

    def test_existing_metadata_kept(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")
        monkeypatch.setenv("ARIZE_USER_ID", "me")
        meta = _metadata(self._sink(PR), attrs={"metadata": '{"team": "a"}'})
        assert meta["team"] == "a"
        assert meta["coding-harness-tracing"]["user_id"] == "me"
        assert set(meta["coding-harness-tracing"]["links"]) == {"git.pr"}

    def test_broken_links_drop_only_links(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")

        class Broken:
            def to_metadata(self):
                raise RuntimeError("boom")

        class NotJson:
            def to_metadata(self):
                return {"git.pr": [{"value": PR, "n": float("nan")}]}

        for links in (Broken(), NotJson()):
            assert _metadata(links) == {"coding-harness-tracing": {"version": "1.2.3"}}

    def test_each_span_keeps_its_own_links(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")
        first, second = _collect(PR), _collect("https://github.com/o/r/pull/4")
        a = _metadata(first)["coding-harness-tracing"]["links"]["git.pr"]
        b = _metadata(second)["coding-harness-tracing"]["links"]["git.pr"]
        assert [e["number"] for e in a] == [3]
        assert [e["number"] for e in b] == [4]

    def test_query_secret_never_exported(self, monkeypatch):
        monkeypatch.setenv("ARIZE_EXTRACT", "true")
        monkeypatch.setenv("ARIZE_EXTRACTORS", "git,notion,url")
        secret = "zzSECRETzz"
        sink = _collect(f"{PR}?token={secret} https://u:{secret}@example.com/x;s={secret}#{secret}")
        payload = json.dumps(build_span(name="t", kind="TOOL", span_id="aa", trace_id="bb", start_ms=1000, links=sink))
        assert "pull/3" in payload and "example.com/x" in payload
        assert secret not in payload
