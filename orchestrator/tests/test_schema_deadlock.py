"""A real, live deadlock: re-running multi-table schema DDL on every
connection created a lock-order race against ordinary queries.

Reported live: consolidation failed mid-task with
    deadlock detected
    Process A waits for AccessShareLock on relation 898025; blocked by B.
    Process B waits for AccessExclusiveLock on relation 898321; blocked by A.

Root cause: `_connect()` re-executed the full 13-table CREATE TABLE/ALTER
TABLE block on EVERY call (not once at startup), taking AccessExclusiveLock
on all 13 tables in a fixed order each time.
`exchanges_since_marker()` then queries `memory_state` before `exchanges`,
in one transaction — the opposite relative order from that DDL's own
`exchanges` (1st table) ... `memory_state` (13th, last table). A concurrent
`_connect()` racing that specific query pair is a textbook AB/BA cycle:
one side holds `exchanges` and wants `memory_state`, the other holds
`memory_state` and wants `exchanges`.

Fixed by running the DDL AT MOST ONCE per process (`_schema_ready`, guarded
by `_schema_lock` for concurrent threads), wrapped in a Postgres advisory
lock so even two SEPARATE processes racing their very first `_connect()`
call against a cold database can't collide with each other's DDL either.

Uses the real local Postgres — DDL-vs-DML lock ordering can't be
demonstrated against a fake. Skips cleanly if it isn't reachable, same
convention as test_conversations.py.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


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


@requires_db
def test_the_real_incident_is_reproducible_on_the_old_ddl_pattern():
    """Ground truth: replaying the OLD unconditional per-call DDL against the
    OLD query order deadlocks reliably against real Postgres — this is not a
    fluke, it's a deterministic lock-order bug. Uses the schema string
    directly (not _connect()) so this test's own truth doesn't depend on the
    fix under test."""
    import psycopg

    from orchestrator.memory import store

    dsn = os.environ["DATABASE_URL"]
    schema = store._SCHEMA
    barrier = threading.Barrier(2)
    errors: list[str] = []

    def ddl_side():
        conn = psycopg.connect(dsn)
        try:
            barrier.wait()
            with conn.cursor() as cur:
                cur.execute(schema)
            conn.commit()
        except Exception as exc:
            errors.append(str(exc))
            try:
                conn.rollback()
            except Exception:
                pass
        finally:
            conn.close()

    def query_side():
        conn = psycopg.connect(dsn)
        try:
            barrier.wait()
            with conn.cursor() as cur:
                cur.execute("SELECT consolidated_through_id FROM memory_state WHERE id = 1")
                cur.fetchone()
                cur.execute("SELECT id FROM exchanges WHERE id > %s LIMIT 1", (0,))
                cur.fetchall()
            conn.commit()
        except Exception as exc:
            errors.append(str(exc))
            try:
                conn.rollback()
            except Exception:
                pass
        finally:
            conn.close()

    t1 = threading.Thread(target=ddl_side)
    t2 = threading.Thread(target=query_side)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert not t1.is_alive() and not t2.is_alive(), "a thread hung — Postgres should resolve this within ~1s"
    assert any("deadlock" in e.lower() for e in errors), (
        f"expected the old pattern to reliably deadlock; got: {errors}"
    )


@requires_db
def test_the_fixed_connect_no_longer_deadlocks_in_the_same_race():
    """The exact same interleaving, through the real fixed store._connect()
    and store.exchanges_since_marker() — must never deadlock."""
    from orchestrator.memory import store

    store._connect()  # steady state: schema already ensured before the race
    assert store._schema_ready

    barrier = threading.Barrier(2)
    errors: list[str] = []

    def connect_side():
        barrier.wait()
        for _ in range(10):
            conn = store._connect()
            if conn:
                conn.close()

    def query_side():
        barrier.wait()
        for _ in range(10):
            try:
                store.exchanges_since_marker()
            except Exception as exc:
                errors.append(str(exc))

    t1 = threading.Thread(target=connect_side)
    t2 = threading.Thread(target=query_side)
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)
    assert not t1.is_alive() and not t2.is_alive(), "hung"
    assert errors == [], f"expected zero errors, got: {errors}"


@requires_db
def test_ddl_runs_at_most_once_per_process():
    """The actual mechanism, not just its absence of symptoms: schema DDL
    must not execute again once the process has already run it, even under
    concurrent load — this is what removes the race, not luck."""
    import psycopg

    from orchestrator.memory import store

    store._connect()
    assert store._schema_ready

    ddl_count = {"n": 0}
    real_execute = psycopg.Cursor.execute

    def spy(self, query, *a, **kw):
        text = query if isinstance(query, str) else str(query)
        if "CREATE TABLE" in text:
            ddl_count["n"] += 1
        return real_execute(self, query, *a, **kw)

    psycopg.Cursor.execute = spy
    try:
        barrier = threading.Barrier(3)

        def hammer():
            barrier.wait()
            for _ in range(15):
                conn = store._connect()
                if conn:
                    conn.close()

        threads = [threading.Thread(target=hammer) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        assert not any(t.is_alive() for t in threads)
    finally:
        psycopg.Cursor.execute = real_execute

    assert ddl_count["n"] == 0, f"DDL ran {ddl_count['n']} times after schema was already ensured"


def test_a_cold_process_still_ensures_schema_safely_against_a_racing_peer():
    """Two SEPARATE fresh processes (not threads) racing their very first
    _connect() against a cold module — the residual case the advisory lock
    exists for, since a per-process flag alone resets on every new process.
    Spawned as real subprocesses so 'fresh process' is genuine, not simulated.
    """
    if not _db_available():
        pytest.skip("DATABASE_URL not usable")

    worker = (
        "import sys, threading; "
        f"sys.path.insert(0, {REPO_ROOT!r}); "
        "import orchestrator.memory.store as store\n"
        "barrier = threading.Barrier(2)\n"
        "def a():\n"
        "    barrier.wait()\n"
        "    c = store._connect()\n"
        "    if c: c.close()\n"
        "def b():\n"
        "    barrier.wait()\n"
        "    store.exchanges_since_marker()\n"
        "t1 = threading.Thread(target=a); t2 = threading.Thread(target=b)\n"
        "t1.start(); t2.start()\n"
        "t1.join(timeout=10); t2.join(timeout=10)\n"
        "print('HUNG' if t1.is_alive() or t2.is_alive() else 'OK')\n"
    )
    for _ in range(4):
        result = subprocess.run(
            [sys.executable, "-c", worker], capture_output=True, text=True, timeout=20,
        )
        assert "deadlock" not in result.stderr.lower(), result.stderr
        assert result.stdout.strip() == "OK", f"stdout={result.stdout!r} stderr={result.stderr!r}"
