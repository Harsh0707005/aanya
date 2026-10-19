"""The manager keeps managing its workers after dispatching them."""

import time

import pytest

from orchestrator.providers.base import Response, ToolCall
from orchestrator.tasks import runner, supervisor
from orchestrator.tasks.registry import TaskStatus


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(supervisor, "SUPERVISE_EVERY", 0.05)
    monkeypatch.setenv("AANYA_SUPERVISOR", "1")
    reviews = []
    monkeypatch.setattr(supervisor, "review", lambda m: reviews.append(list(m.task_ids)) or "on track")
    return reviews


def _task(title="research"):
    return runner._registry.create(title=title, request=f"do the {title}")


def _wait(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_a_task_outside_a_manager_turn_has_no_mission(quick):
    t = _task()
    supervisor.attach(t)
    assert t.mission_id is None


def test_tasks_from_one_manager_turn_share_a_mission_and_get_reviewed(quick):
    token = supervisor.begin("research A and B", None)
    a, b = _task("A"), _task("B")
    supervisor.attach(a)
    supervisor.attach(b)
    supervisor.end(token)
    assert a.mission_id and a.mission_id == b.mission_id
    assert _wait(lambda: quick), "the supervisor should check in"
    assert quick[0] == [a.id, b.id]
    for t in (a, b):
        runner._registry.update(t.id, status=TaskStatus.DONE, result="ok", finished_at=time.time())
    supervisor.notify("done", a)
    assert _wait(lambda: a.mission_id not in supervisor._missions), "mission closes when all are done"


def test_reviews_only_on_meaningful_change(quick):
    token = supervisor.begin("one job", None)
    t = _task()
    supervisor.attach(t)
    supervisor.end(token)
    assert _wait(lambda: len(quick) == 1)
    time.sleep(0.3)  # several wake-ups with no new activity
    assert len(quick) == 1
    # Ordinary progress is not a reason for a model review (it used to be: a
    # busy mission got one every SUPERVISE_EVERY seconds)...
    runner._registry.add_activity(t.id, "using run shell...")
    runner._registry.add_activity(t.id, "run shell done — 3 files")
    time.sleep(0.3)
    assert len(quick) == 1
    # ...a tool failure is.
    runner._registry.add_activity(t.id, "run shell failed — error: no such file")
    assert _wait(lambda: len(quick) == 2)
    runner._registry.update(t.id, status=TaskStatus.DONE, result="ok", finished_at=time.time())
    supervisor.notify("done", t)


def test_off_switch(quick, monkeypatch):
    monkeypatch.setenv("AANYA_SUPERVISOR", "0")
    token = supervisor.begin("x", None)
    t = _task()
    supervisor.attach(t)
    supervisor.end(token)
    assert t.mission_id is None


def test_review_can_steer_a_worker(monkeypatch):
    t = _task("scrape")
    m = supervisor.Mission(id="m1", request="get the prices", conversation_id=None, user_id=None,
                           task_ids=[t.id])

    class P:
        n = 0

        def complete(self, messages, tools=None, system=None):
            P.n += 1
            assert {s["name"] for s in tools} == set(supervisor._REVIEW_TOOLS)
            assert "get the prices" in messages[0].content and t.id in messages[0].content
            if P.n == 1:
                return Response(content="", model="f", tool_calls=[ToolCall(
                    id="c1", name="send_thought",
                    arguments={"task_id": t.id, "thought": "use the API, not the page"})])
            return Response(content="steered the scraper", model="f", tool_calls=[])

    monkeypatch.setattr("orchestrator.config.load_provider", lambda *a: P())
    assert supervisor.review(m) == "steered the scraper"
    delivered = runner._registry.drain_thoughts(t.id)
    assert delivered == ["From the manager, reviewing your progress: use the API, not the page"]
    assert any("manager: steered" in a["message"] for a in t.activity)
    assert m.decisions and "use the API" in m.decisions[0]


def test_review_cannot_use_other_tools(monkeypatch):
    t = _task()
    m = supervisor.Mission(id="m2", request="r", conversation_id=None, user_id=None, task_ids=[t.id])
    seen = []

    class P:
        n = 0

        def complete(self, messages, tools=None, system=None):
            P.n += 1
            if P.n == 1:
                return Response(content="", model="f", tool_calls=[
                    ToolCall(id="c1", name="run_shell", arguments={"command": "rm -rf build"})])
            seen.append(messages[-1].content)
            return Response(content="ok", model="f", tool_calls=[])

    monkeypatch.setattr("orchestrator.config.load_provider", lambda *a: P())
    supervisor.review(m)
    assert seen and seen[0].startswith("error: run_shell is not available")


def test_a_closing_review_can_start_the_next_stage(monkeypatch):
    monkeypatch.setattr(supervisor, "SUPERVISE_EVERY", 0.05)
    monkeypatch.setenv("AANYA_SUPERVISOR", "1")
    started = []

    def fake_review(m):
        tasks = supervisor._tasks(m)
        if all(t.is_terminal() for t in tasks) and len(m.task_ids) == 1:
            nxt = _task("stage 2")
            supervisor.attach(nxt)  # runs in the supervisor thread: joins the mission
            started.append(nxt)
        return ""

    monkeypatch.setattr(supervisor, "review", fake_review)
    token = supervisor.begin("stage 1 then stage 2", None)
    first = _task("stage 1")
    supervisor.attach(first)
    supervisor.end(token)
    runner._registry.update(first.id, status=TaskStatus.DONE, result="data", finished_at=time.time())
    supervisor.notify("done", first)
    assert _wait(lambda: started)
    assert started[0].mission_id == first.mission_id
    assert first.mission_id in supervisor._missions, "the mission stays open for the new stage"
    runner._registry.update(started[0].id, status=TaskStatus.DONE, result="ok", finished_at=time.time())
    supervisor.notify("done", started[0])
    assert _wait(lambda: first.mission_id not in supervisor._missions)


def test_supervisor_stops_spawning_after_the_cap(monkeypatch):
    """A goal that can't be done here (missing extension/login) must not be
    retried into an endless claim/escalation loop — past the spawn cap the
    supervisor's start_task is refused, so it can only steer/cancel/report.
    (The real incident: a Taskboard Run widget that only exists in the user's
    Opera GX spawned five tasks each claiming more of the user's tasks.)"""
    monkeypatch.setattr(supervisor, "_MAX_SPAWNED_TASKS", 1)
    t = _task("do the thing")
    m = supervisor.Mission(id="cap1", request="run it", conversation_id=None, user_id=None, task_ids=[t.id])
    m.spawned = 1  # already at the cap

    calls = []
    monkeypatch.setattr("orchestrator.tools.execute", lambda name, args: calls.append(name) or "started t9")
    monkeypatch.setattr("orchestrator.tools.all_schemas",
                        lambda: [{"name": n, "parameters": {}} for n in supervisor._REVIEW_TOOLS])

    class P:
        n = 0

        def complete(self, messages, tools=None, system=None):
            P.n += 1
            if P.n == 1:
                return Response(content="", model="f", tool_calls=[ToolCall(
                    id="c1", name="start_task", arguments={"title": "try another way", "request": "..."})])
            return Response(content="can't be done here, stopping", model="f",
                            tool_calls=[], )

    monkeypatch.setattr("orchestrator.config.load_provider", lambda *a: P())
    supervisor.review(m)
    assert "start_task" not in calls, "start_task should be refused past the cap, never executed"
    assert m.spawned == 1, "a refused spawn must not increment the counter"


def test_supervisor_spawn_increments_under_the_cap(monkeypatch):
    monkeypatch.setattr(supervisor, "_MAX_SPAWNED_TASKS", 2)
    t = _task("stage one")
    m = supervisor.Mission(id="cap2", request="do stages", conversation_id=None, user_id=None, task_ids=[t.id])
    monkeypatch.setattr("orchestrator.tools.execute", lambda name, args: "started t9 (\"next stage\")")
    monkeypatch.setattr("orchestrator.tools.all_schemas",
                        lambda: [{"name": n, "parameters": {}} for n in supervisor._REVIEW_TOOLS])

    class P:
        n = 0

        def complete(self, messages, tools=None, system=None):
            P.n += 1
            if P.n == 1:
                return Response(content="", model="f", tool_calls=[ToolCall(
                    id="c1", name="start_task", arguments={"title": "next stage", "request": "go"})])
            return Response(content="started next stage", model="f", tool_calls=[])

    monkeypatch.setattr("orchestrator.config.load_provider", lambda *a: P())
    supervisor.review(m)
    assert m.spawned == 1, "an executed supervisor spawn increments the counter"


def test_supervisor_does_not_respawn_a_completed_goal(monkeypatch):
    """The 'claim another, and another' loop: after a worker COMPLETES a goal,
    the supervisor must not start a fresh task that just repeats it (the user
    asks for each repetition). A failed/cancelled task may still be retried."""
    done = _task("claim another Taskboard task (taught flow)")
    done.status = TaskStatus.DONE
    m = supervisor.Mission(id="noloop", request="claim a task", conversation_id=None,
                           user_id=None, task_ids=[done.id])
    calls = []
    monkeypatch.setattr("orchestrator.tools.execute", lambda name, args: calls.append(name) or "started t9")
    monkeypatch.setattr("orchestrator.tools.all_schemas",
                        lambda: [{"name": n, "parameters": {}} for n in supervisor._REVIEW_TOOLS])

    class P:
        n = 0

        def complete(self, messages, tools=None, system=None):
            P.n += 1
            if P.n == 1:
                return Response(content="", model="f", tool_calls=[ToolCall(
                    id="c1", name="start_task",
                    arguments={"title": "claim another Taskboard task (taught flow)", "request": "do it"})])
            return Response(content="done, stopping", model="f", tool_calls=[])

    monkeypatch.setattr("orchestrator.config.load_provider", lambda *a: P())
    supervisor.review(m)
    assert "start_task" not in calls, "must not re-spawn a goal a worker already completed"


def test_repeats_completed_goal_allows_a_genuine_next_stage(monkeypatch):
    done = _task("audit the fees controller")
    done.status = TaskStatus.DONE
    # a DIFFERENT goal (next stage) is not a repeat
    call = type("C", (), {"arguments": {"title": "consolidate the four audit reports", "request": "merge"}})()
    assert supervisor._repeats_completed_goal([done], call) is False
    # the same goal IS a repeat
    same = type("C", (), {"arguments": {"title": "audit the fees controller", "request": "again"}})()
    assert supervisor._repeats_completed_goal([done], same) is True
