"""A background worker is not the manager — and must not be able to act like one.

All from one live transcript (2026-08-30): a dispatched worker saw the
manager's last exchanges ("Relaunched — task t8 is running…") replayed as its
OWN prior turns, concluded the work was already in flight, fetched the
manager-only `start_task` schema via get_tool_schema, called start_task
(refused only by the duplicate guard), called list_tasks, saw itself, and
finished in seconds with "it's already live" — the "task starts but completes
instantly" bug. A second worker in the same session ran `terminal(command=true)`
55 times in a row until the turn cap killed it.
"""

from __future__ import annotations

import threading

import pytest

from orchestrator import core, tool_selection
from orchestrator.providers.base import Message, Response, ToolCall


# ---------------------------------------------------------------- source kinds

@pytest.mark.parametrize("source, expected", [
    ("task:t8:LinkedIn outreach", True),
    ("schedule:3:morning mail", True),
    ("watcher:t1:gmail", True),
    (None, False),
    ("", False),
    ("tui:abc", False),
])
def test_is_worker_source(source, expected):
    assert core._is_worker_source(source) is expected


# ------------------------------------------- workers never inherit the chat

@pytest.fixture
def run_harness(monkeypatch):
    """Drive core.run() up to the loop with everything external faked, and
    capture the messages the loop would have been given."""
    calls = {"recent": 0, "conv": 0}
    sentinel = [Message(role="user", content="try again"),
                Message(role="assistant", content="Relaunched — task t8 is running, I'll report back.")]

    def recent_turns():
        calls["recent"] += 1
        return list(sentinel)

    def turns_for_conversation(_cid):
        calls["conv"] += 1
        return list(sentinel)

    captured = {}

    def fake_loop(provider, provider_name, messages, system, query, *a, **k):
        captured["messages"] = list(messages)
        return "done"

    monkeypatch.setattr(core.history, "recent_turns", recent_turns)
    monkeypatch.setattr(core.history, "turns_for_conversation", turns_for_conversation)
    monkeypatch.setattr(core.history, "recent_work", lambda: "")
    monkeypatch.setattr(core.retrieval, "relevant_memories", lambda *a, **k: "")
    monkeypatch.setattr(core.retrieval, "learned_workflows", lambda: "")
    monkeypatch.setattr(core.retrieval, "tool_lessons", lambda names: "")
    monkeypatch.setattr(core.saved_workflows, "relevant_workflows", lambda q: "")
    import orchestrator.projects as projects
    monkeypatch.setattr(projects, "prompt_block", lambda: "")
    monkeypatch.setattr(core, "load_system_prompt", lambda **k: "system")

    class _P:
        def complete(self, *a, **k):
            raise AssertionError("loop is faked")

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: _P())
    monkeypatch.setattr(core, "_run_loop", fake_loop)
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    return calls, captured


def test_worker_gets_only_its_brief_not_the_managers_conversation(run_harness):
    calls, captured = run_harness
    assert core.run("do the outreach", source="task:t8:LinkedIn outreach") == "done"
    assert calls == {"recent": 0, "conv": 0}, "a worker must not even query history"
    # The brief travels with its per-request context (date/time, maps…) inside
    # the same user message — the request itself is still the tail of it.
    assert len(captured["messages"]) == 1
    assert captured["messages"][0].content.rstrip().endswith("do the outreach")


def test_worker_with_a_conversation_id_still_gets_no_replay(run_harness):
    calls, captured = run_harness
    core.run("do the outreach", source="task:t8:x", conversation_id="conv-1")
    assert calls == {"recent": 0, "conv": 0}
    # The brief travels with its per-request context (date/time, maps…) inside
    # the same user message — the request itself is still the tail of it.
    assert len(captured["messages"]) == 1
    assert captured["messages"][0].content.rstrip().endswith("do the outreach")


def test_the_user_facing_loop_still_replays_recent_turns(run_harness):
    calls, captured = run_harness
    core.run("and what about that?", source=None)
    assert calls["recent"] == 1
    contents = [m.content for m in captured["messages"]]
    assert contents[-1].rstrip().endswith("and what about that?") and len(contents) == 3


# ----------------------------------- excluded tools are refused, not just hidden

def _call(name, **args):
    return ToolCall(id="c1", name=name, arguments=args)


def test_excluded_tool_is_refused_at_execution(monkeypatch):
    executed = []
    monkeypatch.setattr(core, "execute", lambda n, a, cancel_event=None: executed.append(n) or "ran")
    out = core._execute_call(_call("start_task", title="x", request="y"), excluded={"start_task", "list_tasks"})
    assert out.startswith("error:") and "manager" in out and "background worker" in out
    assert executed == []


def test_get_tool_schema_cannot_disclose_excluded_tools(monkeypatch):
    seen = {}
    monkeypatch.setattr(core, "execute", lambda n, a, cancel_event=None: seen.update(a) or "schemas")
    # all excluded → refused outright
    out = core._execute_call(_call("get_tool_schema", tool_names=["start_task", "send_thought"]),
                             excluded={"start_task", "send_thought"})
    assert out.startswith("error:") and not seen
    # mixed → the excluded names are silently dropped, the rest served
    call = _call("get_tool_schema", tool_names=["start_task", "browser_click"])
    out = core._execute_call(call, excluded={"start_task"})
    assert out == "schemas" and seen["tool_names"] == ["browser_click"]
    assert call.arguments["tool_names"] == ["browser_click"]  # so unlocked_tools can't learn it either


def test_non_excluded_calls_are_unaffected(monkeypatch):
    monkeypatch.setattr(core, "execute", lambda n, a, cancel_event=None: f"ran {n}")
    assert core._execute_call(_call("run_shell", command="ls"), excluded={"start_task"}) == "ran run_shell"
    assert core._execute_call(_call("run_shell", command="ls")) == "ran run_shell"


# ------------------------------------------------------ identical-call loop

class _Repeater:
    """Always asks for the same call; records what it was told."""

    def __init__(self):
        self.seen_messages = []

    def complete(self, messages, tools=None, system=None):
        self.seen_messages.append(list(messages))
        return Response(content="", model="fake",
                        tool_calls=[ToolCall(id=f"c{len(self.seen_messages)}", name="terminal",
                                             arguments={"action": "run", "command": "true"})])


@pytest.fixture
def hermetic_loop(monkeypatch):
    monkeypatch.setattr(core, "_build_tool_list", lambda *a, **k: [])
    monkeypatch.setattr(core, "execute", lambda n, a, cancel_event=None: "")
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)
    monkeypatch.setattr(core, "_check_progress", lambda *a, **k: ("unknown", "inspector should not be needed"))


def test_identical_call_loop_is_warned_then_stopped_early(hermetic_loop):
    provider = _Repeater()
    with pytest.raises(RuntimeError) as ei:
        core._run_loop(provider, "Fake", [Message(role="user", content="go")], "system", "go",
                       "task:t7:x", False, None, None, None, set(), set(), [], [], "scratch:t", {})
    # Stopped at the abort threshold by the loop breaker.
    assert len(provider.seen_messages) == core._REPEAT_ABORT_AT
    assert "identical" in str(ei.value) and "STUCK" in str(ei.value)
    # The warning was injected as a USER message after the tool result,
    # once the pattern reached the warn threshold.
    warned_turn = provider.seen_messages[core._REPEAT_WARN_AT]
    assert warned_turn[-1].role == "user" and "same call" in warned_turn[-1].content
    assert warned_turn[-2].role == "tool"


def test_varying_calls_are_not_treated_as_a_loop(hermetic_loop):
    class _Varying:
        def __init__(self): self.n = 0
        def complete(self, messages, tools=None, system=None):
            self.n += 1
            if self.n > 8:
                return Response(content="done", model="fake", tool_calls=[])
            return Response(content="", model="fake",
                            tool_calls=[ToolCall(id=f"c{self.n}", name="run_shell", arguments={"command": f"ls {self.n}"})])
    out = core._run_loop(_Varying(), "Fake", [Message(role="user", content="go")], "system", "go",
                         None, False, None, None, None, set(), set(), [], [], "scratch:t", {})
    assert out == "done"


# ------------------------------------------- start_task: explicit retry replaces

def test_start_task_replace_running_cancels_the_stale_duplicate(monkeypatch):
    from orchestrator.tools import start_task as st

    class _Status:
        value = "running"

    class _Old:
        id, title, status = "t7", "LinkedIn outreach Phase 1", _Status()
        request = "LinkedIn outreach"
        cancel_event = threading.Event()

    class _New:
        id, title = "t9", "LinkedIn outreach (retry)"

    dispatched = []
    monkeypatch.setattr(st, "_duplicate_of", lambda req, ttl: _Old)
    monkeypatch.setattr(st.runner, "dispatch", lambda **kw: dispatched.append(kw) or _New())
    import orchestrator.conversations as conv
    monkeypatch.setattr(conv, "current_id", lambda: None)

    refused = st._start_task("LinkedIn outreach (retry)", "LinkedIn outreach")
    assert refused.startswith("refused:") and "replace_running=true" in refused
    assert not _Old.cancel_event.is_set() and dispatched == []

    started = st._start_task("LinkedIn outreach (retry)", "LinkedIn outreach", replace_running=True)
    assert started.startswith("Started background task t9")
    assert "Cancelled the earlier task t7" in started
    assert _Old.cancel_event.is_set()
    assert len(dispatched) == 1


def test_start_task_schema_exposes_replace_running():
    from orchestrator.tools import registry
    s = next(t for t in registry.all_schemas() if t["name"] == "start_task")
    assert "replace_running" in s["parameters"]["properties"]
    assert "replace_running" not in s["parameters"]["required"]


# ------------------------------------- an empty reply is not a final answer

class _EmptyThen:
    """Returns `empties` empty replies (no text, no tool calls), then an answer."""

    def __init__(self, empties, finish_reason="stop"):
        self.empties, self.n = empties, 0
        self.seen_messages = []
        self.finish_reason = finish_reason

    def complete(self, messages, tools=None, system=None):
        self.seen_messages.append(list(messages))
        self.n += 1
        if self.n <= self.empties:
            return Response(content="", model="fake", tool_calls=[],
                            raw={"choices": [{"finish_reason": self.finish_reason}]})
        return Response(content="real final report", model="fake", tool_calls=[])


def test_one_empty_reply_is_nudged_not_accepted(hermetic_loop):
    provider = _EmptyThen(empties=1)
    out = core._run_loop(provider, "Fake", [Message(role="user", content="go")], "system", "go",
                         "task:t1:x", False, None, None, None, set(), set(), [], [], "scratch:t", {})
    assert out == "real final report"
    nudge = provider.seen_messages[1][-1]
    assert nudge.role == "user" and "empty" in nudge.content and "not a final answer" in nudge.content


def test_two_empty_replies_in_a_row_fail_the_run_with_the_reason(hermetic_loop):
    """The real case: 45 tool calls, then silence — and the task showed DONE
    with a 0-character result. It must fail, say why, and name the provider's
    finish reason when it has one."""
    provider = _EmptyThen(empties=2, finish_reason="length")
    with pytest.raises(RuntimeError) as ei:
        core._run_loop(provider, "Fake", [Message(role="user", content="go")], "system", "go",
                       "task:t1:x", False, None, None, None, set(), set(), [], [], "scratch:t", {})
    msg = str(ei.value)
    assert msg.startswith("stopped: the model returned an empty reply")
    assert "2 times in a row" in msg and "finish_reason=length" in msg
    assert "ran out of tool calls" not in msg
    assert len(provider.seen_messages) == 2  # stopped right there, not at the cap


def test_finish_reason_is_best_effort():
    class R:  # OpenAI-shaped
        raw = {"choices": [{"finish_reason": "length"}]}
    class S:  # Claude-shaped
        raw = {"stop_reason": "max_tokens"}
    class N:
        raw = None
    assert core._finish_reason(R()) == "length"
    assert core._finish_reason(S()) == "max_tokens"
    assert core._finish_reason(N()) == ""


def test_runner_marks_a_worker_that_returns_nothing_as_failed(monkeypatch):
    import os, time
    from orchestrator.tasks import runner
    from orchestrator.tasks.registry import TaskStatus

    def fake_core_run(request, voice=True, source=None, cancel_event=None,
                      thought_source=None, exclude_tools=None,
                      on_tool_start=None, on_tool_result=None, conversation_id=None):
        return "   "

    monkeypatch.setattr("orchestrator.core.run", fake_core_run)
    runner.set_event_sink(lambda *a, **k: None)
    try:
        task = runner.dispatch(title="empty-result probe", request="produce nothing", voice=True)
        deadline = time.time() + 10
        while not task.is_terminal() and time.time() < deadline:
            time.sleep(0.02)
        assert task.is_terminal()
        assert task.status == TaskStatus.FAILED
        assert "without producing any result" in (task.error or "")
    finally:
        runner.set_event_sink(runner._default_sink)
        dsn = os.environ.get("DATABASE_URL")
        if dsn:
            try:
                import psycopg
                with psycopg.connect(dsn) as conn:
                    conn.execute("DELETE FROM tasks WHERE pid = %s AND title = %s",
                                 (os.getpid(), "empty-result probe"))
            except Exception:
                pass


# ------------------------------------- the reload-defer marker covers the tail

def test_busy_marker_is_held_through_result_surfacing_not_just_core_run(monkeypatch):
    """Real incident: an auto-reload had been deferred for the whole 17-minute
    task ("1 task(s) still running"), then fired the instant the worker's
    core.run returned — before the result was persisted/announced — because
    busy_marker was held only for core.run, not the DONE/persist/emit tail.
    The reloader restarts only when busy_count(pid) <= 0, so the marker must
    stay >= 1 from task start until the terminal emit that speaks the result.
    """
    import os
    import time as _time
    from orchestrator import busy_marker
    from orchestrator.tasks import runner
    from orchestrator.tasks.registry import TaskStatus

    pid = os.getpid()
    during_core_run = {}
    at_terminal_emit = {}

    def fake_core_run(request, voice=True, source=None, cancel_event=None,
                      thought_source=None, exclude_tools=None,
                      on_tool_start=None, on_tool_result=None):
        # Task-level hold only here (this fake stands in for core.run, so it
        # does NOT add core.run's own marker the way the real one does).
        during_core_run["busy"] = busy_marker._count
        return "the captured API reference"

    real_emit = runner._emit_terminal

    def spy_emit(kind, task, source, conversation_id):
        # The moment the result is surfaced/spoken. core.run has already
        # returned here, so its own marker is gone — only the task-level hold
        # can keep this above zero.
        at_terminal_emit.setdefault(kind, busy_marker._count)
        return real_emit(kind, task, source, conversation_id)

    monkeypatch.setattr("orchestrator.core.run", fake_core_run)
    monkeypatch.setattr(runner, "_emit_terminal", spy_emit)
    runner.set_event_sink(lambda *a, **k: None)
    try:
        # Idle before dispatch. A previous test's worker can still be in its
        # finally (it returns once the task is marked FAILED/DONE, which is
        # before the marker is released), so let it finish first.
        deadline = _time.time() + 5
        while busy_marker.read(pid) != 0 and _time.time() < deadline:
            _time.sleep(0.02)
        assert busy_marker.read(pid) == 0
        task = runner.dispatch(title="capture probe", request="capture the API", voice=True)
        # Wait for the spy to record the terminal emit, NOT just for the status:
        # _run_task sets status=DONE (which flips is_terminal()) BEFORE it calls
        # _emit_terminal("done"), so a is_terminal()-only wait races ahead and
        # asserts on at_terminal_emit before the worker thread has emitted.
        deadline = _time.time() + 10
        while ("done" not in at_terminal_emit) and _time.time() < deadline:
            _time.sleep(0.02)
        assert task.status == TaskStatus.DONE
        assert during_core_run.get("busy", 0) >= 1, "the task-level hold is active during the worker's run"
        assert at_terminal_emit.get("done", 0) >= 1, \
            "marker must still be held while the result is being surfaced"
        # ...and released once the task is fully done (else reload never fires).
        deadline = _time.time() + 3
        while busy_marker._count != 0 and _time.time() < deadline:
            _time.sleep(0.02)
        assert busy_marker._count == 0
    finally:
        runner.set_event_sink(runner._default_sink)
        dsn = os.environ.get("DATABASE_URL")
        if dsn:
            try:
                import psycopg
                with psycopg.connect(dsn) as conn:
                    conn.execute("DELETE FROM tasks WHERE pid = %s AND title = %s",
                                 (os.getpid(), "capture probe"))
            except Exception:
                pass
