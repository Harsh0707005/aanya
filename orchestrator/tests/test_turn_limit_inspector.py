"""LLM turn-limit inspector: stuck → halt, progress → extend, fail closed.

Hermetic — every test mocks at the provider boundary (or injects a fake
provider), never hits the network. Mirrors test_timeout_inspector.py.
"""

import time

import pytest

from orchestrator.providers.base import Response
from orchestrator.turn_limit_inspector import (
    TurnLimitInspectionContext,
    TurnLimitInspectionResult,
    _parse_verdict,
    inspect_turn_limit,
    should_extend_turns,
)


def _ctx(**overrides) -> TurnLimitInspectionContext:
    base = dict(
        goal="provision the gaming server and install the GPU driver",
        turns_used=60,
        turn_budget=60,
        extension_round=0,
        action_history=[
            {
                "tool_name": "aws_integration",
                "status": "ok",
                "args_preview": "action=ec2_create_instance",
                "result_preview": "instance i-abc launched",
                "duration_ms": 1200,
            },
            {
                "tool_name": "aws_integration",
                "status": "ok",
                "args_preview": "action=ssm_run_command",
                "result_preview": "driver install started",
                "duration_ms": 4000,
            },
        ],
        extra_notes="source=task:t1:setup",
    )
    base.update(overrides)
    return TurnLimitInspectionContext(**base)


class _FakeProvider:
    def __init__(self, content: str = "", delay: float = 0.0, error: Exception | None = None):
        self.content = content
        self.delay = delay
        self.error = error
        self.calls = 0
        self.last_messages = None
        self.last_system = None
        self.last_tools = "UNSET"

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        self.last_messages = messages
        self.last_system = system
        self.last_tools = tools
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return Response(content=self.content, model="fake", tool_calls=[], raw={})


def test_parse_stuck_verdict():
    stuck, reason, done, remaining = _parse_verdict(
        "VERDICT: STUCK\nREASON: repeating the same failed call\n"
        "DONE: nothing useful\nREMAINING: find another approach"
    )
    assert stuck is True
    assert "repeating" in reason
    assert done == "nothing useful"
    assert "another approach" in remaining


def test_parse_progress_verdict():
    stuck, reason, done, remaining = _parse_verdict(
        "VERDICT: PROGRESS\nREASON: driver install underway\n"
        "DONE: instance up, driver installing\nREMAINING: verify + reboot"
    )
    assert stuck is False
    assert "driver" in reason
    assert "instance up" in done
    assert "verify" in remaining


def test_parse_legacy_continue_stop_synonyms():
    """Older inline assessor used CONTINUE/STOP — still accepted."""
    stuck, *_ = _parse_verdict("VERDICT: CONTINUE\nREASON: almost done\nDONE: x\nREMAINING: y")
    assert stuck is False
    stuck, *_ = _parse_verdict("VERDICT: STOP\nREASON: thrashing\nDONE: x\nREMAINING: y")
    assert stuck is True


def test_parse_unparseable_returns_none():
    stuck, reason, _, _ = _parse_verdict("maybe it's fine?")
    assert stuck is None
    assert "unparseable" in reason


def test_stuck_decision_halts():
    provider = _FakeProvider(
        "VERDICT: STUCK\nREASON: looping on the same error\n"
        "DONE: launched instance\nREMAINING: blocked on auth"
    )
    result = inspect_turn_limit(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert result.stuck is True
    assert result.fallback is False
    assert "looping" in result.reason
    assert "launched instance" in result.done
    assert provider.calls == 1
    assert provider.last_tools is None  # never spend budget deciding on budget
    assert provider.last_system  # system prompt was sent
    body = provider.last_messages[0].content
    assert "gaming server" in body
    assert "aws_integration" in body


def test_progress_decision_grants_extension():
    provider = _FakeProvider(
        "VERDICT: PROGRESS\nREASON: install still running\n"
        "DONE: driver downloading\nREMAINING: finish install"
    )
    extend, result = should_extend_turns(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert extend is True
    assert result.stuck is False
    assert "install" in result.reason


def test_provider_failure_fails_closed_as_stuck():
    provider = _FakeProvider(error=RuntimeError("provider down"))
    result = inspect_turn_limit(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert result.stuck is True
    assert result.fallback is True
    assert "provider down" in result.reason


def test_unparseable_reply_fails_closed_as_stuck():
    provider = _FakeProvider("I am not sure what to say")
    result = inspect_turn_limit(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert result.stuck is True
    assert result.fallback is True


def test_llm_timeout_fails_closed_without_blocking_forever():
    """A hung provider must not stall the agent loop past llm_timeout_seconds."""
    provider = _FakeProvider(content="VERDICT: PROGRESS\nREASON: x", delay=5.0)
    started = time.monotonic()
    result = inspect_turn_limit(_ctx(), provider=provider, llm_timeout_seconds=0.4)
    elapsed = time.monotonic() - started
    assert result.stuck is True
    assert result.fallback is True
    assert "timed out" in result.reason
    assert elapsed < 2.0, f"inspector blocked for {elapsed:.1f}s despite 0.4s cap"


def test_high_extension_round_still_extends_on_progress():
    """No cap: PROGRESS at round 10 still extends."""
    provider = _FakeProvider(
        "VERDICT: PROGRESS\nREASON: still going\nDONE: a lot\nREMAINING: a bit"
    )
    extend, result = should_extend_turns(
        _ctx(extension_round=10), provider=provider, llm_timeout_seconds=5
    )
    assert extend is True
    assert result.stuck is False
    assert provider.calls == 1


def test_high_extension_round_stops_on_stuck():
    """STUCK at a high round still stops — the stuck-check is the guard."""
    provider = _FakeProvider(
        "VERDICT: STUCK\nREASON: looping\nDONE: x\nREMAINING: y"
    )
    extend, result = should_extend_turns(
        _ctx(extension_round=10), provider=provider, llm_timeout_seconds=5
    )
    assert extend is False
    assert result.stuck is True


def test_report_includes_done_and_remaining():
    r = TurnLimitInspectionResult(
        stuck=True,
        reason="thrashing",
        done="installed the driver",
        remaining="verify it",
    )
    report = r.report()
    assert "STUCK" in report
    assert "installed the driver" in report
    assert "verify it" in report


def test_load_provider_failure_fails_closed(monkeypatch):
    def boom():
        raise RuntimeError("no API key")

    monkeypatch.setattr("orchestrator.config.load_provider", boom)
    result = inspect_turn_limit(_ctx(), provider=None, llm_timeout_seconds=5)
    assert result.stuck is True
    assert result.fallback is True
    assert "no API key" in result.reason


def test_prompt_includes_goal_history_and_outputs():
    provider = _FakeProvider("VERDICT: STUCK\nREASON: x\nDONE: y\nREMAINING: z")
    inspect_turn_limit(
        _ctx(
            action_history=[
                {
                    "tool_name": "run_shell",
                    "status": "error",
                    "args_preview": "command=curl …",
                    "result_preview": "connection refused",
                    "duration_ms": 50,
                }
            ],
            extra_notes="source=task:t9",
        ),
        provider=provider,
        llm_timeout_seconds=5,
    )
    body = provider.last_messages[0].content
    assert "gaming server" in body
    assert "run_shell" in body
    assert "connection refused" in body
    assert "source=task:t9" in body
