"""Effort follows the request: quick/standard/deep from the user's own words,
reminders when an un-asked-for run keeps calling tools, and Claude Code's
model chosen per task."""

from types import SimpleNamespace

import pytest

from orchestrator import effort
from orchestrator.tools import claude_code


@pytest.mark.parametrize("query,level", [
    ("what is the status?", "standard"),
    ("is everything ok", "standard"),
    ("how many files are on my desktop", "standard"),
    ("deep learning basics", "standard"),
    ("analyze this meeting recording", "standard"),
    ("research amperity in detail", "deep"),
    ("find all info on this person", "deep"),
    ("check everything on the server", "deep"),
    ("double-check the deploy", "deep"),
    ("quickly tell me the time", "quick"),
    ("give me a short answer: is it done", "quick"),
    ("Depth: quick\nresearch everything about X", "quick"),
    ("Depth: deep\nfix the typo", "deep"),
])
def test_assess(query, level):
    assert effort.assess(query) == level


def test_guidance_per_level():
    assert "QUICK" in effort.guidance("quick")
    assert "STANDARD" in effort.guidance("standard") and "OFFER" not in effort.guidance("deep")
    assert "DEEP" in effort.guidance("deep")
    assert effort.guidance("bogus") == effort.guidance("standard")


def _call(name="run_shell"):
    return SimpleNamespace(name=name, arguments={})


def test_watch_nudges_standard_foreground_twice_then_stops():
    w = effort.EffortWatch("standard", worker=False)
    notes = []
    for _ in range(30):
        w.note(_call())
        n = w.take()
        if n:
            notes.append((w.calls, n))
    assert [c for c, _ in notes] == [6, 14]
    assert "answer now" in notes[0][1]


def test_watch_never_nudges_deep_and_skips_bookkeeping():
    w = effort.EffortWatch("deep", worker=False)
    for _ in range(50):
        w.note(_call())
    assert w.take() is None
    w = effort.EffortWatch("quick", worker=False)
    for _ in range(10):
        w.note(_call("task_note"))
    assert w.take() is None and w.calls == 0


def test_workers_get_more_room():
    w = effort.EffortWatch("standard", worker=True)
    for _ in range(19):
        w.note(_call())
    assert w.take() is None
    w.note(_call())
    assert w.take()


def test_core_puts_effort_line_in_request_and_nudges(monkeypatch):
    """A real core.run with a fake provider: the request carries the level, and
    a standard run that keeps calling tools gets the reminder appended."""
    from orchestrator import core
    from orchestrator.providers.base import Response, ToolCall

    seen = []

    class Fake:
        def complete(self, messages, tools=None, system=None):
            seen.append([m.content for m in messages])
            n = len(seen)
            if n <= 7:
                return Response(content="", model="fake", tool_calls=[ToolCall(id=f"c{n}", name="run_shell",
                                                              arguments={"command": f"echo {n}"})])
            return Response(content="done", model="fake")

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: Fake())
    monkeypatch.setattr(core, "_gather_preflight", lambda *a, **k: ([], "", "", "", "", "", "", "", "", "", ""))
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None, raising=False)
    out = core.run("how many files are in my downloads folder")
    assert out == "done"
    first = seen[0][-1]
    assert "Effort for this request: STANDARD" in first
    later = "\n".join(str(c) for c in seen[-1])
    assert "tool calls on a request the user did not ask" in later


def test_claude_code_model_resolution():
    r = claude_code._resolve_model
    assert r(None) == "sonnet" and r("") == "sonnet"
    assert r("Haiku") == "haiku" and r("opus 5.5") == "opus" and r("best") == "fable"
    assert r("claude-opus-5-5") == "claude-opus-5-5"
    assert r("gpt-5") == "sonnet"
    assert claude_code._fallback_for("fable") == "opus,sonnet"
    assert claude_code._resolve_effort("High") == "high" and claude_code._resolve_effort("ultra") is None


def test_claude_code_argv_carries_model_effort_fallback(monkeypatch, tmp_path):
    captured = {}

    class P:
        returncode = 0

        def __init__(self, argv, **kw):
            captured["argv"] = argv
            self.stdout = iter(['{"type":"result","result":"ok","subtype":"success"}\n'])

        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setattr(claude_code.subprocess, "Popen", P)
    out = claude_code._claude_code_locked("do it", str(tmp_path), model="opus", effort="xhigh")
    argv = captured["argv"]
    assert out == "ok"
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--effort") + 1] == "xhigh"
    assert argv[argv.index("--fallback-model") + 1] == "sonnet"
    claude_code._claude_code_locked("do it", str(tmp_path))
    argv = captured["argv"]
    assert argv[argv.index("--model") + 1] == "sonnet" and "--effort" not in argv
