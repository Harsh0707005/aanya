"""LLM timeout inspector: stuck → kill, progress → extend, fail closed.

Hermetic — every test mocks at the provider boundary (or injects a fake
provider), never hits the network.
"""

import time

import pytest

from orchestrator.providers.base import Response
from orchestrator.timeout_inspector import (
    InspectionResult,
    TimeoutInspectionContext,
    _parse_verdict,
    inspect_timeout,
    should_extend,
)


def _ctx(**overrides) -> TimeoutInspectionContext:
    base = dict(
        tool_name="cursor_agent",
        timeout_kind="idle",
        elapsed_seconds=320.0,
        configured_timeout_seconds=300.0,
        command_or_prompt="implement the feature",
        idle_seconds=310.0,
        recent_output="editing foo.py\nrunning tests",
        progress_events=["editing foo.py", "running tests"],
        extension_round=0,
    )
    base.update(overrides)
    return TimeoutInspectionContext(**base)


class _FakeProvider:
    def __init__(self, content: str = "", delay: float = 0.0, error: Exception | None = None):
        self.content = content
        self.delay = delay
        self.error = error
        self.calls = 0
        self.last_messages = None
        self.last_system = None

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        self.last_messages = messages
        self.last_system = system
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return Response(content=self.content, model="fake", tool_calls=[], raw={})


def test_parse_stuck_verdict():
    stuck, reason = _parse_verdict("VERDICT: STUCK\nREASON: no output for minutes")
    assert stuck is True
    assert "no output" in reason


def test_parse_progress_verdict():
    stuck, reason = _parse_verdict("VERDICT: PROGRESS\nREASON: still compiling")
    assert stuck is False
    assert "compiling" in reason


def test_parse_unparseable_returns_none():
    stuck, reason = _parse_verdict("maybe it's fine?")
    assert stuck is None
    assert "unparseable" in reason


def test_stuck_decision_returns_stuck_true():
    provider = _FakeProvider("VERDICT: STUCK\nREASON: hung on approval prompt")
    result = inspect_timeout(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert result.stuck is True
    assert result.fallback is False
    assert "hung" in result.reason
    assert provider.calls == 1
    assert provider.last_system  # system prompt was sent
    assert "cursor_agent" in provider.last_messages[0].content


def test_progress_decision_returns_stuck_false():
    provider = _FakeProvider("VERDICT: PROGRESS\nREASON: build still running")
    result = inspect_timeout(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert result.stuck is False
    assert result.fallback is False
    assert "build" in result.reason


def test_provider_failure_fails_closed_as_stuck():
    provider = _FakeProvider(error=RuntimeError("provider down"))
    result = inspect_timeout(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert result.stuck is True
    assert result.fallback is True
    assert "provider down" in result.reason


def test_unparseable_reply_fails_closed_as_stuck():
    provider = _FakeProvider("I am not sure what to say")
    result = inspect_timeout(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert result.stuck is True
    assert result.fallback is True


def test_llm_timeout_fails_closed_without_blocking_forever():
    """A hung provider must not stall the watchdog past llm_timeout_seconds."""
    provider = _FakeProvider(content="VERDICT: PROGRESS\nREASON: x", delay=5.0)
    started = time.monotonic()
    result = inspect_timeout(_ctx(), provider=provider, llm_timeout_seconds=0.4)
    elapsed = time.monotonic() - started
    assert result.stuck is True
    assert result.fallback is True
    assert "timed out" in result.reason
    assert elapsed < 2.0, f"inspector blocked for {elapsed:.1f}s despite 0.4s cap"


def test_should_extend_progress():
    provider = _FakeProvider("VERDICT: PROGRESS\nREASON: still going")
    extend, result = should_extend(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert extend is True
    assert result.stuck is False


def test_should_extend_stuck():
    provider = _FakeProvider("VERDICT: STUCK\nREASON: dead")
    extend, result = should_extend(_ctx(), provider=provider, llm_timeout_seconds=5)
    assert extend is False
    assert result.stuck is True


def test_high_extension_round_still_extends_on_progress():
    """No cap: PROGRESS at round 10 still extends and the LLM is consulted."""
    provider = _FakeProvider("VERDICT: PROGRESS\nREASON: still going")
    extend, result = should_extend(
        _ctx(extension_round=10), provider=provider, llm_timeout_seconds=5
    )
    assert extend is True
    assert result.stuck is False
    assert provider.calls == 1  # inspector always runs; no up-front cap short-circuit


def test_high_extension_round_stops_on_stuck():
    """STUCK at a high round still stops."""
    provider = _FakeProvider("VERDICT: STUCK\nREASON: dead")
    extend, result = should_extend(
        _ctx(extension_round=10), provider=provider, llm_timeout_seconds=5
    )
    assert extend is False
    assert result.stuck is True


def test_load_provider_failure_fails_closed(monkeypatch):
    def boom():
        raise RuntimeError("no API key")

    monkeypatch.setattr("orchestrator.config.load_provider", boom)
    result = inspect_timeout(_ctx(), provider=None, llm_timeout_seconds=5)
    assert result.stuck is True
    assert result.fallback is True
    assert "no API key" in result.reason


def test_prompt_includes_context_fields():
    provider = _FakeProvider("VERDICT: STUCK\nREASON: x")
    inspect_timeout(
        _ctx(
            recent_output="last line of log",
            progress_events=["editing a.py"],
            extra_notes="workspace=/tmp/proj",
        ),
        provider=provider,
        llm_timeout_seconds=5,
    )
    body = provider.last_messages[0].content
    assert "last line of log" in body
    assert "editing a.py" in body
    assert "workspace=/tmp/proj" in body
    assert "implement the feature" in body


def test_inspection_result_dataclass_defaults():
    r = InspectionResult(stuck=True, reason="x")
    assert r.raw == ""
    assert r.fallback is False
