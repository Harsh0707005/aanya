"""A reply that only promises to act ("delivering now. one moment.") with no
tool call used to end the run having done nothing. The loop now nudges the
model to actually act, capped so it can never loop."""

import pytest

from orchestrator import core
from orchestrator.providers.base import Message, Response, ToolCall


class _Provider:
    def __init__(self, scripted):
        self._scripted = list(scripted)
        self.calls = 0

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        item = self._scripted[min(self.calls - 1, len(self._scripted) - 1)]
        if isinstance(item, str):
            return Response(content=item, model="fake", tool_calls=[])
        return Response(content="", model="fake", tool_calls=[
            ToolCall(id=f"c{self.calls}", name="run_shell", arguments={"command": "echo " + item[1]})
        ])


@pytest.fixture
def hermetic(monkeypatch):
    monkeypatch.setattr(core, "_build_tool_list", lambda *a, **k: [])
    monkeypatch.setattr(core, "execute", lambda n, a, cancel_event=None: "ok")
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)
    monkeypatch.setattr(core, "_check_progress", lambda *a, **k: ("progress", ""))


def _run(provider, source="api"):
    return core._run_loop(provider, "Fake", [Message(role="user", content="go")], "system",
                          "improve the report", source, False, None, None, None, set(), set(),
                          [], [], "scratch:t", {})


def test_stall_is_nudged_then_the_model_actually_acts(hermetic):
    # stall, then a real tool call, then the true answer
    p = _Provider(["On it — delivering now. One moment.", ("tool", "work"), "Done, the report is ready."])
    assert _run(p) == "Done, the report is ready."
    assert p.calls == 3  # the stall did NOT end the run


def test_a_persistent_stall_cannot_loop(hermetic):
    # stalls forever: nudged _STALL_LIMIT times, then the stall is accepted
    p = _Provider(["Delivering now. One moment."])
    out = _run(p)
    assert "one moment" in out.lower()
    assert p.calls == core._STALL_LIMIT + 1  # bounded, no infinite loop


def test_a_genuine_short_answer_is_not_nudged(hermetic):
    p = _Provider(["Paris"])
    assert _run(p) == "Paris"
    assert p.calls == 1
