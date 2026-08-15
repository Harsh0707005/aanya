"""Tests for the durable task shadow store (orchestrator.tasks.store).

Uses the real Postgres when DATABASE_URL is set; skips cleanly without it.
Every row this file creates uses a fake pid far outside any real process id
range, so teardown can delete precisely those rows without touching real
task history.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from orchestrator.tasks import store as tasks_store

_FAKE_PID_BASE = 9_000_000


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


@pytest.fixture
def fake_pid():
    """A fake, deterministically-tagged pid for this test's rows, cleaned up
    after (matches other tests' marker-and-delete pattern, but keyed on pid
    since that's this table's natural, already-unique-per-run identity)."""
    pid = _FAKE_PID_BASE + os.getpid() % 100000
    yield pid
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid >= %s", (_FAKE_PID_BASE,))
            conn.commit()
    except Exception:
        pass


def _dead_pid() -> int:
    """A real pid guaranteed to be dead: spawn a subprocess and wait for it
    to exit, so os.kill(pid, 0) reliably raises ProcessLookupError."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    return proc.pid


@requires_db
def test_upsert_creates_then_updates_by_pid_and_local_id(fake_pid):
    first_id = tasks_store.upsert(
        pid=fake_pid, local_id="t1", source="task:t1:demo", title="demo",
        request="do the thing", status="queued",
    )
    assert first_id is not None

    second_id = tasks_store.upsert(
        pid=fake_pid, local_id="t1", source="task:t1:demo", title="demo",
        request="do the thing", status="running",
    )
    assert second_id == first_id, "same (pid, local_id) must update the same row, not insert a new one"

    row = tasks_store.get_task(first_id)
    assert row["status"] == "running"
    assert row["title"] == "demo"


@requires_db
def test_upsert_never_overwrites_started_at_once_set(fake_pid):
    tasks_store.upsert(
        pid=fake_pid, local_id="t1", source="s", title="t", request="r",
        status="running", started_at="2026-01-01T00:00:00+00:00",
    )
    tasks_store.upsert(
        pid=fake_pid, local_id="t1", source="s", title="t", request="r",
        status="done", started_at="2026-06-01T00:00:00+00:00",
    )
    row = tasks_store.find_by_local_id("t1")
    assert row["pid"] == fake_pid
    assert row["started_at"].year == 2026 and row["started_at"].month == 1, (
        "a later upsert's started_at must not clobber the original start time"
    )


@requires_db
def test_resumed_from_is_set_on_insert_and_not_cleared_by_later_updates(fake_pid):
    origin_id = tasks_store.upsert(
        pid=fake_pid, local_id="t1", source="s", title="original", request="r",
        status="interrupted",
    )
    resumer_id = tasks_store.upsert(
        pid=fake_pid, local_id="t2", source="s2", title="resume", request="r",
        status="queued", resumed_from=origin_id,
    )
    tasks_store.upsert(
        pid=fake_pid, local_id="t2", source="s2", title="resume", request="r",
        status="done",
    )
    row = tasks_store.get_task(resumer_id)
    assert row["resumed_from"] == origin_id


@requires_db
def test_recent_tasks_orders_newest_first(fake_pid):
    tasks_store.upsert(pid=fake_pid, local_id="t1", source="s1", title="first", request="r", status="done")
    tasks_store.upsert(pid=fake_pid, local_id="t2", source="s2", title="second", request="r", status="done")
    rows = tasks_store.recent_tasks(limit=10)
    mine = [r for r in rows if r["pid"] == fake_pid]
    assert [r["title"] for r in mine] == ["second", "first"]


@requires_db
def test_find_by_local_id_returns_most_recent_match(fake_pid):
    tasks_store.upsert(pid=fake_pid, local_id="dup", source="s", title="older", request="r", status="done")
    tasks_store.upsert(pid=fake_pid + 1, local_id="dup", source="s", title="newer", request="r", status="done")
    row = tasks_store.find_by_local_id("dup")
    assert row["title"] == "newer"
    # Clean up the second pid too (outside the fixture's own pid).
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tasks WHERE pid = %s", (fake_pid + 1,))
        conn.commit()


@requires_db
def test_mark_orphans_interrupted_only_touches_dead_pids():
    dead = _dead_pid()
    alive = os.getpid()
    dead_id = tasks_store.upsert(
        pid=dead, local_id="t1", source="s", title="orphaned", request="r", status="running",
    )
    alive_id = tasks_store.upsert(
        pid=alive, local_id="t99", source="s", title="still-mine", request="r", status="running",
    )
    done_under_dead_id = tasks_store.upsert(
        pid=dead, local_id="t2", source="s", title="finished-before-dying", request="r", status="done",
    )
    try:
        interrupted = tasks_store.mark_orphans_interrupted()
        interrupted_ids = {row["id"] for row in interrupted}
        assert dead_id in interrupted_ids
        assert alive_id not in interrupted_ids, "a task under THIS process's own pid must never be swept"
        assert done_under_dead_id not in interrupted_ids, "a terminal task must not be marked interrupted"

        assert tasks_store.get_task(dead_id)["status"] == tasks_store.INTERRUPTED
        assert tasks_store.get_task(alive_id)["status"] == "running"
        assert tasks_store.get_task(done_under_dead_id)["status"] == "done"
    finally:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid = %s", (dead,))
                cur.execute("DELETE FROM tasks WHERE pid = %s AND local_id = %s", (alive, "t99"))
            conn.commit()


def test_degrades_cleanly_without_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert tasks_store.upsert(
        pid=1, local_id="t1", source="s", title="t", request="r", status="queued",
    ) is None
    assert tasks_store.recent_tasks() == []
    assert tasks_store.get_task(1) is None
    assert tasks_store.find_by_local_id("t1") is None
    assert tasks_store.mark_orphans_interrupted() == []
