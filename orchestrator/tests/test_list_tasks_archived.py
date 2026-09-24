"""list_tasks' treatment of archived (auto-closed stale) tasks.

Real Postgres when DATABASE_URL is set; skips cleanly without it. Rows use a
fake pid far outside any real process id range so teardown touches only them.
"""

from __future__ import annotations

import os

import pytest

from orchestrator.tasks import runner
from orchestrator.tasks import store as tasks_store
from orchestrator.tools import list_tasks

from .test_tasks_store import _FAKE_PID_BASE, requires_db


@pytest.fixture
def rows(monkeypatch):
    monkeypatch.setattr(runner, "tasks_for_caller", lambda: [])
    pid = _FAKE_PID_BASE + 5 + os.getpid() % 100000
    recent = tasks_store.upsert(
        pid=pid, local_id="t1", source="s", title="zz-recent-interrupted", request="r", status="interrupted",
    )
    old = tasks_store.upsert(
        pid=pid, local_id="t2", source="s", title="zz-ancient-archived", request="r", status="interrupted",
    )
    # Closed explicitly rather than via the age sweep: a backdated row would
    # sort behind real archived history and fall outside list_tasks' window,
    # and this test must not depend on (or touch) what's really in the table.
    ok, msg = tasks_store.archive_task(old, reason="auto-archived as stale: zz-fixture reason")
    assert ok, msg
    yield recent, old
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tasks WHERE pid = %s", (pid,))
        conn.commit()


@requires_db
def test_default_hides_archived_but_keeps_recent_interrupted_and_a_pointer(rows):
    text = list_tasks._list_tasks()
    assert "zz-ancient-archived" not in text
    assert "zz-recent-interrupted" in text
    assert "use resume_task" in text
    assert "include_archived=true" in text


@requires_db
def test_include_archived_shows_them_as_closed_not_pending(rows):
    text = list_tasks._list_tasks(include_archived=True)
    line = next(l for l in text.splitlines() if "zz-ancient-archived" in l)
    assert "archived/closed, NOT pending" in line
    assert "zz-fixture reason" in line
    assert "use resume_task to continue it" not in line
    assert "include_archived=true" not in text
