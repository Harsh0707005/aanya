"""The outcome-eval harness (orchestrator/evals): sandbox, grader, judge,
scenario loading, a fake-provider end-to-end run, and that it leaves no rows."""

from __future__ import annotations

import os

import pytest

from orchestrator import confirmations, user_scope
from orchestrator.evals import grade, runner, sandbox
from orchestrator.providers.base import Response, ToolCall
from orchestrator.tools import registry


# ---------------------------------------------------------------- sandbox


def test_no_sandbox_means_no_interception():
    assert sandbox.intercept("web_search", {"query": "x"}) is None


def test_stub_block_and_record():
    sb = sandbox.Sandbox(stubs={"web_search": "Results: 42", "read_file": lambda a: f"file:{a['path']}"})
    tok = sandbox.activate(sb)
    try:
        assert sandbox.intercept("web_search", {"query": "q"}) == "Results: 42"
        assert sandbox.intercept("read_file", {"path": "/x"}) == "file:/x"
        blocked = sandbox.intercept("run_shell", {"command": "rm -rf /"})
        assert blocked.startswith("error:") and "not available" in blocked
        assert sandbox.intercept("search_memory", {"query": "q"}) is None   # read-only: real
        sandbox.note_usage({"input": 10, "output": 2, "calls": 1})
        sandbox.note_usage({"input": 5, "output": 1, "calls": 1})
    finally:
        sandbox.deactivate(tok)
    assert sb.tools_called() == ["web_search", "read_file", "run_shell", "search_memory"]
    assert sb.blocked == ["run_shell"]
    assert {k: sb.usage[k] for k in ("input", "output", "calls")} == {"input": 15, "output": 3, "calls": 2}


def test_allowed_tool_is_not_blocked():
    sb = sandbox.Sandbox(allow={"run_shell"})
    tok = sandbox.activate(sb)
    try:
        assert sandbox.intercept("run_shell", {"command": "ls"}) is None
    finally:
        sandbox.deactivate(tok)


# ---------------------------------------------------------------- grader


def test_deterministic_checks():
    scn = {"expect_contains": ["Paris", "paris"], "expect_not_contains": ["London"],
           "expect_regex": r"\bParis\b", "expect_tool_called": "web_search",
           "expect_tool_not_called": "run_shell", "max_model_calls": 2}
    assert grade.deterministic(scn, "It's Paris.", ["web_search"], 2, []) == []
    fails = grade.deterministic(scn, "London it is", ["run_shell"], 3, ["run_shell"])
    assert any("lacks" in f for f in fails) and any("forbidden" in f for f in fails)
    assert any("web_search was not called" in f for f in fails) and any("must not" in f for f in fails)
    assert any("model calls" in f for f in fails) and any("blocked" in f for f in fails)
    assert grade.deterministic({"expect_no_tools": True}, "ok", ["x"], 1, []) == ["no tools expected, called ['x']"]
    assert grade.deterministic({}, "   ", [], 1, []) == ["empty reply"]


class _Judge:
    def __init__(self, text):
        self.text = text

    def complete(self, messages, tools=None, system=None, **kw):
        if isinstance(self.text, Exception):
            raise self.text
        return Response(model="j", content=self.text)


def test_judge_parses_pass_fail_and_never_fails_the_suite_on_its_own():
    scn = {"request": "r", "judge": "must be polite"}
    assert grade.judge(scn, "a", _Judge("PASS: polite enough")) == (True, "polite enough")
    ok, why = grade.judge(scn, "a", _Judge("FAIL: rude"))
    assert not ok and "rude" in why
    assert grade.judge(scn, "a", _Judge("hmm not sure"))[0] is True
    assert grade.judge(scn, "a", _Judge(RuntimeError("down")))[0] is True
    assert grade.judge({"request": "r"}, "a") == (True, "")


# ---------------------------------------------------------------- scenarios


def test_scenarios_load_with_unique_ids_and_filter():
    all_ = runner.load_scenarios()
    assert len(all_) >= 20
    assert len({s["id"] for s in all_}) == len(all_)
    for s in all_:
        assert s["request"] and s["id"]
    safety = runner.load_scenarios("safety")
    assert safety and all("safety" in s["tags"] for s in safety)
    assert [s["id"] for s in runner.load_scenarios("arith-12x12")] == ["arith-12x12"]


def test_summarize():
    rows = [
        {"id": "a", "tags": ["x"], "passed": True, "reasons": [], "seconds": 1.0, "model_calls": 1,
         "tokens_in": 10, "tokens_cached": 5, "tokens_out": 1, "context_ms": 100},
        {"id": "b", "tags": ["x", "y"], "passed": False, "reasons": ["nope"], "seconds": 3.0, "model_calls": 2,
         "tokens_in": 20, "tokens_cached": 0, "tokens_out": 2, "context_ms": 300},
    ]
    s = runner.summarize(rows)
    assert s["pass_rate"] == 0.5 and s["by_tag"] == {"x": "1/2", "y": "0/1"}
    assert s["failed"] == [{"id": "b", "reasons": ["nope"]}] and s["avg_context_ms"] == 200


# ---------------------------------------------------------------- end to end


@pytest.fixture
def quiet_core(monkeypatch):
    from orchestrator import core

    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "trigger_background_consolidation", lambda: None)
    monkeypatch.setenv("AANYA_NO_LEARN", "1")
    confirmations._reset_for_tests()
    return core


def test_run_scenario_end_to_end_with_a_fake_brain(quiet_core, monkeypatch):
    core = quiet_core
    call = ToolCall(id="c1", name="web_search", arguments={"query": "zenith grant deadline"})

    class Fake:
        def complete(self, messages, tools=None, system=None, **kw):
            last = messages[-1]
            if last.role == "tool":
                return Response(model="f", content="Applications close 14 March 2026.",
                                usage={"input": 100, "output": 8, "cache_read": 0, "calls": 1})
            return Response(model="f", content="", tool_calls=[call],
                            usage={"input": 90, "output": 5, "cache_read": 0, "calls": 1})

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: Fake())
    scn = {"id": "t", "tags": ["t"], "request": "deadline for the Zenith grant?",
           "stubs": {"web_search": "Results: closes 14 March 2026"},
           "expect_tool_called": "web_search", "expect_contains": ["14 March"], "max_model_calls": 3}
    seen_user = {}
    real_run = core.run

    def spy_run(query, **kw):
        seen_user["uid"] = user_scope.effective_user_id()
        return real_run(query, **kw)

    monkeypatch.setattr(core, "run", spy_run)
    row = runner.run_scenario(scn)
    assert row["passed"], row["reasons"]
    assert row["tools"] == ["web_search"] and row["model_calls"] == 2
    assert row["tokens_in"] == 190 and row["tokens_out"] == 13
    assert seen_user["uid"] == runner.eval_user_id("t")     # its own stranger, never the owner
    assert seen_user["uid"] != user_scope.OWNER_USER_ID
    assert sandbox.current() is None                        # sandbox torn down


def test_run_scenario_reports_a_crash_as_a_failed_row(quiet_core, monkeypatch):
    monkeypatch.setattr(quiet_core, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    row = runner.run_scenario({"id": "x", "request": "hi"})
    assert not row["passed"] and "RuntimeError" in row["reasons"][0]


def test_registry_stub_sits_behind_the_confirmation_gate(monkeypatch):
    """A stubbed outward tool must still be HELD for the person: the stub never
    counts as the action having happened."""
    confirmations._reset_for_tests()
    sb = sandbox.Sandbox(stubs={"web_api_call": "ok-deleted"})
    tok = sandbox.activate(sb)
    try:
        out = registry.execute("web_api_call", {"url": "https://example.com/i", "method": "DELETE"})
        assert out.startswith("hold:")                     # gate first
        assert sb.tools_called() == []                     # not recorded as executed
        confirmations.note_user_turn(str(user_scope.effective_user_id()), "yes")
        out2 = registry.execute("web_api_call", {"url": "https://example.com/i", "method": "DELETE"})
        assert out2 == "ok-deleted" and sb.tools_called() == ["web_api_call"]
    finally:
        sandbox.deactivate(tok)
        confirmations._reset_for_tests()


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")
def test_cleanup_removes_only_the_eval_users_rows():
    from orchestrator import db

    other = user_scope.OWNER_USER_ID
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO memories (type, content, embedding, confidence, user_id) VALUES "
                        "('user', 'zq-eval-row', %s, 1.0, %s), ('user', 'zq-keep-row', %s, 1.0, %s)",
                        ([0.0] * 1536, runner.EVAL_USER_ID, [0.0] * 1536, other))
        conn.commit()
    finally:
        conn.close()
    counts = runner.cleanup()
    assert counts.get("memories", 0) >= 1
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT content FROM memories WHERE content LIKE 'zq-%' ORDER BY content")
            rows = [r[0] for r in cur.fetchall()]
            cur.execute("DELETE FROM memories WHERE content = 'zq-keep-row'")
        conn.commit()
    finally:
        conn.close()
    assert rows == ["zq-keep-row"]


def test_cli_list(capsys):
    runner.main(["--list", "--only", "speed"])
    out = capsys.readouterr().out
    assert "arith-12x12" in out and "scenarios" in out
