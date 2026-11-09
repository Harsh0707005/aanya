"""A module's schema DDL runs once per code version, not once per process
(db.schema_current / mark_schema_current). Real scratch Postgres."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time

import pytest

from orchestrator import db, logging_store
from orchestrator.memory import consolidate, store
from orchestrator.workflows import capture

requires_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")
_DDL = re.compile(r"^\s*(CREATE|ALTER|DO\b)", re.I | re.M)


def _ddl_statements_during(monkeypatch, fn):
    import psycopg

    seen: list[str] = []
    real = psycopg.Cursor.execute

    def spy(self, query, params=None, *a, **k):
        q = query if isinstance(query, str) else str(query)
        if _DDL.search(q):
            seen.append(q.strip()[:60])
        return real(self, query, params, *a, **k)

    monkeypatch.setattr(psycopg.Cursor, "execute", spy)
    fn()
    monkeypatch.setattr(psycopg.Cursor, "execute", real)
    return seen


def _touch(mod):
    conn = db.connect(os.environ["DATABASE_URL"])
    try:
        mod._ensure_schema(conn)
        conn.commit()
    finally:
        conn.close()


@requires_db
@pytest.mark.parametrize("mod", [store, logging_store])
def test_ddl_runs_once_per_fingerprint_then_never_per_process(monkeypatch, mod):
    # a "new process": the in-process flag is clear and the stored fingerprint
    # may or may not match
    monkeypatch.setattr(mod, "_schema_ready", False)
    _touch(mod)
    assert mod._schema_ready is True
    # another new process with the SAME code: no DDL at all
    monkeypatch.setattr(mod, "_schema_ready", False)
    ddl = _ddl_statements_during(monkeypatch, lambda: _touch(mod))
    assert ddl == [], ddl
    assert mod._schema_ready is True
    # the code changed (different fingerprint): the DDL runs again, once
    conn = db.connect(os.environ["DATABASE_URL"])
    with conn.cursor() as cur:
        cur.execute("UPDATE schema_applied SET fingerprint = 'stale' WHERE module = %s", (mod.__name__,))
    conn.commit()
    conn.close()
    monkeypatch.setattr(mod, "_schema_ready", False)
    ddl = _ddl_statements_during(monkeypatch, lambda: _touch(mod))
    assert ddl, "a changed fingerprint must re-run the schema"
    monkeypatch.setattr(mod, "_schema_ready", False)
    assert _ddl_statements_during(monkeypatch, lambda: _touch(mod)) == []


def test_fingerprint_changes_with_code_and_mode(monkeypatch, tmp_path):
    f = tmp_path / "m.py"
    f.write_text("a = 1\n")
    one = db.schema_fingerprint(str(f))
    assert one == db.schema_fingerprint(str(f))
    f.write_text("a = 2\n")
    assert db.schema_fingerprint(str(f)) != one
    f.write_text("a = 1\n")
    from orchestrator import deployment

    orig = deployment.is_production
    monkeypatch.setattr(deployment, "is_production", lambda: not orig())
    assert db.schema_fingerprint(str(f)) != one


@requires_db
def test_marker_read_releases_memory_state_before_reading_exchanges(monkeypatch):
    """The AB/BA half on the read side: memory_state is read in its own
    transaction, so no lock on it is held while waiting on exchanges."""
    import psycopg

    order: list[str] = []
    real_exec, real_commit = psycopg.Cursor.execute, psycopg.Connection.commit

    def exec_spy(self, query, params=None, *a, **k):
        q = query if isinstance(query, str) else str(query)
        if "FROM memory_state" in q:
            order.append("memory_state")
        elif "FROM exchanges" in q:
            order.append("exchanges")
        return real_exec(self, query, params, *a, **k)

    def commit_spy(self):
        order.append("commit")
        return real_commit(self)

    monkeypatch.setattr(psycopg.Cursor, "execute", exec_spy)
    monkeypatch.setattr(psycopg.Connection, "commit", commit_spy)
    store.exchanges_since_marker()
    assert order[:3] == ["memory_state", "commit", "exchanges"]


def test_consolidation_spawns_one_child_at_a_time(monkeypatch):
    spawned: list = []

    class Child:
        def __init__(self):
            self.done = False

        def poll(self):
            return 0 if self.done else None

    def fake_popen(*a, **k):
        c = Child()
        spawned.append(c)
        return c

    monkeypatch.setattr(consolidate.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(consolidate, "_last_child", None)
    monkeypatch.setattr(consolidate, "_last_spawn_at", 0.0)
    for _ in range(30):
        consolidate.trigger_background_consolidation()
    assert len(spawned) == 1, "a burst of turns must not become a burst of processes"
    spawned[0].done = True
    consolidate.trigger_background_consolidation()
    assert len(spawned) == 1, "and not within the minimum gap even once it finished"
    monkeypatch.setattr(consolidate, "_last_spawn_at", time.monotonic() - 3600)
    consolidate.trigger_background_consolidation()
    assert len(spawned) == 2


def test_capture_keeps_at_most_two_children(monkeypatch):
    spawned: list = []

    class Child:
        done = False

        def poll(self):
            return 0 if self.done else None

    monkeypatch.setattr(capture.subprocess, "Popen", lambda *a, **k: spawned.append(Child()) or spawned[-1])
    monkeypatch.setattr(capture, "_children", [])
    for i in range(10):
        capture.trigger_background_capture(100 + i)
    assert len(spawned) == 2
    spawned[0].done = True
    capture.trigger_background_capture(200)
    assert len(spawned) == 3
