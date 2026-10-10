"""The request layout is tuned for provider prompt caching: everything that
changes per turn or per request comes AFTER everything that does not.

- the system prompt and the tool list are byte-identical across the turns of
  a run (no clock, no budget counter, no scratchpad rewritten into them);
- per-request context (date/time, memories, site maps …) travels inside the
  current user message, fenced off from the user's own words;
- the budget counter is an occasional APPENDED note, never a rewrite;
- task_note returns the full pad instead of relying on a per-turn re-render;
- the Claude adapter places cache breakpoints on tools, system and the last
  message, and every adapter reports normalized token usage.
"""
import json
import types

import pytest

from orchestrator import core
from orchestrator.providers.base import Message, Response, ToolCall


class _Provider:
    def __init__(self, n_tool_turns):
        self.n = n_tool_turns
        self.calls = 0
        self.seen_system = []
        self.seen_tools = []
        self.seen_messages = []

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        self.seen_system.append(system)
        self.seen_tools.append(json.dumps(tools, sort_keys=True))
        self.seen_messages.append([(m.role, m.content) for m in messages])
        if self.calls <= self.n:
            return Response(content="", model="fake",
                            tool_calls=[ToolCall(id=f"c{self.calls}", name="echo_tool",
                                                 arguments={"text": f"t{self.calls}"})],
                            usage={"input": 1000, "output": 10, "cache_read": 900 if self.calls > 1 else 0})
        return Response(content="done", model="fake", tool_calls=[], usage={"input": 1000, "output": 5, "cache_read": 950})


CATALOGUE = [
    {"name": "echo_tool", "description": "echo", "parameters": {"type": "object", "properties": {"text": {"type": "string"}}}},
    {"name": "other_tool", "description": "other", "parameters": {"type": "object", "properties": {"y": {"type": "string"}}}},
]


@pytest.fixture
def hermetic(monkeypatch):
    monkeypatch.setattr(core, "all_schemas", lambda: CATALOGUE)
    monkeypatch.setattr(core, "tool_families", lambda: {})
    monkeypatch.setattr(core, "load_tools", lambda: None)
    monkeypatch.setattr(core, "execute", lambda name, args, cancel_event=None: "ok")
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "merge_exchange_trace", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)
    monkeypatch.delenv("AANYA_TOOL_DISCLOSURE", raising=False)


def _run(provider, query="hello", system="SYSTEM"):
    return core._run_loop(
        provider, "Fake", [Message(role="user", content=query)], system, query,
        None, False, None, None, None, set(), set(), [], [], "scratch:test", {},
    )


def test_system_and_tools_are_identical_across_every_turn(hermetic):
    provider = _Provider(n_tool_turns=4)
    assert _run(provider) == "done"
    assert provider.calls == 5
    assert len(set(provider.seen_system)) == 1
    assert len(set(provider.seen_tools)) == 1
    assert provider.seen_system[0] == "SYSTEM"


def test_messages_are_append_only_across_turns(hermetic):
    provider = _Provider(n_tool_turns=3)
    _run(provider)
    for earlier, later in zip(provider.seen_messages, provider.seen_messages[1:]):
        assert later[:len(earlier)] == earlier, "an earlier message was rewritten between turns"


def test_full_disclosure_is_the_default_and_sends_every_schema(hermetic, monkeypatch):
    monkeypatch.setattr(core, "_LIGHTWEIGHT_DISCLOSURE_THRESHOLD", 0)
    assert core._disclosure_mode() == "full"
    tools = core._build_tool_list(set(), set(), "anything")
    assert [t["name"] for t in tools] == ["echo_tool", "other_tool"]
    assert all(t["parameters"]["properties"] for t in tools)
    monkeypatch.setenv("AANYA_TOOL_DISCLOSURE", "lightweight")
    assert core._disclosure_mode() == "lightweight"


def test_tool_list_is_reused_unless_the_registry_changes(hermetic, monkeypatch):
    built = []
    real = core._build_tool_list
    monkeypatch.setattr(core, "_build_tool_list", lambda *a, **k: built.append(1) or real(*a, **k))
    provider = _Provider(n_tool_turns=3)
    _run(provider)
    assert len(built) == 1, "tool list must be built once per run when nothing changed"


def test_budget_milestones_fire_at_half_and_near_the_cap_only():
    sent = set()
    fired = {t: core._budget_milestone(t, 20, sent) for t in range(1, 21)}
    turns = [t for t, n in fired.items() if n]
    assert turns == [10, 16]  # half, then the 80% crossing
    assert "near the cap" in fired[16]
    assert "near the cap" not in fired[10]
    # An extension re-arms the milestones for the new budget.
    assert core._budget_milestone(36, 45, sent) is not None


def test_request_context_lives_in_the_user_message_not_the_system(hermetic, monkeypatch):
    captured = {}

    class P:
        def complete(self, messages, tools=None, system=None):
            captured["system"] = system
            captured["messages"] = messages
            return Response(content="ok", model="fake", tool_calls=[])

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: P())
    monkeypatch.setattr(core, "detect_provider_override", lambda q: None)
    monkeypatch.setattr(core, "_gather_preflight", lambda *a, **k: (
        [], "MEMORY-LINE", "", "", "", "WORK-LINE", "", "", "", ""))
    # Fully hermetic: no exchange row, no learning post-steps. (An earlier
    # version logged a real exchange here, which broke the state-sync
    # watermark tests that run later in the same suite.)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "merge_exchange_trace", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)
    monkeypatch.setattr(core, "_looks_like_a_big_task", lambda *a, **k: False)
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    assert core.run("what is 2+2") == "ok"
    system = captured["system"]
    assert "Current date and time:" not in system
    assert "MEMORY-LINE" not in system and "WORK-LINE" not in system
    last = captured["messages"][-1]
    assert last.role == "user"
    assert "Current date and time:" in last.content
    assert "MEMORY-LINE" in last.content and "WORK-LINE" in last.content
    assert last.content.rstrip().endswith("what is 2+2")
    assert core._CONTEXT_OPEN in last.content and core._CONTEXT_CLOSE in last.content


def test_task_note_returns_the_full_pad():
    from orchestrator.memory import scratchpad
    from orchestrator.tools.task_note import _task_note
    scratchpad.set_current("scratch:cache-test")
    try:
        _task_note("approach A failed")
        out = _task_note("value X = 42")
        assert "approach A failed" in out and "value X = 42" in out
        assert "2 working note(s)" in out
    finally:
        scratchpad.clear("scratch:cache-test")
        scratchpad.set_current(None)


def test_claude_adapter_sets_cache_breakpoints_and_reports_usage(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    from orchestrator.providers import claude_provider as cp

    seen = {}

    class _Stream:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get_final_message(self):
            return types.SimpleNamespace(
                content=[types.SimpleNamespace(type="text", text="hi")],
                stop_reason="end_turn", model="claude-x",
                usage=types.SimpleNamespace(input_tokens=100, output_tokens=5,
                                            cache_read_input_tokens=80, cache_creation_input_tokens=20),
                model_dump=lambda: {},
            )

    class _Messages:
        def stream(self, **kw):
            seen.update(kw)
            return _Stream()

    prov = cp.ClaudeProvider.__new__(cp.ClaudeProvider)
    prov._client = types.SimpleNamespace(messages=_Messages())
    prov._model = "claude-x"
    prov._max_tokens = 100
    msgs = [Message(role="user", content="q"),
            Message(role="assistant", content="", tool_calls=[ToolCall(id="t1", name="echo_tool", arguments={})]),
            Message(role="tool", content="r", tool_call_id="t1")]
    resp = prov.complete(msgs, tools=CATALOGUE, system="SYS")
    assert seen["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in seen["tools"][0]
    assert seen["system"] == [{"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}]
    assert seen["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert resp.usage == {"input": 100, "output": 5, "cache_read": 80, "cache_write": 20}


def test_openai_shaped_usage_reads_both_openai_and_deepseek_fields():
    from orchestrator.providers.openai_provider import usage_from_openai
    ds = types.SimpleNamespace(usage=types.SimpleNamespace(model_dump=lambda: {
        "prompt_tokens": 500, "completion_tokens": 20,
        "prompt_cache_hit_tokens": 448, "prompt_cache_miss_tokens": 52}))
    assert usage_from_openai(ds) == {"input": 500, "output": 20, "cache_read": 448}
    oa = types.SimpleNamespace(usage=types.SimpleNamespace(model_dump=lambda: {
        "prompt_tokens": 500, "completion_tokens": 20,
        "prompt_tokens_details": {"cached_tokens": 256}}))
    assert usage_from_openai(oa) == {"input": 500, "output": 20, "cache_read": 256}
    assert usage_from_openai(types.SimpleNamespace(usage=None)) == {}


def test_usage_summary_is_tallied_per_run(hermetic):
    provider = _Provider(n_tool_turns=2)
    totals = {}
    for r in ([Response("", "m", usage={"input": 10, "output": 1, "cache_read": 0}),
               Response("", "m", usage={"input": 10, "output": 1, "cache_read": 9})]):
        core._tally_usage(totals, r)
    assert totals == {"input": 20, "output": 2, "cache_read": 9, "calls": 2}
    assert "45% from cache" in core._usage_summary(totals)


def _ex(i):
    return {"id": i, "query": f"q{i}", "response": f"r{i}", "actions": None, "source": None}


def test_replay_window_is_anchored_and_only_trims_at_the_high_water_mark():
    from orchestrator.memory import history
    history.reset_windows()
    keep = 6
    # Run 1: 6 exchanges exist → all replayed, anchored at id 1.
    first = history._stable_window("k", [_ex(i) for i in range(1, 7)], keep)
    assert [e["id"] for e in first] == [1, 2, 3, 4, 5, 6]
    # Runs 2..7: new exchanges only APPEND; the first replayed id stays 1, so
    # the prompt prefix is unchanged between runs.
    for n in range(7, 13):
        w = history._stable_window("k", [_ex(i) for i in range(1, n + 1)], keep)
        assert w[0]["id"] == 1 and w[-1]["id"] == n
    # Crossing the high-water mark (2x keep) trims back to `keep` and re-anchors.
    w = history._stable_window("k", [_ex(i) for i in range(1, 14)], keep)
    assert [e["id"] for e in w] == [8, 9, 10, 11, 12, 13]
    # The fetch itself is bounded (newest 2*keep): once the anchor falls out of
    # what was fetched, the window re-anchors rather than replaying nothing.
    history.reset_windows()
    history._stable_window("k", [_ex(i) for i in range(1, 7)], keep)
    w = history._stable_window("k", [_ex(i) for i in range(10, 22)], keep)
    assert [e["id"] for e in w] == [16, 17, 18, 19, 20, 21]


def test_replay_window_without_ids_is_the_plain_tail():
    from orchestrator.memory import history
    rows = [{"query": f"q{i}", "response": "", "actions": None, "source": None} for i in range(10)]
    assert history._stable_window("k2", rows, 6) == rows[-6:]
