"""AANYA_TURN_BUDGET_CHECK: the 60-turn cap + stuck inspector is OFF by
default and a run keeps going until the model answers; setting it on
restores the cap, the inspector and the per-turn budget note."""
import pytest
from orchestrator import core
from orchestrator.providers.base import Response, ToolCall


class _Provider:
    """Makes n tool calls (varying args so the loop breaker stays quiet), then answers."""
    def __init__(self, n):
        self.n = n; self.turn = 0; self.seen_system = []
    def complete(self, messages, tools=None, system=None):
        self.turn += 1; self.seen_system.append(system or "")
        if self.turn <= self.n:
            return Response(content="", model="fake", tool_calls=[ToolCall(id=f"c{self.turn}", name="run_shell",
                            arguments={"command": f"echo turn-{self.turn}"})])
        return Response(content="done", model="fake", tool_calls=[])


@pytest.fixture
def hermetic(monkeypatch):
    monkeypatch.setattr(core, "MAX_TOOL_TURNS", 3)
    monkeypatch.setattr(core, "log_exchange", lambda **k: None)
    monkeypatch.setattr(core.retrieval, "relevant_memories", lambda *a, **k: "")
    monkeypatch.setattr(core.history, "recent_turns", lambda *a, **k: [])
    monkeypatch.setattr(core, "execute", lambda name, args, **k: f"ok {args.get('command','')}")
    monkeypatch.setattr(core, "load_tools", lambda: None)
    monkeypatch.delenv("AANYA_TURN_BUDGET_CHECK", raising=False)


def test_default_is_off_and_the_run_keeps_going_past_the_cap(hermetic, monkeypatch):
    calls = []
    monkeypatch.setattr(core, "_assess_budget", lambda *a, **k: calls.append(1) or (False, "STUCK"))
    p = _Provider(n=8)  # far past MAX_TOOL_TURNS=3
    monkeypatch.setattr(core, "load_provider", lambda *a, **k: p)
    assert core.run("do the thing") == "done"
    assert p.turn == 9, "should have run all 8 tool turns plus the answer, uncapped"
    assert calls == [], "the stuck inspector must never be consulted when the check is off"
    assert not any("Tool-call budget for this run" in s for s in p.seen_system)


@pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
def test_falsy_values_keep_it_off(hermetic, monkeypatch, value):
    monkeypatch.setenv("AANYA_TURN_BUDGET_CHECK", value)
    assert core._turn_budget_enabled() is False


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_truthy_values_turn_it_on(hermetic, monkeypatch, value):
    monkeypatch.setenv("AANYA_TURN_BUDGET_CHECK", value)
    assert core._turn_budget_enabled() is True


def test_enabled_restores_the_cap_inspector_and_note(hermetic, monkeypatch):
    monkeypatch.setenv("AANYA_TURN_BUDGET_CHECK", "1")
    calls = []
    monkeypatch.setattr(core, "_assess_budget", lambda *a, **k: calls.append(1) or (False, "VERDICT: STUCK\nREASON: t"))
    p = _Provider(n=8)
    monkeypatch.setattr(core, "load_provider", lambda *a, **k: p)
    with pytest.raises(RuntimeError, match="ran out of tool calls after 3 turns"):
        core.run("do the thing")
    assert calls == [1], "inspector consulted exactly once at the cap"
    assert p.turn == 3
    assert "Tool-call budget for this run: 1 of 3 turns used." in p.seen_system[0]
