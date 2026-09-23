"""Running out of tool calls is a decision point, not a verdict.

Exhausting the budget means one of two opposite things: genuine progress that
needs more room, or going in circles. Treating both as failure killed a real
task that had already installed almost everything it was asked to — and
reported only "exceeded 30 tool-call turns", which told the user nothing about
what had or hadn't been done.

The decision now goes through turn_limit_inspector (same fail-closed /
unlimited-extensions-with-stuck-check shape as timeout_inspector).
"""

import pytest

from orchestrator import core
from orchestrator.providers.base import Response, ToolCall


def _provider(verdict, on_assess=None):
    """A provider that always calls a tool, and answers the assessment with
    `verdict` when asked without tools.

    `verdict` is STUCK or PROGRESS (canonical). CONTINUE/STOP still work via
    the inspector's synonym parsing.
    """

    class P:
        model = "fake"

        def complete(self, messages, tools=None, system=None):
            if tools is None:  # the assessment call carries no tools
                if on_assess:
                    on_assess(messages)
                return Response(
                    content=f"VERDICT: {verdict}\nREASON: because\n"
                            f"DONE: installed the driver\nREMAINING: verify it",
                    model="fake", tool_calls=[], raw={},
                )
            return Response(content="", model="fake", raw={}, tool_calls=[
                ToolCall(id="1", name="run_shell", arguments={"command": f"echo tick {len(messages)}"})
            ])

    return P()


@pytest.fixture
def small_budget(monkeypatch):
    monkeypatch.setattr(core, "MAX_TOOL_TURNS", 3)
    monkeypatch.setattr(core, "_BUDGET_EXTENSION_TURNS", 2)
    monkeypatch.setattr(core, "log_exchange", lambda **k: None)
    monkeypatch.setattr(core.retrieval, "relevant_memories", lambda *a, **k: "")
    monkeypatch.setattr(core.history, "recent_turns", lambda *a, **k: [])


def _turns_used(err: str) -> int:
    return int(err.split("after ")[1].split(" turns")[0])


def test_thrashing_stops_at_the_original_budget(monkeypatch, small_budget):
    monkeypatch.setattr(core, "load_provider", lambda: _provider("STUCK"))
    with pytest.raises(RuntimeError) as e:
        core.run("go")
    assert _turns_used(str(e.value)) == 3


def test_progress_earns_more_turns(monkeypatch, small_budget):
    """PROGRESS extends past the original budget; STUCK later still stops."""
    assessments = [0]

    class P:
        model = "fake"

        def complete(self, messages, tools=None, system=None):
            if tools is None:
                assessments[0] += 1
                # First exhaustion → PROGRESS (one extension); then STUCK.
                verdict = "PROGRESS" if assessments[0] == 1 else "STUCK"
                return Response(
                    content=f"VERDICT: {verdict}\nREASON: because\n"
                            f"DONE: installed the driver\nREMAINING: verify it",
                    model="fake", tool_calls=[], raw={},
                )
            return Response(content="", model="fake", raw={}, tool_calls=[
                ToolCall(id="1", name="run_shell", arguments={"command": f"echo tick {len(messages)}"})
            ])

    monkeypatch.setattr(core, "load_provider", lambda: P())
    with pytest.raises(RuntimeError) as e:
        core.run("go")
    # 3 original + one extension of 2
    assert _turns_used(str(e.value)) == 5
    assert assessments[0] == 2


def test_progress_can_extend_repeatedly(monkeypatch, small_budget):
    """No fixed extension cap — PROGRESS keeps granting more turns."""
    assessments = [0]

    class P:
        model = "fake"

        def complete(self, messages, tools=None, system=None):
            if tools is None:
                assessments[0] += 1
                # Five PROGRESS extensions, then STUCK so the test terminates.
                verdict = "PROGRESS" if assessments[0] <= 5 else "STUCK"
                return Response(
                    content=f"VERDICT: {verdict}\nREASON: because\n"
                            f"DONE: installed the driver\nREMAINING: verify it",
                    model="fake", tool_calls=[], raw={},
                )
            return Response(content="", model="fake", raw={}, tool_calls=[
                ToolCall(id="1", name="run_shell", arguments={"command": f"echo tick {len(messages)}"})
            ])

    monkeypatch.setattr(core, "load_provider", lambda: P())
    with pytest.raises(RuntimeError) as e:
        core.run("go")
    # 3 + five extensions of 2
    assert _turns_used(str(e.value)) == 13
    assert assessments[0] == 6


def test_the_failure_carries_the_workers_own_account(monkeypatch, small_budget):
    """The old message was a bare turn count for a task that had done most of
    the job."""
    monkeypatch.setattr(core, "load_provider", lambda: _provider("STUCK"))
    with pytest.raises(RuntimeError) as e:
        core.run("go")
    msg = str(e.value)
    assert "installed the driver" in msg and "verify it" in msg


def test_the_assessment_gets_no_tools(monkeypatch, small_budget):
    """Otherwise it can spend budget deciding whether it needs more budget."""
    seen = {}

    class P:
        model = "fake"

        def complete(self, messages, tools=None, system=None):
            if tools is None:
                seen["assessed"] = True
                seen["tools"] = tools
                return Response(
                    content="VERDICT: STUCK\nREASON: x\nDONE: y\nREMAINING: z",
                    model="fake", tool_calls=[], raw={},
                )
            return Response(content="", model="fake", raw={}, tool_calls=[
                ToolCall(id="1", name="run_shell", arguments={"command": "echo t"})])

    monkeypatch.setattr(core, "load_provider", lambda: P())
    with pytest.raises(RuntimeError):
        core.run("go")
    assert seen.get("assessed"), "the budget decision was never actually asked"
    assert seen.get("tools") is None


def test_a_failing_assessment_stops_rather_than_extending(monkeypatch, small_budget):
    """Extending on no evidence is the dangerous direction."""

    class P:
        model = "fake"

        def complete(self, messages, tools=None, system=None):
            if tools is None:
                raise RuntimeError("provider down")
            # vary the call per turn: identical calls are (correctly) a loop,
            # and the wrap-up grace after STUCK adds turns that would trip it
            return Response(content="", model="fake", raw={}, tool_calls=[
                ToolCall(id="1", name="run_shell", arguments={"command": f"echo t {len(messages)}"})])

    monkeypatch.setattr(core, "load_provider", lambda: P())
    with pytest.raises(RuntimeError) as e:
        core.run("go")
    assert _turns_used(str(e.value)) == 3


def test_a_run_that_finishes_normally_is_untouched(monkeypatch, small_budget):
    class P:
        model = "fake"

        def complete(self, messages, tools=None, system=None):
            return Response(content="all done", model="fake", tool_calls=[], raw={})

    monkeypatch.setattr(core, "load_provider", lambda: P())
    assert core.run("go") == "all done"


def test_the_default_budget_is_generous_enough_for_infra_work():
    """30 killed a real multi-stage setup that was nearly finished."""
    assert core.MAX_TOOL_TURNS >= 60


def test_assessment_prompt_includes_goal_and_tool_history(monkeypatch, small_budget):
    """Inspector gets structured context, not a bare CONTINUE/STOP ask."""
    seen = {}

    def on_assess(messages):
        seen["body"] = messages[0].content

    monkeypatch.setattr(
        core, "load_provider", lambda: _provider("STUCK", on_assess=on_assess)
    )
    with pytest.raises(RuntimeError):
        core.run("install the gaming server driver")
    body = seen["body"]
    assert "install the gaming server driver" in body
    assert "run_shell" in body  # at least one tool call was recorded
