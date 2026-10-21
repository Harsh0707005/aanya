"""End-to-end tests for task resumability: runner.py persisting lifecycle
transitions into tasks/store.py, the orphan sweep, and the resume_task /
list_tasks / task_status tools built on top of it.

Real incident this exists for: a background task was killed by a process
restart mid-work; the new process had zero memory of it and, asked to check
on it, went off re-deriving context from scratch instead of just resuming.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from orchestrator.tasks import runner
from orchestrator.tasks import store as tasks_store
from orchestrator.tasks.registry import TaskRegistry


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


@pytest.fixture(autouse=True)
def _skip_review(monkeypatch):
    """These test task lifecycle/activity/thoughts, not the reviewer. Every task
    now ends with a review pass; neutralize it so it can't make a real provider
    call or alter the result here."""
    monkeypatch.setattr("orchestrator.tasks.review.review", lambda req, res: ("ok", "", ""))

@pytest.fixture(autouse=True)
def _isolated_task_registry(monkeypatch):
    """Same isolation as test_task_progress.py — runner._registry is a
    module-level singleton shared process-wide."""
    monkeypatch.setattr(runner, "_registry", TaskRegistry())
    monkeypatch.setattr(runner, "_orphan_sweep_done", True)  # opt in per-test below


@pytest.fixture
def cleanup_my_pid():
    """Delete every row this test process created, after the test."""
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


def _wait_for_terminal(task, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task.is_terminal():
            return
        time.sleep(0.02)
    pytest.fail("task never reached a terminal state")


@requires_db
def test_dispatch_persists_the_full_lifecycle(monkeypatch, cleanup_my_pid):
    monkeypatch.setattr("orchestrator.core.run", lambda *a, **k: "42")
    task = runner.dispatch(title="answer everything", request="what is the answer")
    _wait_for_terminal(task)

    row = tasks_store.find_by_local_id(task.id)
    assert row is not None
    assert row["pid"] == os.getpid()
    assert row["status"] == "done"
    assert row["result"] == "42"
    assert row["title"] == "answer everything"
    assert row["source"] == f"task:{task.id}:answer everything"


@requires_db
def test_dispatch_persists_a_failure(monkeypatch, cleanup_my_pid):
    def _boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr("orchestrator.core.run", _boom)
    task = runner.dispatch(title="will fail", request="do the thing")
    _wait_for_terminal(task)

    row = tasks_store.find_by_local_id(task.id)
    assert row["status"] == "failed"
    assert "kaboom" in row["error"]


@requires_db
def test_orphan_sweep_runs_once_on_first_dispatch(monkeypatch, cleanup_my_pid):
    monkeypatch.setattr(runner, "_orphan_sweep_done", False)
    calls = []
    monkeypatch.setattr(
        tasks_store, "mark_orphans_interrupted", lambda: (calls.append(1) or [])
    )
    # The sweep also archives stale interrupted rows — stub it so this test
    # can never touch (archive) real task history in the live database.
    archive_calls = []
    monkeypatch.setattr(
        tasks_store, "archive_stale_interrupted", lambda: (archive_calls.append(1) or [])
    )
    monkeypatch.setattr("orchestrator.core.run", lambda *a, **k: "ok")

    t1 = runner.dispatch(title="a", request="a")
    _wait_for_terminal(t1)
    t2 = runner.dispatch(title="b", request="b")
    _wait_for_terminal(t2)

    assert calls == [1], "the sweep must run exactly once per process, not once per dispatch"
    assert archive_calls == [1], "the stale-archive sweep rides the same once-per-process sweep"


@requires_db
def test_resume_task_pulls_prior_trail_and_dispatches_with_resumed_from(monkeypatch, cleanup_my_pid):
    from orchestrator import memory
    from orchestrator.tools.resume_task import _resume_task

    fake_pid = 9_555_555
    source = "task:t1:old work"
    origin_id = tasks_store.upsert(
        pid=fake_pid, local_id="t1", source=source, title="old work",
        request="finish the thing", status=tasks_store.INTERRUPTED,
    )
    memory.store.log_actions(
        None,
        [{"tool_name": "run_shell", "args_preview": "ls", "status": "ok",
          "result_preview": "file.txt", "duration_ms": 5}],
        source,
    )

    captured = {}

    def _fake_dispatch(*, title, request, voice, resumed_from):
        captured["title"] = title
        captured["request"] = request
        captured["resumed_from"] = resumed_from

        class _T:
            id = "t-resumed"

        return _T()

    monkeypatch.setattr(runner, "dispatch", _fake_dispatch)
    result = _resume_task(origin_id)

    assert "t-resumed" in result
    assert captured["resumed_from"] == origin_id
    assert "finish the thing" in captured["request"]  # original request preserved
    assert "run_shell" in captured["request"]  # prior trail included
    assert "INTERRUPTED" in captured["request"]
    assert "verify the CURRENT real state" in captured["request"]

    try:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid = %s", (fake_pid,))
                cur.execute("DELETE FROM actions WHERE source = %s", (source,))
            conn.commit()
    except Exception:
        pass


def test_resume_task_refuses_an_active_task(monkeypatch):
    from orchestrator.tools.resume_task import _resume_task

    monkeypatch.setattr(
        tasks_store, "get_task",
        lambda key: {"id": key, "status": "running", "title": "still going", "error": None, "result": None},
    )
    out = _resume_task(5)
    assert out.startswith("refused:")


def test_resume_task_reports_already_done(monkeypatch):
    from orchestrator.tools.resume_task import _resume_task

    monkeypatch.setattr(
        tasks_store, "get_task",
        lambda key: {"id": key, "status": "done", "title": "finished", "result": "the answer", "error": None},
    )
    out = _resume_task(5)
    assert "already completed" in out
    assert "the answer" in out


def test_resume_task_rejects_a_non_numeric_key():
    from orchestrator.tools.resume_task import _resume_task

    out = _resume_task("t1")
    assert out.startswith("error:")
    assert "numeric" in out


def test_resume_task_unknown_id():
    from orchestrator.tools.resume_task import _resume_task

    out = _resume_task(999999999)
    assert out.startswith("error:")


@requires_db
def test_list_tasks_shows_earlier_session_entries_but_not_this_ones(monkeypatch, cleanup_my_pid):
    from orchestrator.tools.list_tasks import _list_tasks

    other_pid = 9_666_666
    tasks_store.upsert(
        pid=other_pid, local_id="t1", source="s", title="from before",
        request="r", status=tasks_store.INTERRUPTED,
    )
    monkeypatch.setattr("orchestrator.core.run", lambda *a, **k: "done!")
    task = runner.dispatch(title="live one", request="r")
    _wait_for_terminal(task)

    out = _list_tasks()
    assert "live one" in out
    assert "from before" in out
    assert "From earlier sessions" in out
    assert "resume_task" in out  # nudge present for the interrupted entry

    try:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid = %s", (other_pid,))
            conn.commit()
    except Exception:
        pass


@requires_db
def test_task_status_falls_back_to_store_when_not_live(cleanup_my_pid):
    from orchestrator.tools.task_status import _task_status

    other_pid = 9_777_777
    row_id = tasks_store.upsert(
        pid=other_pid, local_id="t1", source="s", title="ghost task",
        request="r", status=tasks_store.INTERRUPTED,
    )
    out = _task_status("t1")
    assert "ghost task" in out
    assert "earlier session" in out
    assert f"task_key={row_id}" in out
    assert "resume_task" in out

    try:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid = %s", (other_pid,))
            conn.commit()
    except Exception:
        pass


def test_task_status_reports_nothing_found_when_truly_unknown(monkeypatch):
    from orchestrator.tools.task_status import _task_status

    monkeypatch.setattr(tasks_store, "find_by_local_id", lambda x: None)
    out = _task_status("does-not-exist-anywhere")
    assert out.startswith("error:")
