"""Thinking is decided per run: fixed cases by rule, the rest by one small
model call that runs alongside context fetching, with a switch back on when a
run proves harder than it looked."""
from __future__ import annotations

import time

import pytest

from orchestrator import thinking
from orchestrator.providers import hints
from orchestrator.providers.base import Response


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("AANYA_THINKING", raising=False)
    monkeypatch.delenv("DEEPSEEK_THINKING", raising=False)
    yield
    hints.thinking.set(None)


def test_fixed_cases_need_no_model(monkeypatch):
    monkeypatch.setattr(thinking, "ask_small_model", lambda q: 1 / 0)
    assert thinking.Decision("anything", "standard", worker=True).result() == "on"
    assert thinking.Decision("research this in detail", "deep", worker=False).result() == "on"
    assert thinking.Decision("briefly, what is x", "quick", worker=False).result() == "off"
    monkeypatch.setenv("AANYA_THINKING", "off")
    assert thinking.Decision("anything", "deep", worker=True).result() == "off"
    monkeypatch.setenv("AANYA_THINKING", "on")
    assert thinking.Decision("hi", "quick", worker=False).result() == "on"


def test_an_ordinary_message_is_decided_by_the_small_model(monkeypatch):
    monkeypatch.setattr(thinking, "ask_small_model", lambda q: "on" if "debug" in q else "off")
    d = thinking.Decision("debug why login fails", "standard", worker=False)
    assert d.result() == "on" and d.why == "small model"
    assert thinking.Decision("what is a decision tree", "standard", worker=False).result() == "off"


def test_a_slow_or_broken_decision_never_holds_the_run(monkeypatch):
    monkeypatch.setattr(thinking, "_GRACE_S", 0.2)
    monkeypatch.setattr(thinking, "_DECIDE_BY_S", 0.2)
    monkeypatch.setattr(thinking, "ask_small_model", lambda q: time.sleep(2) or "on")
    t = time.monotonic()
    d = thinking.Decision("hello", "standard", worker=False)
    assert d.result() == "off" and "slow" in d.why
    assert time.monotonic() - t < 0.6
    monkeypatch.setattr(thinking, "ask_small_model", lambda q: 1 / 0)
    assert thinking.Decision("hello", "standard", worker=False).result() == "off"


def test_the_decision_overlaps_other_work(monkeypatch):
    monkeypatch.setattr(thinking, "ask_small_model", lambda q: time.sleep(0.3) or "on")
    t = time.monotonic()
    d = thinking.Decision("hello", "standard", worker=False)      # starts now
    time.sleep(0.4)                                                 # "fetching context"
    assert d.result() == "on"
    assert time.monotonic() - t < 0.55                              # no wait added on top


def test_the_small_model_call_is_tiny(monkeypatch):
    seen = {}

    class P:
        def complete(self, messages, tools=None, system=None):
            seen.update(system=system, tools=tools, msg=messages[0].content,
                        thinking=hints.thinking.get(), cap=hints.max_output_tokens.get())
            return Response(content="THINK", model="m", tool_calls=[], raw={})

    from orchestrator import config

    monkeypatch.setattr(config, "provider_for_role", lambda role: P())
    long = "[Attached File: a.txt]\n```\n" + "x" * 5000 + "\n```\nfix the bug in this " + "y" * 3000
    assert thinking.ask_small_model(long) == "on"
    assert len(seen["system"]) < 600 and seen["tools"] is None
    assert len(seen["msg"]) <= 1200 and "xxxx" not in seen["msg"]
    assert seen["thinking"] == "never" and seen["cap"] == 6
    assert hints.thinking.get() is None and hints.max_output_tokens.get() is None     # put back


def test_thinking_comes_back_on_when_a_run_gets_hard():
    hints.thinking.set("off")
    e = thinking.Escalation("off")
    assert e.note(1, False) is False and hints.thinking.get() == "off"
    assert e.note(2, True) is True and hints.thinking.get() == "on"
    assert e.note(3, True) is False                                  # only once
    hints.thinking.set("off")
    e = thinking.Escalation("off")
    assert [e.note(t, False) for t in (1, 2, 3, 4)] == [False, False, False, True]
    assert thinking.Escalation("on").note(9, True) is False          # already thinking


def test_the_adapter_follows_the_hint_unless_pinned(monkeypatch):
    from unittest.mock import patch

    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    with patch("orchestrator.providers.deepseek_provider.OpenAI"):
        from orchestrator.providers.deepseek_provider import DeepSeekProvider

        p = DeepSeekProvider()
        assert "extra_body" not in p._sampling_kwargs()
        hints.thinking.set("off")
        assert p._sampling_kwargs()["extra_body"] == {"thinking": {"type": "disabled"}}
        monkeypatch.setenv("DEEPSEEK_THINKING", "on")
        assert "extra_body" not in p._sampling_kwargs()
        hints.thinking.set("never")                   # the decision call itself
        assert "extra_body" in p._sampling_kwargs()
        hints.thinking.set(None)
        tok = hints.max_output_tokens.set(4)
        assert p._sampling_kwargs()["max_tokens"] == 4
        hints.max_output_tokens.reset(tok)


def test_a_run_sets_the_hint_and_puts_it_back(monkeypatch):
    from orchestrator import core

    monkeypatch.setenv("AANYA_NO_LEARN", "1")
    monkeypatch.setattr(thinking, "ask_small_model", lambda q: "off")
    seen = []

    class P:
        def complete(self, messages, tools=None, system=None):
            seen.append(hints.thinking.get())
            return Response(content="hello", model="m", tool_calls=[], raw={})

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: P())
    assert core.run("hi there, how are you") == "hello"
    assert seen == ["off"]
    assert hints.thinking.get() is None


def test_a_thinking_call_after_fast_tool_steps_is_accepted_by_the_api(monkeypatch):
    """Starting fast and switching thinking on part-way used to be refused:
    the earlier tool-call steps carry no reasoning. They now carry an empty one."""
    from unittest.mock import MagicMock, patch

    from orchestrator.providers.base import Message, ToolCall

    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    with patch("orchestrator.providers.deepseek_provider.OpenAI") as client_cls:
        from orchestrator.providers.deepseek_provider import DeepSeekProvider

        create = client_cls.return_value.chat.completions.create
        create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(content="42", tool_calls=None))], model="m", usage=None)
        p = DeepSeekProvider()
        history = [
            Message(role="user", content="count"),
            Message(role="assistant", content="", tool_calls=[ToolCall(id="c1", name="run_shell", arguments={"command": "ls"})]),
            Message(role="tool", content="3", tool_call_id="c1"),
        ]
        p.complete(history)                                   # thinking (the default)
        sent = create.call_args.kwargs["messages"]
        assert [m.get("reasoning_content") for m in sent if m["role"] == "assistant"] == [""]
        hints.thinking.set("off")
        p.complete(history)                                   # not thinking: nothing added
        sent = create.call_args.kwargs["messages"]
        assert all("reasoning_content" not in m for m in sent)
