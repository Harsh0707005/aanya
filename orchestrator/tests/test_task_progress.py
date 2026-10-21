"""Tests for live task progress visibility: the activity log on Task/
TaskRegistry, the progress ContextVar that tells task_progress which task
it's running inside, and runner._run_task's automatic activity logging via
the on_tool_start/on_tool_result hooks.
"""

import os
import time

import pytest

from orchestrator.tasks import progress as task_progress
from orchestrator.tasks import runner
from orchestrator.tasks.registry import TaskRegistry, TaskStatus


@pytest.fixture(autouse=True)
def _skip_review(monkeypatch):
    """These test task lifecycle/activity/thoughts, not the reviewer. Every task
    now ends with a review pass; neutralize it so it can't make a real provider
    call or alter the result here."""
    monkeypatch.setattr("orchestrator.tasks.review.review", lambda req, res: ("ok", "", ""))

@pytest.fixture(autouse=True)
def _isolated_task_registry(monkeypatch):
    """runner._registry is a module-level singleton shared by the whole
    process (including other test files, e.g. test_server.py's /tasks
    endpoint). Swap in a fresh one so tests that go through runner.dispatch/
    runner.registry() don't leak tasks into unrelated tests.

    A couple of tests below call the real runner.dispatch(), which (since
    tasks/store.py started shadowing task lifecycle into Postgres) also
    writes a durable row under this process's pid if DATABASE_URL happens to
    be set — clean those up too, so running this file with a real DB
    configured doesn't leave test debris in real task history."""
    monkeypatch.setattr(runner, "_registry", TaskRegistry())
    yield
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid = %s", (os.getpid(),))
            conn.commit()
    except Exception:
        pass


# ---------------- TaskRegistry.add_activity ----------------


def test_add_activity_appends_and_updates_current_step():
    reg = TaskRegistry()
    task = reg.create(title="t", request="r")
    assert reg.add_activity(task.id, "step one")
    assert reg.add_activity(task.id, "step two")
    s = task.summary()
    assert s["current_step"] == "step two"
    messages = [a["message"] for a in s["recent_activity"]]
    assert messages == ["step one", "step two"]


def test_add_activity_unknown_task_returns_false():
    reg = TaskRegistry()
    assert reg.add_activity("does-not-exist", "hello") is False


def test_add_activity_empty_message_is_a_noop():
    reg = TaskRegistry()
    task = reg.create(title="t", request="r")
    assert reg.add_activity(task.id, "   ") is False
    assert task.summary()["current_step"] is None


def test_activity_log_is_capped():
    reg = TaskRegistry()
    task = reg.create(title="t", request="r")
    from orchestrator.tasks.registry import _MAX_ACTIVITY

    for i in range(_MAX_ACTIVITY + 10):
        reg.add_activity(task.id, f"step {i}")
    s = task.summary()
    assert len(s["recent_activity"]) == _MAX_ACTIVITY
    # Oldest entries dropped, newest kept, in order.
    assert s["recent_activity"][0]["message"] == "step 10"
    assert s["recent_activity"][-1]["message"] == f"step {_MAX_ACTIVITY + 9}"
    assert s["current_step"] == f"step {_MAX_ACTIVITY + 9}"


def test_summary_with_no_activity_reports_none_and_empty_list():
    reg = TaskRegistry()
    task = reg.create(title="t", request="r")
    s = task.summary()
    assert s["current_step"] is None
    assert s["recent_activity"] == []


def test_activity_survives_terminal_status():
    """A task's last known activity must still be visible after it finishes —
    not just its final result/error."""
    reg = TaskRegistry()
    task = reg.create(title="t", request="r")
    reg.add_activity(task.id, "using run_shell...")
    reg.update(task.id, status=TaskStatus.DONE, result="42", finished_at=time.time())
    s = task.summary()
    assert s["status"] == "done"
    assert s["current_step"] == "using run_shell..."


def test_add_activity_is_thread_safe_under_concurrent_writers():
    import threading

    reg = TaskRegistry()
    task = reg.create(title="t", request="r")

    def _writer(n):
        for i in range(50):
            reg.add_activity(task.id, f"w{n}-{i}")

    threads = [threading.Thread(target=_writer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # No crash, no lost/corrupted structure, and the cap still held exactly.
    from orchestrator.tasks.registry import _MAX_ACTIVITY

    assert len(task.activity) == _MAX_ACTIVITY


# ---------------- progress ContextVar ----------------


def test_progress_context_defaults_to_none():
    assert task_progress.current_task_id() is None


def test_progress_context_set_and_get():
    task_progress.set_current("t7")
    try:
        assert task_progress.current_task_id() == "t7"
    finally:
        task_progress.set_current(None)


# ---------------- runner._run_task automatic activity logging ----------------


def _wait_for_terminal(task, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task.is_terminal():
            return True
        time.sleep(0.01)
    return False


def test_run_task_logs_activity_automatically(monkeypatch):
    """Even with zero worker cooperation, every tool call a fake core.run makes
    should show up in the task's activity log — this is the primary mechanism,
    task_progress is only the optional enrichment on top."""

    def fake_core_run(request, voice=True, source=None, cancel_event=None,
                       thought_source=None, exclude_tools=None,
                       on_tool_start=None, on_tool_result=None):
        on_tool_start("run_shell")
        on_tool_result("run_shell", "ok: did the thing")
        on_tool_start("web_search")
        on_tool_result("web_search", "error: rate limited")
        return "final answer"

    monkeypatch.setattr("orchestrator.core.run", fake_core_run)

    events = []
    runner.set_event_sink(lambda kind, task, detail="": events.append((kind, detail)))
    try:
        task = runner.dispatch(title="probe", request="do the thing", voice=True)
        assert _wait_for_terminal(task)
        assert task.status == TaskStatus.DONE
        assert task.result == "final answer"

        messages = [a["message"] for a in task.activity]
        assert any("using run shell" in m for m in messages)
        assert any("run shell done" in m and "did the thing" in m for m in messages)
        assert any("using web search" in m for m in messages)
        assert any("web search failed" in m and "rate limited" in m for m in messages)

        # Exactly one tool_failed event for the first (and only) failure.
        assert [d for k, d in events if k == "tool_failed"] == ["web_search"]
    finally:
        runner.set_event_sink(runner._default_sink)


def test_run_task_sets_progress_context_for_task_progress_tool(monkeypatch):
    """While the worker is executing, task_progress.current_task_id() must
    resolve to the running task's id — that's what lets the task_progress
    tool find the right task to append to."""
    seen = {}

    def fake_core_run(request, voice=True, source=None, cancel_event=None,
                       thought_source=None, exclude_tools=None,
                       on_tool_start=None, on_tool_result=None):
        seen["task_id"] = task_progress.current_task_id()
        return "done"

    monkeypatch.setattr("orchestrator.core.run", fake_core_run)

    task = runner.dispatch(title="probe2", request="do the thing", voice=True)
    assert _wait_for_terminal(task)
    assert seen["task_id"] == task.id
