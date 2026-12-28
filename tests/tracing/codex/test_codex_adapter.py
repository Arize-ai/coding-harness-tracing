#!/usr/bin/env python3
"""Tests for tracing.codex.hooks.adapter — check_requirements, plus arize-env.sh parsing."""

import pytest

from core import common
from tracing.codex.hooks import adapter

# ---------------------------------------------------------------------------
# arize-env.sh parsing (used to migrate it into settings/codex.json)
# ---------------------------------------------------------------------------


class TestParseEnvLines:
    @pytest.mark.parametrize(
        "text, expected",
        [
            ("TEST_FOO=bar\nTEST_BAZ=qux\n", {"TEST_FOO": "bar", "TEST_BAZ": "qux"}),
            ("export TEST_KEY=val\n", {"TEST_KEY": "val"}),
            ("TEST_DQ=\"quoted\"\nTEST_SQ='single'\n", {"TEST_DQ": "quoted", "TEST_SQ": "single"}),
            ("# a comment\n\nTEST_ONLY=val\n", {"TEST_ONLY": "val"}),
            ("NOEQUALS\n", {}),
            ("", {}),
        ],
    )
    def test_parse(self, text, expected):
        assert common._parse_env_lines(text) == expected


# ---------------------------------------------------------------------------
# check_requirements
# ---------------------------------------------------------------------------


class TestCheckRequirements:

    def test_enabled_returns_true(self, monkeypatch):
        monkeypatch.setenv("ARIZE_TRACE_ENABLED", "true")
        assert adapter.check_requirements() is True

    def test_disabled_returns_false(self, monkeypatch):
        from core import common

        common._codex_env_file().write_text("export ARIZE_TRACE_ENABLED=false\n")
        assert adapter.check_requirements() is False
