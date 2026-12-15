"""A run has no tool-call budget: it works until it has an answer.

What stops a run instead: the loop breaker, cancellation, empty replies, and
a periodic progress check. A stuck verdict is shown to aanya, who decides
whether to change approach or stop; only a second stuck verdict in a row ends
the run. Long runs clear their older tool output so the context stays bounded.
"""

import pytest

from orchestrator import core
from orchestrator.providers.base import Message, Response, ToolCall


def _word(n: int) -> str:
    """A distinct letters-only token per call, so a genuine long run's tool
    results are substantively new each time (a real worker inspects/changes
    different things) — not a counter that collapses to one fingerprint and
    would (correctly) read as churn to the info-gain circuit breaker."""
    s, n = "", n + 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(97 + r) + s
    return s


class _Worker:
    """Makes `n` distinct tool calls, then answers. Records what it saw."""

    def __init__(self, n, answer="all done"):
        self.n, self.answer, self.calls = n, answer, 0
        self.seen = []

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        self.seen.append((system, list(messages)))
        if self.calls > self.n:
            return Response(content=self.answer, model="fake", tool_calls=[])
        return Response(content="", model="fake", tool_calls=[
            ToolCall(id=f"c{self.calls}", name="run_shell",
                     arguments={"command": f"inspect the {_word(self.calls)} component"})
        ])


@pytest.fixture
def hermetic(monkeypatch):
    monkeypatch.setattr(core, "_build_tool_list", lambda *a, **k: [])
    monkeypatch.setattr(core, "execute", lambda n, a, cancel_event=None: f"ran {a.get('command')}")
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)


def _run(provider, source="task:t1:x"):
    return core._run_loop(provider, "Fake", [Message(role="user", content="go")], "system", "go",
                          source, False, None, None, None, set(), set(), [], [], "scratch:t", {})


def test_a_long_run_is_not_cut_off(hermetic, monkeypatch):
    monkeypatch.setattr(core._LookupNudge, "due", lambda self: False)   # its one extra turn is tested elsewhere
    checks = []
    monkeypatch.setattr(core, "_check_progress", lambda *a, **k: checks.append(k["turns_used"]) or ("progress", ""))
    provider = _Worker(150)
    assert _run(provider) == "all done"
    assert provider.calls == 151
    assert checks == [40, 80, 120]


def test_nothing_mentions_a_budget(hermetic, monkeypatch):
    monkeypatch.setattr(core, "_check_progress", lambda *a, **k: ("progress", ""))
    provider = _Worker(45)
    _run(provider)
    system, messages = provider.seen[-1]
    text = system + "\n".join(m.content or "" for m in messages)
    assert "budget" not in text.lower() and "near the cap" not in text


def test_a_stuck_verdict_lets_aanya_decide(hermetic, monkeypatch):
    monkeypatch.setattr(core, "_PROGRESS_CHECK_EVERY", 3)
    monkeypatch.setattr(core, "_check_progress",
                        lambda *a, **k: ("stuck", "VERDICT: STUCK\nREASON: same page reloaded"))
    provider = _Worker(3, answer="blocked: the portal needs an emailed code")
    assert _run(provider) == "blocked: the portal needs an emailed code"
    note = provider.seen[3][1][-1]
    assert note.role == "user"
    assert "same page reloaded" in note.content and "You decide" in note.content


def test_two_stuck_verdicts_in_a_row_stop_the_run(hermetic, monkeypatch):
    monkeypatch.setattr(core, "_PROGRESS_CHECK_EVERY", 3)
    monkeypatch.setattr(core, "_check_progress", lambda *a, **k: (
        "stuck", "VERDICT: STUCK\nREASON: no change\nDONE: joined\nREMAINING: notebook"))
    with pytest.raises(RuntimeError) as e:
        _run(_Worker(100))
    msg = str(e.value)
    assert "no progress" in msg and "DONE: joined" in msg and "REMAINING: notebook" in msg


def test_progress_between_stuck_verdicts_resets_the_count(hermetic, monkeypatch):
    monkeypatch.setattr(core, "_PROGRESS_CHECK_EVERY", 3)
    verdicts = iter(["stuck", "progress", "stuck", "progress", "progress"])
    monkeypatch.setattr(core, "_check_progress", lambda *a, **k: (next(verdicts), "VERDICT"))
    assert _run(_Worker(15)) == "all done"


def test_an_inspector_failure_does_not_stop_the_run(hermetic, monkeypatch):
    monkeypatch.setattr(core, "_PROGRESS_CHECK_EVERY", 3)
    monkeypatch.setattr(core, "_check_progress", lambda *a, **k: ("unknown", "inspector timed out"))
    assert _run(_Worker(20)) == "all done"


def test_check_progress_maps_an_inspector_fallback_to_unknown(monkeypatch):
    class Boom:
        def complete(self, *a, **k):
            raise RuntimeError("provider down")

    verdict, _ = core._check_progress(Boom(), goal="g", turns_used=40, action_history=[])
    assert verdict == "unknown"


def test_old_tool_output_is_cleared_when_the_context_is_large(monkeypatch):
    monkeypatch.setattr(core, "_CONTEXT_COMPACT_AT_TOKENS", 1000)
    monkeypatch.setattr(core, "_KEEP_RECENT_TOOL_RESULTS", 2)
    big = "x" * 800
    messages = [Message(role="user", content=big)]  # the request: protected
    for i in range(6):
        messages.append(Message(role="assistant", content="", tool_calls=[
            ToolCall(id=f"c{i}", name="run_shell", arguments={})]))
        messages.append(Message(role="tool", content=big, tool_call_id=f"c{i}"))
    cleared = core._compact_context(messages, protect_from=1)
    assert cleared > 0
    tools = [m for m in messages if m.role == "tool"]
    assert tools[-1].content == big and tools[-2].content == big
    assert tools[0].content == core._CLEARED_TOOL_RESULT
    assert messages[0].content == big
    assert all(m.tool_call_id for m in tools)


def test_a_small_context_is_left_alone():
    messages = [Message(role="user", content="go"), Message(role="tool", content="short", tool_call_id="c1")]
    assert core._compact_context(messages, protect_from=1) == 0
    assert messages[1].content == "short"
