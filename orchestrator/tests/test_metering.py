"""metering: every model call, agent run and speech call is counted and priced."""
import uuid

import pytest

from orchestrator import metering, user_scope
from orchestrator.providers.base import Message, ModelProvider, Response


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("AANYA_METERING", "1")
    with metering._pending_lock:
        metering._pending.clear()
    uid = uuid.uuid4()
    with user_scope.acting_as(uid):
        yield str(uid)
    with metering._pending_lock:
        metering._pending.clear()


def _rows(uid):
    with metering._pending_lock:
        return {k[2:]: dict(zip(metering._FIELDS, v)) for k, v in metering._pending.items() if k[0] == uid}


def test_any_adapter_is_counted_without_asking(on):
    class DeepSeekProvider(ModelProvider):
        def complete(self, messages, tools=None, system=None):
            return Response(content="ok", model="deepseek-v4-flash", usage={"input": 1000, "cache_read": 800, "output": 50})

    DeepSeekProvider().complete([Message(role="user", content="hi")])
    row = _rows(on)[("deepseek", "deepseek-v4-flash", "helper")]
    assert (row["calls"], row["input_tokens"], row["cached_tokens"], row["output_tokens"]) == (1, 200, 800, 50)
    assert row["cost_usd"] == pytest.approx((200 * 0.14 + 800 * 0.0028 + 50 * 0.28) / 1e6)


def test_claude_counts_cached_tokens_beside_input_and_is_priced_as_claude(on):
    class ClaudeProvider(ModelProvider):
        def complete(self, messages, tools=None, system=None):
            return Response(content="ok", model="claude-sonnet-5", usage={"input": 100, "cache_read": 900, "cache_write": 50, "output": 10})

    token = metering.purpose.set("chat")
    try:
        ClaudeProvider().complete([])
    finally:
        metering.purpose.reset(token)
    row = _rows(on)[("claude", "claude-sonnet-5", "chat")]
    assert row["input_tokens"] == 100 and row["cached_tokens"] == 900
    assert row["cost_usd"] == pytest.approx((100 * 3 + 900 * 0.3 + 50 * 3.75 + 10 * 15) / 1e6)


def test_a_failed_call_is_not_counted_and_the_error_still_surfaces(on):
    class OpenAIProvider(ModelProvider):
        def complete(self, messages, tools=None, system=None):
            raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        OpenAIProvider().complete([])
    assert _rows(on) == {}


def test_off_means_nothing_recorded(monkeypatch):
    monkeypatch.setenv("AANYA_METERING", "0")
    metering.record_call("deepseek", "m", {"input": 5})
    metering.record_agent("cursor", "auto", fresh=5)
    with metering._pending_lock:
        assert not metering._pending


def test_prices_pick_the_most_specific_model_and_can_be_overridden(monkeypatch):
    assert metering.price_for("openai", "gpt-5-mini-2026") == (0.25, 0.025, 0.25, 2.00)
    assert metering.price_for("openai", "gpt-5") == (1.25, 0.125, 1.25, 10.00)
    assert metering.price_for("claude", "claude-haiku-5-5")[0] == 1.00
    assert metering.price_for("openai", "something-new") == metering.PRICES["openai"]["*"]
    monkeypatch.setenv("AANYA_PRICES", '{"gpt-5": [9, 9, 9, 9]}')
    assert metering.price_for("openai", "gpt-5") == (9.0, 9.0, 9.0, 9.0)


def test_the_coding_agents_report_their_own_usage(on):
    from orchestrator.tools import claude_code, cursor_agent

    claude_code._meter_run({"duration_ms": 4000, "total_cost_usd": 0.09, "modelUsage": {"claude-sonnet-5-5": {
        "inputTokens": 2, "outputTokens": 4, "cacheReadInputTokens": 12537, "cacheCreationInputTokens": 21097, "costUSD": 0.0857}}},
        "sonnet")
    cursor_agent._meter_run({"duration_ms": 8765, "usage": {"inputTokens": 13593, "outputTokens": 33, "cacheReadTokens": 5632, "cacheWriteTokens": 0}})
    rows = _rows(on)
    cc = rows[("claude_code", "claude-sonnet-5-5", "agent")]
    assert cc["cost_usd"] == pytest.approx(0.0857) and cc["cached_tokens"] == 12537 and cc["seconds"] == 4.0
    cu = rows[("cursor", "auto", "agent")]
    assert (cu["input_tokens"], cu["cached_tokens"], cu["output_tokens"]) == (13593 - 5632, 5632, 33) and cu["cost_usd"] > 0


def test_speech_and_pictures_are_counted_in_their_own_units(on):
    metering.record_speech({"duration": 120.0})
    metering.record_units("grok", "grok-imagine", "image", 2, what="pictures")
    rows = _rows(on)
    assert rows[("openai", "whisper-1", "speech-to-text")]["cost_usd"] == pytest.approx(2 * 0.006)
    assert rows[("grok", "grok-imagine", "pictures")]["cost_usd"] == pytest.approx(0.14)


def test_the_report_adds_up_and_gives_each_person_a_share_of_the_agents(monkeypatch):
    monkeypatch.setenv("AANYA_METERING", "1")
    with metering._pending_lock:
        metering._pending.clear()
    if metering._connect() is None:
        pytest.skip("no database")
    a, b = uuid.uuid4(), uuid.uuid4()
    try:
        with user_scope.acting_as(a):
            metering.record_call("deepseek", "deepseek-v4-flash", {"input": 1_000_000, "output": 0})
            metering.record_agent("cursor", "auto", fresh=3000, output=0)
        with user_scope.acting_as(b):
            metering.record_agent("cursor", "auto", fresh=1000, output=0)
        assert metering.flush() == 3
        report = metering.month_report()
        mine = {u["user_id"]: u for u in report["users"] if u["user_id"] in (str(a), str(b))}
        assert mine[str(a)]["api_cost"] == pytest.approx(0.14) and mine[str(a)]["providers"]["deepseek"]["calls"] == 1
        ours = mine[str(a)]["providers"]["cursor"]["share"] + mine[str(b)]["providers"]["cursor"]["share"]
        assert mine[str(a)]["providers"]["cursor"]["share"] == pytest.approx(3 * mine[str(b)]["providers"]["cursor"]["share"], rel=0.01)
        assert 0 < ours <= 1.0001
        assert report["providers"]["deepseek"]["purposes"]["helper"]["calls"] >= 1
    finally:
        conn = metering._connect()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM usage_spend WHERE user_id IN (%s, %s)", (str(a), str(b)))
        conn.commit()
        conn.close()
