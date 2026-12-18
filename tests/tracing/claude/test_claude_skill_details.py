"""Skill spans: skill.name always sent; content gated only on ARIZE_LOG_SKILL_DETAILS."""

import itertools
from unittest import mock

import pytest

from core.common import StateManager
from core.event_model import EventGraph, EventStatus, ToolEvent, TurnEvent
from tracing.claude_code.hooks.handlers import _handle_post_tool_use, _handle_post_tool_use_failure
from tracing.claude_code.hooks.span_renderer import render_event_graph

SKILL = "zq-skill-7731"
SKILL_ARGS = "ZQ_SKILL_ARGS_5521"
SKILL_OUT = "ZQ_SKILL_OUTPUT_9182"
SKILL_ERR = "ZQ_SKILL_ERROR_4410"
BASH_CMD = "echo ZQ_BASH_CMD_3307"
BASH_OUT = "ZQ_BASH_OUTPUT_6618"

MATRIX = list(itertools.product([True, False], repeat=3))


def _set_flags(monkeypatch, skill, content, details):
    monkeypatch.setenv("ARIZE_LOG_PROMPTS", "true")
    monkeypatch.setenv("ARIZE_LOG_SKILL_DETAILS", str(skill).lower())
    monkeypatch.setenv("ARIZE_LOG_TOOL_CONTENT", str(content).lower())
    monkeypatch.setenv("ARIZE_LOG_TOOL_DETAILS", str(details).lower())


def _attrs(span):
    return {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}


def _spans(payload):
    return payload["resourceSpans"][0]["scopeSpans"][0]["spans"]


def _graph(skill_failed=False):
    root = TurnEvent(
        event_id="turn:1",
        session_id="s",
        turn_id="1",
        sequence=0,
        started_at_ms=1000,
        ended_at_ms=5000,
        status=EventStatus.COMPLETED,
    )
    skill = ToolEvent(
        event_id="tool:skill",
        parent_event_id=root.event_id,
        session_id="s",
        turn_id="1",
        sequence=1,
        started_at_ms=1100,
        ended_at_ms=1200,
        status=EventStatus.FAILED if skill_failed else EventStatus.COMPLETED,
        tool_call_id="call-skill",
        tool_name="Skill",
        input={"skill": SKILL, "args": SKILL_ARGS},
        output=None if skill_failed else SKILL_OUT,
        error=SKILL_ERR if skill_failed else None,
    )
    bash = ToolEvent(
        event_id="tool:bash",
        parent_event_id=root.event_id,
        session_id="s",
        turn_id="1",
        sequence=2,
        started_at_ms=1300,
        ended_at_ms=1400,
        status=EventStatus.COMPLETED,
        tool_call_id="call-bash",
        tool_name="Bash",
        input={"command": BASH_CMD},
        output=BASH_OUT,
    )
    return EventGraph([root, skill, bash])


def _render(skill_failed=False):
    ids = iter(f"{i:016x}" for i in range(1, 20))
    spans = _spans(render_event_graph(_graph(skill_failed), trace_id="a" * 32, span_id_factory=lambda: next(ids)))
    by_name = {span["name"]: span for span in spans}
    return by_name["Skill"], by_name["Bash"]


def _assert_bash_unchanged(bash, content, details):
    attrs = _attrs(bash)
    assert "skill.name" not in attrs
    assert (BASH_CMD in attrs["input.value"]) is content
    assert (BASH_OUT in attrs["output.value"]) is content
    assert (attrs["tool.command"] == BASH_CMD) is details


class TestRenderer:
    @pytest.mark.parametrize("skill_on, content, details", MATRIX)
    def test_success_matrix(self, monkeypatch, skill_on, content, details):
        _set_flags(monkeypatch, skill_on, content, details)
        skill, bash = _render()
        attrs = _attrs(skill)

        assert attrs["skill.name"] == SKILL
        assert attrs["tool.name"] == "Skill"
        assert attrs["tool.call.id"] == "call-skill"
        assert (SKILL_ARGS in attrs["input.value"]) is skill_on
        assert (SKILL_OUT in attrs["output.value"]) is skill_on
        if not skill_on:
            assert attrs["input.value"].startswith("<redacted (")
            assert attrs["output.value"].startswith("<redacted (")
        assert "tool.description" not in attrs
        _assert_bash_unchanged(bash, content, details)

    @pytest.mark.parametrize("skill_on, content, details", MATRIX)
    def test_failure_matrix(self, monkeypatch, skill_on, content, details):
        _set_flags(monkeypatch, skill_on, content, details)
        skill, _ = _render(skill_failed=True)
        attrs = _attrs(skill)

        assert attrs["skill.name"] == SKILL
        assert skill["status"]["code"] == 2
        assert (SKILL_ERR in skill["status"].get("message", "")) is skill_on
        assert (SKILL_ERR in attrs["error.message"]) is skill_on


@pytest.fixture
def state(tmp_path):
    sm = StateManager(state_dir=tmp_path, state_file=tmp_path / "state.json", lock_path=tmp_path / ".lock")
    sm.init_state()
    sm.set("session_id", "s")
    sm.set("current_trace_id", "a" * 32)
    sm.set("current_trace_span_id", "b" * 16)
    sm.set("tool_count", "0")
    return sm


@pytest.fixture
def sent(state):
    out = []
    with (
        mock.patch("tracing.claude_code.hooks.handlers.resolve_session", return_value=state),
        mock.patch("tracing.claude_code.hooks.handlers.send_span", side_effect=out.append),
    ):
        yield out


def _skill_payload(**extra):
    return {
        "session_id": "s",
        "tool_name": "Skill",
        "tool_use_id": "call-skill",
        "tool_input": {"skill": SKILL, "args": SKILL_ARGS},
        **extra,
    }


def _bash_payload():
    return {"session_id": "s", "tool_name": "Bash", "tool_use_id": "call-bash", "tool_input": {"command": BASH_CMD}}


class TestFallback:
    """No transcript_path: the hook emits tool spans directly."""

    @pytest.mark.parametrize("skill_on, content, details", MATRIX)
    def test_success_matrix(self, monkeypatch, sent, skill_on, content, details):
        _set_flags(monkeypatch, skill_on, content, details)
        _handle_post_tool_use(_skill_payload(tool_response=SKILL_OUT))
        _handle_post_tool_use({**_bash_payload(), "tool_response": BASH_OUT})

        assert len(sent) == 2
        skill, bash = (_spans(p)[0] for p in sent)
        attrs = _attrs(skill)
        assert attrs["skill.name"] == SKILL
        assert (SKILL_ARGS in attrs["input.value"]) is skill_on
        assert (SKILL_OUT in attrs["output.value"]) is skill_on
        assert (SKILL_ARGS in attrs["tool.description"]) is skill_on
        _assert_bash_unchanged(bash, content, details)

    @pytest.mark.parametrize("skill_on, content, details", MATRIX)
    def test_failure_matrix(self, monkeypatch, sent, skill_on, content, details):
        _set_flags(monkeypatch, skill_on, content, details)
        _handle_post_tool_use_failure(_skill_payload(tool_response="", error=SKILL_ERR))
        _handle_post_tool_use_failure({**_bash_payload(), "tool_response": BASH_OUT, "error": "x"})

        assert len(sent) == 2
        skill, bash = (_spans(p)[0] for p in sent)
        attrs = _attrs(skill)
        assert attrs["skill.name"] == SKILL
        assert attrs["error.type"] == "tool_failure"
        assert (SKILL_ARGS in attrs["input.value"]) is skill_on
        assert (SKILL_ERR in attrs["output.value"]) is skill_on
        assert (SKILL_ERR in attrs["error.message"]) is skill_on
        assert (SKILL_ARGS in attrs["tool.description"]) is skill_on
        _assert_bash_unchanged(bash, content, details)
