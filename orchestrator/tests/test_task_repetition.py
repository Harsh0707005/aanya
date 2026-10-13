"""Repeated-work notes (orchestrator/tasks/repetition.py)."""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator.tasks import repetition

requires_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")

_PID = 990_000_000 + os.getpid() % 1_000_000  # rows no live process owns


_TARGETS = ["alpha", "beta", "gamma", "delta", "epsilon"]


def _fake_embed(texts):
    """Deterministic stand-ins with the real shape: briefs of the same kind on
    different targets score ~0.83, an identical brief 1.0, other kinds ~0."""
    out = []
    for t in texts:
        v = [0.0] * 16
        if "monitor" in t:
            v[1] = 1.0
        elif "investigate" in t:
            v[0] = 1.0
            target = t.split()[-2]
            v[4 + _TARGETS.index(target)] = 0.45
        else:
            v[2] = 1.0
        out.append(v)
    return out


@pytest.fixture
def db(monkeypatch):
    import psycopg

    monkeypatch.setattr(repetition, "_embed_many", _fake_embed)
    monkeypatch.setattr(repetition.os, "getpid", lambda: _PID)
    conn = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
    from orchestrator.tasks import store

    store._connect().close()
    yield conn
    conn.execute("DELETE FROM actions WHERE source LIKE %s", (f"test-rep-{_PID}:%",))
    conn.execute("DELETE FROM tasks WHERE pid = %s", (_PID,))
    conn.close()


def _task(conn, local_id, title, request, *, minutes=0, calls=0, status="done"):
    src = f"test-rep-{_PID}:{local_id}"
    now = datetime.now(timezone.utc)
    conn.execute(
        "INSERT INTO tasks (pid, local_id, source, title, request, status, started_at, finished_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (_PID, local_id, src, title, request, status,
         now - timedelta(minutes=minutes) if minutes else None, now if minutes else None),
    )
    for _ in range(calls):
        conn.execute("INSERT INTO actions (tool_name, source, status) VALUES ('run_shell', %s, 'ok')", (src,))


@requires_db
def test_note_for_the_same_kind_of_expensive_work(db):
    for i, site in enumerate(["alpha", "beta", "gamma"]):
        _task(db, f"p{i}", f"investigate {site}", f"investigate the {site} site", minutes=60, calls=90)
    _task(db, "new", "investigate delta", "investigate the delta site", status="running")
    note = repetition.brief_note("new", "investigate delta", "investigate the delta site")
    assert note and note.startswith("[Repeated work]")
    assert "3 earlier tasks" in note and "90 tool calls" in note and "60 minutes" in note
    assert "script or tool that takes the target as an argument" in note


@requires_db
def test_no_note_for_a_job_repeating_on_purpose(db):
    for i in range(5):
        _task(db, f"m{i}", "email monitor", "check the inbox monitor", minutes=30, calls=40)
    _task(db, "new", "email monitor", "check the inbox monitor", status="running")
    assert repetition.brief_note("new", "email monitor", "check the inbox monitor") is None


@requires_db
def test_no_note_for_cheap_repeats_or_too_few(db):
    for i, site in enumerate(["alpha", "beta", "gamma"]):
        _task(db, f"p{i}", f"investigate {site}", f"investigate the {site} site", minutes=2, calls=3)
    _task(db, "new", "investigate delta", "investigate the delta site", status="running")
    assert repetition.brief_note("new", "investigate delta", "investigate the delta site") is None
    db.execute("DELETE FROM tasks WHERE pid = %s AND local_id IN ('p1','p2')", (_PID,))
    db.execute("UPDATE tasks SET started_at = now() - interval '90 minutes', finished_at = now() "
               "WHERE pid = %s AND local_id = 'p0'", (_PID,))
    assert repetition.brief_note("new", "investigate delta", "investigate the delta site") is None


@requires_db
def test_mentions_similar_tasks_running_now(db):
    for i, site in enumerate(["alpha", "beta", "gamma"]):
        _task(db, f"p{i}", f"investigate {site}", f"investigate the {site} site", minutes=60, calls=90)
    _task(db, "busy", "investigate epsilon", "investigate the epsilon site", status="running")
    _task(db, "new", "investigate delta", "investigate the delta site", status="running")
    note = repetition.brief_note("new", "investigate delta", "investigate the delta site")
    assert "running right now (investigate epsilon)" in note


def test_degrades_without_a_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert repetition.brief_note("t1", "x", "y") is None


def test_worker_gets_the_note_but_the_stored_request_is_unchanged(monkeypatch):
    import orchestrator.core as core
    from orchestrator.tasks import runner

    seen = {}
    monkeypatch.setattr(core, "run", lambda query, **kw: seen.setdefault("q", query) and "done")
    monkeypatch.setattr(repetition, "brief_note", lambda *a: "[Repeated work] reuse it")
    runner.set_event_sink(lambda *a, **k: None)
    try:
        task = runner.dispatch(title="investigate delta", request="investigate the delta site", voice=False)
        end = time.time() + 10
        while not task.is_terminal() and time.time() < end:
            time.sleep(0.02)
    finally:
        runner.set_event_sink(runner._default_sink)
    assert seen["q"].startswith("[Repeated work] reuse it")
    assert seen["q"].endswith("investigate the delta site")
    assert task.request == "investigate the delta site"
