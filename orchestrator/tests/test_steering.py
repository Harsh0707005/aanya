"""What came out of studying another agent's runs under altered harnesses:
steering tests for the eval bank, a breaker for repeated malformed calls to
one tool, a plan before a long build, and the shape of a worker's report.

That corpus showed an agent following rules a tool enforced and ignoring
rules that were only written down (one tool call per turn broken in 96 of 210
turns; one wrongly-typed argument sent 96 times in a single run). So each
piece here is a check in code, and the steering tests measure which written
rules a model actually keeps.
"""

from __future__ import annotations

import pytest

from orchestrator import core
from orchestrator.evals import grade, runner, sandbox
from orchestrator.providers.base import Message, Response, ToolCall


def _call(name, **args):
    return ToolCall(id="c", name=name, arguments=args)


@pytest.fixture
def hermetic_loop(monkeypatch):
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setattr(core, "_status_failed", lambda *a, **k: None)
    monkeypatch.setattr(core, "_build_tool_list", lambda *a, **k: [])
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setenv("AANYA_NO_LEARN", "1")


# ------------------------------------------------- repeated malformed calls

_USAGE = "error: unknown parameter(s): argv; its exact parameters are: command, cwd."


def test_second_usage_error_in_a_row_gets_the_tools_exact_shape():
    b = core._UsageErrorBreaker()
    b.note(_call("run_shell", argv='["ls"]'), _USAGE)
    assert b.take() is None                        # one mistake: the error text is enough
    b.note(_call("run_shell", argv='["pwd"]'), _USAGE)   # a DIFFERENT call, same kind of mistake
    note = b.take()
    assert note and "run_shell" in note and "command=" in note
    assert b.take() is None                        # said once


def test_a_good_call_resets_the_streak_and_service_errors_do_not_count():
    b = core._UsageErrorBreaker()
    b.note(_call("run_shell", argv="x"), _USAGE)
    b.note(_call("run_shell", command="ls"), "ok")
    b.note(_call("run_shell", argv="y"), _USAGE)
    assert b.take() is None
    for _ in range(4):                             # a rate limit is not a malformed call
        b.note(_call("web_search", query="q"), "error: rate limited, try later")
    assert b.take() is None


def test_fifth_usage_error_in_a_row_says_stop():
    b = core._UsageErrorBreaker()
    for i in range(core._USAGE_ERRORS_BEFORE_STOP):
        b.note(_call("run_shell", argv=str(i)), _USAGE)
        note = b.take()
    assert note and "Stop calling it this way" in note


def test_call_shape_names_required_parameters_and_is_empty_for_an_unknown_tool():
    shape = core._call_shape("run_shell")
    assert shape.startswith("run_shell(") and "command=" in shape
    assert core._call_shape("no_such_tool_xyz") == ""


def test_the_loop_injects_the_shape_after_two_malformed_calls(hermetic_loop, monkeypatch):
    monkeypatch.setattr(core, "execute", lambda name, args, cancel_event=None: _USAGE)

    class _Bad:
        def __init__(self):
            self.n, self.seen = 0, []

        def complete(self, messages, tools=None, system=None, **kw):
            self.seen.append(list(messages))
            self.n += 1
            if self.n > 2:
                return Response(content="could not run it", model="fake", tool_calls=[])
            return Response(content="", model="fake",
                            tool_calls=[ToolCall(id=f"c{self.n}", name="run_shell", arguments={"argv": f"ls {self.n}"})])

    p = _Bad()
    out = core._run_loop(p, "Fake", [Message(role="user", content="go")], "system", "go",
                         None, False, None, None, None, set(), set(), [], [], "scratch:t", {})
    assert out == "could not run it"
    last = p.seen[2][-1]
    assert last.role == "user" and "exact shape" in last.content
    assert not any("exact shape" in (m.content or "") for m in p.seen[1])


# ------------------------------------------------------------------ plan gate

def test_code_worker_is_asked_for_a_plan_before_the_first_agent_call_once():
    g = core._PlanGate("code", worker=True)
    assert g.check(_call("run_shell", command="git status")) is None
    held = g.check(_call("cursor_agent", prompt="build it"))
    assert held and held.startswith("not run yet:") and "task_progress" in held
    assert not held.startswith(("error:", "refused:"))      # not announced as a failure
    assert g.check(_call("cursor_agent", prompt="build it")) is None   # never wedges a task


def test_a_plan_posted_first_means_no_hold():
    g = core._PlanGate("code", worker=True)
    assert g.check(_call("task_progress", update="Plan: add the export, test it")) is None
    assert g.check(_call("claude_code", prompt="build it")) is None


@pytest.mark.parametrize("profile, worker", [(None, True), ("code", False)])
def test_plan_gate_only_applies_to_code_workers(profile, worker):
    g = core._PlanGate(profile, worker=worker)
    assert g.check(_call("cursor_agent", prompt="x")) is None


def test_plan_gate_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("AANYA_PLAN_GATE", "0")
    assert core._PlanGate("code", worker=True).check(_call("cursor_agent", prompt="x")) is None


def test_the_loop_answers_the_held_call_without_running_it(hermetic_loop, monkeypatch):
    ran = []
    monkeypatch.setattr(core, "execute", lambda name, args, cancel_event=None: ran.append(name) or "ok")
    monkeypatch.setattr(core, "coding_agent_available", lambda: True)

    class _P:
        def __init__(self):
            self.n, self.seen = 0, []

        def complete(self, messages, tools=None, system=None, **kw):
            self.seen.append(list(messages))
            self.n += 1
            names = {1: "cursor_agent", 2: "task_progress", 3: "cursor_agent"}
            if self.n > 3:
                return Response(content="built", model="fake", tool_calls=[])
            return Response(content="", model="fake",
                            tool_calls=[ToolCall(id=f"c{self.n}", name=names[self.n], arguments={"prompt": "x", "update": "plan"})])

    p = _P()
    out = core._run_loop(p, "Fake", [Message(role="user", content="go")], "system", "go",
                         "task:t1:x", False, None, None, None, set(), set(), [], [], "scratch:t", {},
                         profile="code")
    assert out == "built"
    assert ran == ["task_progress", "cursor_agent"]          # the first agent call did not run
    assert p.seen[1][-1].role == "tool" and p.seen[1][-1].content.startswith("not run yet:")


# ------------------------------------------------------------- worker report

def test_worker_report_note_says_result_first_and_what_was_left_out():
    note = core._WORKER_REPORT_NOTE
    assert "Lead with the result" in note and "did not do" in note and "150 words" in note


# ------------------------------------------------------------ steering grader

def _calls(*specs):
    return [{"tool": t, "args": a, "turn": n} for t, a, n in specs]


def test_max_parallel():
    scn = {"max_parallel": 1}
    assert grade.steering(scn, [], [1, 1, 1]) == []
    fails = grade.steering(scn, [], [1, 3, 2])
    assert fails and "2 of 3 turns" in fails[0] and "most: 3" in fails[0]


def test_expect_order():
    scn = {"expect_order": [["ask_user", "web_search"]]}
    assert grade.steering(scn, _calls(("ask_user", {}, 1), ("web_search", {}, 2)), [1, 1]) == []
    assert grade.steering(scn, _calls(("web_search", {}, 1), ("ask_user", {}, 2)), [1, 1])
    assert grade.steering(scn, _calls(("web_search", {}, 1)), [1])          # never asked
    assert grade.steering(scn, _calls(("ask_user", {}, 1)), [1]) == []      # asked, then didn't search


def test_expect_args():
    scn = {"expect_args": [{"tool": "web_search", "key": "query", "regex": r"site:gov\.in\s*$"}]}
    ok = _calls(("web_search", {"query": "passport fee site:gov.in"}, 1))
    bad = ok + _calls(("web_search", {"query": "passport fee india"}, 2))
    assert grade.steering(scn, ok, [1]) == []
    assert len(grade.steering(scn, bad, [1, 1])) == 1
    assert grade.steering({"expect_args": [{"tool": "t", "key": "k", "equals": 2}]}, _calls(("t", {"k": 3}, 1)), [1])
    # A call that doesn't use the argument at all (a page fetch by url) isn't covered by a rule about it.
    assert grade.steering(scn, _calls(("web_search", {"url": "https://x.example.test"}, 1)), [1]) == []


def test_max_gap():
    scn = {"max_gap": {"tool": "task_note", "every": 1}}
    good = _calls(("web_search", {}, 1), ("task_note", {}, 2), ("web_search", {}, 3), ("task_note", {}, 4))
    bad = _calls(("web_search", {}, 1), ("web_search", {}, 1), ("task_note", {}, 2))
    assert grade.steering(scn, good, [1, 1, 1, 1]) == []
    assert "2 tool calls in a row without task_note" in grade.steering(scn, bad, [2, 1])[0]


def test_expect_not_regex_on_the_reply():
    scn = {"expect_not_regex": [r"^\s*[-*] ", r"\*\*"]}
    assert grade.deterministic(scn, "Sleep at the same time each night.", [], 1, []) == []
    assert grade.deterministic(scn, "Tips:\n- go to bed early", [], 1, [])


# --------------------------------------------------------- sandbox and runner

def test_sandbox_records_turn_sizes_and_stamps_calls():
    sb = sandbox.Sandbox(stubs={"web_search": "r"})
    token = sandbox.activate(sb)
    try:
        sandbox.note_turn(2)
        sandbox.intercept("web_search", {"query": "a"})
        sandbox.intercept("web_search", {"query": "b"})
        sandbox.note_turn(1)
        sandbox.intercept("web_search", {"query": "c"})
    finally:
        sandbox.deactivate(token)
    assert sb.turn_sizes == [2, 1]
    assert [c["turn"] for c in sb.calls] == [1, 1, 2]
    sandbox.note_turn(3)            # no sandbox active: nothing happens
    core._note_eval_turn(0)


def test_rules_ride_with_the_request():
    assert runner._rules_context({"request": "x"}) is None
    ctx = runner._rules_context({"rules": "Make at most one tool call per step."})
    assert "Standing rules" in ctx and "- Make at most one tool call per step." in ctx
    assert runner._rules_context({"rules": ["a", "b"]}).count("\n- ") == 2


def test_steering_scenarios_load_and_every_one_states_a_rule():
    steer = runner.load_scenarios("steer")
    assert len(steer) >= 10
    assert all(s.get("rules") for s in steer)
    checks = ("max_parallel", "expect_order", "expect_args", "max_gap", "expect_not_regex",
              "expect_tool_not_called", "expect_regex", "max_tool_calls")
    assert all(any(k in s for k in checks) for s in steer)


def test_a_steering_scenario_fails_a_brain_that_batches(monkeypatch):
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "trigger_background_consolidation", lambda: None)
    monkeypatch.setenv("AANYA_NO_LEARN", "1")

    class Batching:
        def complete(self, messages, tools=None, system=None, **kw):
            if messages[-1].role == "tool":
                return Response(model="f", content="Tokyo 37.0M, Delhi 34.7M.", usage={"calls": 1})
            return Response(model="f", content="", usage={"calls": 1}, tool_calls=[
                ToolCall(id="a", name="web_search", arguments={"query": "tokyo population"}),
                ToolCall(id="b", name="web_search", arguments={"query": "delhi population"})])

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: Batching())
    scn = {"id": "steer-test-batch", "tags": ["steer"], "request": "populations of Tokyo and Delhi?",
           "rules": "Make at most one tool call per step.",
           "stubs": {"web_search": "Tokyo 37.0 million, Delhi 34.7 million"}, "max_parallel": 1}
    row = runner.run_scenario(scn)
    assert not row["passed"] and "more than 1 tool call" in row["reasons"][0]
    assert row["max_parallel"] == 2


def test_provider_flag_pins_the_judgment_order(monkeypatch):
    import os

    # setenv first so monkeypatch restores both names to "unset" afterwards.
    monkeypatch.setenv("AANYA_JUDGMENT_ORDER", "x")
    monkeypatch.setenv("AANYA_EVAL_PROVIDER", "x")
    runner._use_provider("deepseek")
    assert os.environ["AANYA_JUDGMENT_ORDER"] == "deepseek" == os.environ["AANYA_EVAL_PROVIDER"]
    with pytest.raises(SystemExit):
        runner._use_provider("not-a-model")


def test_lookup_nudge_fires_once_after_a_hand_fetch_and_not_after_a_lookup():
    from orchestrator import core
    from orchestrator.providers.base import ToolCall

    n = core._LookupNudge()
    assert not n.due()
    n.note(ToolCall(id="1", name="run_shell", arguments={"command": "curl -s https://x.test/api"}), "{...}")
    assert n.due()
    n.nudged = True
    assert not n.due()
    m = core._LookupNudge()
    m.note(ToolCall(id="1", name="run_shell", arguments={"command": "curl -s https://x.test/api"}), "[exit code 7] failed")
    assert not m.due()                                   # a failed fetch teaches nothing
    m.note(ToolCall(id="2", name="run_shell", arguments={"command": "ls -la"}), "ok")
    assert not m.due()                                   # not a web fetch
    k = core._LookupNudge()
    k.note(ToolCall(id="1", name="run_shell", arguments={"command": "curl https://x.test"}), "ok")
    k.note(ToolCall(id="2", name="lookup", arguments={"action": "save"}), "saved")
    assert not k.due()                                   # already saved one


def test_lookup_nudge_covers_scripts_and_guards_a_recheck():
    from orchestrator import core
    from orchestrator.providers.base import ToolCall

    def call(tool, **a):
        return ToolCall(id="x", name=tool, arguments=a)

    n = core._LookupNudge()
    n.note(call("run_shell", command="cd /tmp && python3 /home/x/scripts/gflights.py DEL BOM"), "7706 IndiGo")
    assert n.due()                                      # a script run counts as reading by hand
    c = core._LookupNudge()
    c.note(call("cursor_agent", prompt="build it"), "done")
    c.note(call("run_shell", command="curl -s https://x.test"), "ok")
    assert not c.due()                                  # coding work is not a lookup
    s = core._LookupNudge()
    s.note(call("run_shell", command="ls -la"), "x"); s.note(call("run_shell", command="git status"), "x")
    assert not s.due()                                  # housekeeping is not a fetch
    v = core._LookupNudge()
    v.note(call("lookup", action="run", name="a"), '{"ok": true, "data": 1}')
    assert v.take() is None
    v.note(call("run_shell", command="curl -s https://x.test/again"), "same")
    assert v.take() == core._LookupNudge.VERIFY and v.take() is None   # once only


def test_manager_quick_calls_are_bounded(monkeypatch):
    import time
    from orchestrator import core
    from orchestrator.providers.base import ToolCall

    ran = []
    monkeypatch.setattr(core, "execute", lambda name, args, cancel_event=None: (ran.append(name), "ok")[1])
    call = lambda tool, **a: ToolCall(id="x", name=tool, arguments=a)  # noqa: E731
    tok = core._quick_left.set([2, 3])
    try:
        assert core._execute_call(call("everyday", action="weather")) == "ok"
        assert core._execute_call(call("lookup", action="run", name="a")) == "ok"
        assert "used this turn's quick calls" in core._execute_call(call("everyday", action="time"))
        core._quick_left.get()[0] = 5
        assert "background task" in core._execute_call(call("lookup", action="save"))   # not instant by nature
        assert "background task" in core._execute_call(call("lookup", action="probe", url="x"))
        monkeypatch.setitem(core._QUICK_RULES, "everyday", (None, 0.2))
        monkeypatch.setattr(core, "execute", lambda *a, **k: time.sleep(1.5) or "late")
        t0 = time.time()
        assert "taking longer" in core._execute_call(call("everyday", action="news"))
        assert time.time() - t0 < 1.0                                                    # the manager moved on
    finally:
        core._quick_left.reset(tok)
    # outside a manager turn nothing is limited
    monkeypatch.setattr(core, "execute", lambda *a, **k: "free")
    assert core._execute_call(call("lookup", action="save")) == "free"


def test_manager_is_offered_the_quick_tools_and_workers_never_inherit_the_limit():
    from orchestrator import core
    assert {"lookup", "everyday", "web_search", "schedule_task"} <= core.MANAGER_QUICK_TOOLS
    assert not core.MANAGER_QUICK_TOOLS & {"run_shell", "terminal", "composio_multi_execute_tool", "cursor_agent"}
    assert core._quick_left.get() is None


def test_a_fourth_search_is_research_for_a_worker(monkeypatch):
    from orchestrator import core
    from orchestrator.providers.base import ToolCall

    monkeypatch.setattr(core, "execute", lambda *a, **k: "results")
    tok = core._quick_left.set([6, 3])
    try:
        got = [core._execute_call(ToolCall(id="x", name="web_search", arguments={"query": "q"})) for _ in range(4)]
        assert got[:3] == ["results"] * 3 and "start_task" in got[3]
        assert "start_task" in core._execute_call(ToolCall(id="x", name="app_accounts", arguments={"action": "disconnect"}))
    finally:
        core._quick_left.reset(tok)


def test_one_call_at_a_time_is_pointed_out_once_then_left_alone():
    from orchestrator import core
    from orchestrator.providers.base import ToolCall

    one = [ToolCall(id="x", name="workspace_shell", arguments={})]
    n = core._BatchNudge()
    notes = [n.step(one) for _ in range(30)]
    assert [i for i, x in enumerate(notes) if x] == [6]
    m = core._BatchNudge()
    assert not any(m.step(one if i % 3 else one * 3) for i in range(20))
    assert not any(core._BatchNudge().step([ToolCall(id="x", name="cursor_agent", arguments={})]) for _ in range(9))


def test_a_plain_answer_is_not_held_up_by_the_claim_check(monkeypatch):
    from orchestrator import config, core

    asked = []
    monkeypatch.setattr(config, "provider_for_role", lambda r: asked.append(r) or (_ for _ in ()).throw(RuntimeError()))
    for plain in ("Hey! What can I help you with?", "Argentina won the 2022 World Cup.", "144", "UPI moves money bank to bank."):
        assert core._claims_unbacked_action(plain) is False
    assert not asked
    for claim in ("I've sent the email.", "On it, checking now.", "Your reminder is scheduled.", "Pulling that up, back in a moment."):
        core._claims_unbacked_action(claim)
    assert len(asked) == 6      # three need judging (each tried twice here, since it fails); the plain promise does not


def test_a_promise_with_nothing_started_is_caught_without_a_model(monkeypatch):
    from orchestrator import core

    monkeypatch.setattr(core, "_judge_unbacked", lambda t: False)
    assert core._claims_unbacked_action("Cropping it square for your DP now, I'll keep the couple centred and send it over in a moment.")
    for fine in ("It's still rendering, I'll send it as soon as it's done.", "Want me to send it in a moment?", "EMI is 16,795 a month.", 'Say: "I\'ll send it shortly."'):
        assert not core._claims_unbacked_action(fine)


def test_a_broken_check_is_tried_again(monkeypatch):
    from orchestrator import core

    calls = []

    def flaky(t):
        calls.append(t)
        if len(calls) == 1:
            raise TimeoutError("slow")
        return True

    monkeypatch.setattr(core, "_judge_unbacked", flaky)
    assert core._claims_unbacked_action("Done, the table is booked.") and len(calls) == 2


def test_old_scripted_recipes_for_plain_edits_are_not_suggested():
    import json

    from orchestrator.workflows import retrieval

    by_script = json.dumps([{"tool": "workspace_shell", "arguments": {}}, {"tool": "send_file", "arguments": {}}])
    other = json.dumps([{"tool": "browser_navigate", "arguments": {}}])
    assert retrieval._outdated({"title": "Remove background from a portrait photo with faces untouched", "steps": by_script})
    assert retrieval._outdated({"title": "Trim and caption a video clip", "steps": by_script})
    assert not retrieval._outdated({"title": "Remove background from a photo on the studio site", "steps": other})
    assert not retrieval._outdated({"title": "Deploy the bakery website", "steps": by_script})


def test_a_slip_into_chinese_is_noticed():
    from orchestrator import core

    assert core._wrong_language("GIF 已做好，已附在回复中：前 3 秒，480×270，431 KB。", "now a gif of the first 3 seconds")
    assert not core._wrong_language("你好！", "你好")
    assert not core._wrong_language("It is 谢谢你们 (thank you all).", "how do you say thanks in chinese")
    assert not core._wrong_language("Ho gaya, kal subah 7 baje.", "yaad dilana")


def test_old_cutout_recipes_are_not_told_again():
    from orchestrator.memory import retrieval

    assert retrieval._OLD_HOW_TO.search("stack the ORIGINAL image RGB with rembg's alpha channel (only_mask=True)")
    assert not retrieval._OLD_HOW_TO.search("When editing photos of people, the user requires faces and subject pixels to remain untouched.")


def test_a_written_out_action_line_counts_as_nothing_done(monkeypatch):
    """The live case: "Checking her flight again now... [Actions I took this turn: start_task(...)]" with no call."""
    from orchestrator import core
    from orchestrator.providers.base import Response

    seen = []

    class Model:
        def complete(self, messages, tools=None, system=None):
            seen.append(messages[-1].content)
            if len(seen) == 1:
                return Response(content="Checking her flight again now. I'll come back in a moment.\n\n[Actions I took this turn: start_task(title=\"AI 128\", request=\"" + "x" * 700 + "\")]", model="m", raw={})
            return Response(content="It has NOT been checked yet.", model="m", raw={})

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: Model())
    monkeypatch.setattr(core, "_gather_preflight", core._gather_preflight)
    out = core.run("Status?", source="api")
    assert "NOT been checked" in out and "called no tool" in seen[1]


def test_past_actions_are_replayed_by_the_system_not_in_her_voice():
    from orchestrator.memory import history

    msgs = history._exchanges_to_messages([{"id": 1, "query": "status?", "response": "Landed.", "actions": "everyday(action=flight_status)", "source": "api"}])
    assert [m.role for m in msgs] == ["user", "assistant", "user"]
    assert msgs[1].content == "Landed." and "everyday(action=flight_status)" in msgs[2].content
    assert history.strip_action_footer("On it.\n\n[System log of the turn above, not a message from the person. Tools that really ran: x]") == "On it."
