"""Per-run tool-disclosure state and budget awareness in core._run_loop.

Both come from one 2026-08-29 incident (a 22-application browser task):
- a tool called with a guessed parameter was refused with the real parameter
  list, but its schema stayed STRIPPED on the next turn, so the model was back
  to guessing from a bare description;
- the worker had no idea a turn cap existed, was killed mid-form at the cap
  four times, and every restart re-derived its state from scratch.
"""

from __future__ import annotations

import pytest

from orchestrator import core, tool_selection
from orchestrator.providers.base import Message, Response, ToolCall


def _tool(name, description):
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": {"x": {"type": "string"}}}}


CATALOGUE = [
    _tool("ledger_sync", "Reconcile ledger entries."),
    _tool("greenhouse_control", "Adjust greenhouse humidity."),
    _tool("kiln_monitor", "Monitor kiln firing schedules."),
    _tool("tide_tables", "Look up tide times for a harbour."),
]


class _Provider:
    """Emits `n_tool_turns` tool calls to `tool_name`, then a final answer.
    Records the tools and system prompt it was handed on each turn."""

    def __init__(self, tool_name, n_tool_turns):
        self.tool_name, self.n = tool_name, n_tool_turns
        self.seen_tools: list[list[dict]] = []
        self.seen_system: list[str] = []
        self.calls = 0

    def complete(self, messages, tools=None, system=None):
        self.seen_tools.append(list(tools or []))
        self.seen_system.append(system or "")
        self.messages = messages
        self.calls += 1
        if self.calls <= self.n:
            return Response(content="", model="fake",
                            tool_calls=[ToolCall(id=f"c{self.calls}", name=self.tool_name, arguments={"x": "1"})])
        return Response(content="done", model="fake", tool_calls=[])


@pytest.fixture
def hermetic(monkeypatch):
    monkeypatch.setattr(core, "all_schemas", lambda: CATALOGUE)
    monkeypatch.setattr(core, "tool_families", lambda: {})
    monkeypatch.setattr(core, "_LIGHTWEIGHT_DISCLOSURE_THRESHOLD", 2)
    # These tests exercise the budgeted list-then-fetch path; the default is
    # now the stable full catalogue (see core._disclosure_mode).
    monkeypatch.setenv("AANYA_TOOL_DISCLOSURE", "lightweight")
    monkeypatch.setattr(tool_selection, "_usage_weights", lambda: {})
    monkeypatch.setattr(core, "load_tools", lambda: None)
    monkeypatch.setattr(core, "execute", lambda name, args, cancel_event=None: "ok")
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)
    monkeypatch.setattr(core, "log_actions", lambda *a, **k: None, raising=False)


def _run(provider, query="what is the tide"):
    return core._run_loop(
        provider, "Fake", [Message(role="user", content=query)], "system", query,
        None, False, None, None, None, set(), set(), [], [], "scratch:test", {},
    )


def test_a_tool_called_this_run_keeps_its_full_schema_afterwards(hermetic):
    provider = _Provider("kiln_monitor", n_tool_turns=1)
    assert _run(provider) == "done"
    first = {t["name"]: t for t in provider.seen_tools[0]}
    second = {t["name"]: t for t in provider.seen_tools[1]}
    # Turn 1: the query is about tides, so kiln_monitor is stripped.
    assert not first["kiln_monitor"]["parameters"]["properties"]
    # Turn 2: it was called, so its schema is now present — no re-guessing.
    assert second["kiln_monitor"]["parameters"]["properties"]


def test_budget_milestones_are_appended_notes_not_system_rewrites(hermetic, monkeypatch):
    """The budget counter used to be rewritten into the system prompt every
    turn, which invalidated the provider's prompt cache on every call. It is
    now an occasional user-role note: the system text must stay identical
    across turns, and the note appears at the warning fraction."""
    monkeypatch.setattr(core, "MAX_TOOL_TURNS", 5)
    provider = _Provider("tide_tables", n_tool_turns=4)
    assert _run(provider) == "done"
    assert len(provider.seen_system) == 5
    assert len(set(provider.seen_system)) == 1, "system prompt must not change between turns"
    assert "Tool-call budget" not in provider.seen_system[0]
    notes = [m.content for m in provider.messages if m.role == "user" and "Tool-call budget check" in m.content]
    assert any("4 of 5 turns used" in n and "near the cap" in n for n in notes)
    assert not any("1 of 5" in n for n in notes)


def test_budget_note_does_not_disturb_the_rest_of_the_system_prompt(hermetic):
    provider = _Provider("tide_tables", n_tool_turns=0)
    _run(provider)
    assert provider.seen_system[0].startswith("system")
