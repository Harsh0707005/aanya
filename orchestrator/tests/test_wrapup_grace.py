"""After a STUCK verdict the run gets _WRAPUP_TURNS more tool calls to commit a
best-supported answer, then stops; the reported budget stays the pre-grace one."""

from __future__ import annotations

import pytest

from orchestrator import core
from orchestrator.providers.base import Response, ToolCall


class _Forever:
    """Always makes a (varying) tool call; optionally answers once it sees the wrap-up message."""
    def __init__(self, answer_in_wrapup=False):
        self.turn = 0; self.answer_in_wrapup = answer_in_wrapup; self.saw_wrapup = False
    def complete(self, messages, tools=None, system=None):
        self.turn += 1
        if any(m.role == "user" and "WRAP-UP ONLY" in (m.content or "") for m in messages):
            self.saw_wrapup = True
            if self.answer_in_wrapup:
                return Response(content="best guess: 42", model="fake", tool_calls=[])
        return Response(content="", model="fake", tool_calls=[ToolCall(id=f"c{self.turn}", name="run_shell",
                        arguments={"command": f"echo turn-{self.turn}"})])


@pytest.fixture
def hermetic(monkeypatch):
    monkeypatch.setattr(core, "MAX_TOOL_TURNS", 3)
    monkeypatch.setattr(core, "log_exchange", lambda **k: None)
    monkeypatch.setattr(core, "_assess_budget", lambda *a, **k: (False, "VERDICT: STUCK\nREASON: looping"))
    monkeypatch.setattr(core.retrieval, "relevant_memories", lambda *a, **k: "")
    monkeypatch.setenv("AANYA_NO_LEARN", "1")


def test_stuck_gets_wrapup_turns_then_fails_with_the_original_budget(hermetic, monkeypatch):
    prov = _Forever()
    monkeypatch.setattr(core, "load_provider", lambda *a, **k: prov)
    with pytest.raises(RuntimeError) as e:
        core.run("do the thing")
    msg = str(e.value)
    assert "ran out of tool calls after 3 turns" in msg and "wrap-up" in msg
    assert prov.saw_wrapup
    assert prov.turn == 3 + core._WRAPUP_TURNS   # the budget, then exactly the grace turns


def test_an_answer_committed_during_wrapup_succeeds(hermetic, monkeypatch):
    prov = _Forever(answer_in_wrapup=True)
    monkeypatch.setattr(core, "load_provider", lambda *a, **k: prov)
    assert core.run("do the thing") == "best guess: 42"
    assert prov.saw_wrapup
