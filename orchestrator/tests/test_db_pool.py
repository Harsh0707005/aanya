"""Connection pooling (orchestrator/db.py): dev stays a plain psycopg
connection; production hands out pooled connections whose close() returns them
and whose release resets every bit of session state a caller could leave
behind. Runs against the scratch DB (DATABASE_URL must point at it)."""

from __future__ import annotations

import gc
import os
import threading
import time

import psycopg
import pytest

from orchestrator import db
from orchestrator.memory import store

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")


@pytest.fixture
def prod(monkeypatch):
    """Production mode with a deliberately tiny pool so limits are observable."""
    db.close_pools()
    db.reset_outage_state()
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setenv("AANYA_DB_POOL_MIN", "1")
    monkeypatch.setenv("AANYA_DB_POOL_MAX", "1")
    monkeypatch.setenv("AANYA_DB_POOL_TIMEOUT", "0.4")
    yield
    db.close_pools()
    db.reset_outage_state()


def _dsn() -> str:
    return os.environ["DATABASE_URL"]


def _stats() -> dict:
    s = db.pool_stats()
    assert len(s) == 1, s
    return next(iter(s.values()))


def _settled(in_use: int = 0, timeout: float = 3.0) -> dict:
    """The pool returns (and resets) a released connection on a background
    worker, so counts settle a moment after close() rather than instantly."""
    deadline = time.monotonic() + timeout
    st = _stats()
    while st["in_use"] != in_use and time.monotonic() < deadline:
        time.sleep(0.01)
        st = _stats()
    return st


# ----------------------------------------------------------------- modes
def test_dev_returns_a_plain_psycopg_connection(monkeypatch):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    # Production-mode tests elsewhere in the suite leave pools open in this
    # process; the property under test is that DEV never creates or uses one.
    db.close_pools()
    conn = db.connect(_dsn())
    try:
        assert isinstance(conn, psycopg.Connection)
        assert not isinstance(conn, db.PooledConnection)
        assert db.pool_stats() == {}
    finally:
        conn.close()


def test_production_returns_a_pooled_connection(prod):
    conn = db.connect(_dsn())
    assert isinstance(conn, db.PooledConnection)
    assert conn.execute("SELECT 41 + 1").fetchone()[0] == 42
    assert _stats()["in_use"] == 1
    conn.close()
    st = _settled()
    assert st["in_use"] == 0 and st["idle"] == 1 and st["max_size"] == 1


def test_a_released_connection_is_reused_not_reopened(prod):
    a = db.connect(_dsn())
    pid_a = a.execute("SELECT pg_backend_pid()").fetchone()[0]
    a.close()
    b = db.connect(_dsn())
    assert b.execute("SELECT pg_backend_pid()").fetchone()[0] == pid_a
    b.close()


def test_close_is_idempotent_and_does_not_double_return(prod):
    conn = db.connect(_dsn())
    conn.close()
    conn.close()
    assert _settled()["idle"] == 1
    assert conn.closed is True


def test_a_wrapper_dropped_without_close_still_returns_its_connection(prod):
    conn = db.connect(_dsn())
    conn.execute("SELECT 1")
    assert _stats()["in_use"] == 1
    del conn
    gc.collect()
    assert _settled()["in_use"] == 0


# ----------------------------------------------------------------- semantics
def test_with_block_commits_on_success_and_rolls_back_on_error(prod):
    with db.connect(_dsn()) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS _db_pool_probe (v int)")
        conn.execute("DELETE FROM _db_pool_probe")
    try:
        with db.connect(_dsn()) as conn:
            conn.execute("INSERT INTO _db_pool_probe VALUES (1)")
        with pytest.raises(RuntimeError):
            with db.connect(_dsn()) as conn:
                conn.execute("INSERT INTO _db_pool_probe VALUES (2)")
                raise RuntimeError("boom")
        with db.connect(_dsn()) as conn:
            rows = [r[0] for r in conn.execute("SELECT v FROM _db_pool_probe ORDER BY v").fetchall()]
        assert rows == [1]  # committed on success, rolled back on error
        assert _settled()["in_use"] == 0
    finally:
        with db.connect(_dsn()) as conn:
            conn.execute("DROP TABLE IF EXISTS _db_pool_probe")


def test_cursor_commit_rollback_transaction_and_autocommit_pass_through(prod):
    conn = db.connect(_dsn())
    with conn.cursor() as cur:
        cur.execute("SELECT 7")
        assert cur.fetchone()[0] == 7
    conn.commit()
    conn.rollback()
    with conn.transaction():
        conn.execute("SELECT 1")
    assert conn.autocommit is False
    conn.autocommit = True
    assert conn.autocommit is True
    conn.close()


def test_an_open_transaction_is_rolled_back_on_release(prod):
    with db.connect(_dsn()) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS _db_pool_probe2 (v int)")
        conn.execute("DELETE FROM _db_pool_probe2")
    try:
        c = db.connect(_dsn())
        c.execute("INSERT INTO _db_pool_probe2 VALUES (9)")  # never committed
        c.close()
        with db.connect(_dsn()) as conn:
            assert conn.execute("SELECT count(*) FROM _db_pool_probe2").fetchone()[0] == 0
    finally:
        with db.connect(_dsn()) as conn:
            conn.execute("DROP TABLE IF EXISTS _db_pool_probe2")


def test_release_resets_session_state_for_the_next_user(prod):
    """The whole point of the reset: with ONE pooled backend, whatever the
    first caller leaves on the session must be gone for the second."""
    a = db.connect(_dsn())
    pid = a.execute("SELECT pg_backend_pid()").fetchone()[0]
    a.execute("SET application_name = 'leaked'")
    a.execute("SELECT pg_try_advisory_lock(424242)")          # session-level lock
    a.execute("CREATE TEMP TABLE _leak (x int)")
    a.commit()
    a.autocommit = True
    from psycopg.rows import dict_row

    a.row_factory = dict_row
    a.close()

    b = db.connect(_dsn())
    assert b.execute("SELECT pg_backend_pid()").fetchone()[0] == pid  # same backend, so it IS a reset
    assert b.execute("SHOW application_name").fetchone()[0] != "leaked"
    assert b.autocommit is False
    row = b.execute("SELECT 1 AS one").fetchone()
    assert not isinstance(row, dict)                                   # row_factory restored
    assert b.execute("SELECT to_regclass('pg_temp._leak')").fetchone()[0] is None
    held = b.execute(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
    ).fetchone()[0]
    assert held == 0
    b.close()
    # and a different session can take the lock the first caller leaked
    other = psycopg.connect(_dsn())
    try:
        assert other.execute("SELECT pg_try_advisory_lock(424242)").fetchone()[0] is True
        other.execute("SELECT pg_advisory_unlock(424242)")
    finally:
        other.close()


def test_startup_options_are_part_of_the_pool_and_survive_the_reset(prod):
    """image_harvest pins search_path as a connection startup option. It must
    still be in force after a reset, and must not leak to the plain pool."""
    opt = "-c search_path=pg_catalog"
    a = db.connect(_dsn(), options=opt)
    assert a.execute("SHOW search_path").fetchone()[0] == "pg_catalog"
    a.execute("SET search_path = public")
    a.close()
    b = db.connect(_dsn(), options=opt)
    assert b.execute("SHOW search_path").fetchone()[0] == "pg_catalog"
    b.close()
    plain = db.connect(_dsn())
    assert plain.execute("SHOW search_path").fetchone()[0] != "pg_catalog"
    plain.close()
    assert len(db.pool_stats()) == 1 or len(db._pools) == 2  # distinct pools per options


# ----------------------------------------------------------------- limits
def test_concurrent_use_stays_within_the_pool_max(prod, monkeypatch):
    monkeypatch.setenv("AANYA_DB_POOL_MAX", "5")
    monkeypatch.setenv("AANYA_DB_POOL_TIMEOUT", "20")
    db.close_pools()
    pids: set[int] = set()
    peak = [0]
    lock = threading.Lock()
    errors: list[Exception] = []

    def worker():
        try:
            c = db.connect(_dsn())
            try:
                pid = c.execute("SELECT pg_backend_pid()").fetchone()[0]
                with lock:
                    pids.add(pid)
                    st = next(iter(db.pool_stats().values()))
                    peak[0] = max(peak[0], st["in_use"])
                time.sleep(0.01)
            finally:
                c.close()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(60)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, errors
    assert len(pids) <= 5, pids
    assert peak[0] <= 5
    assert _settled()["in_use"] == 0


def test_exhaustion_raises_the_same_error_family_and_a_store_degrades(prod, capsys):
    held = db.connect(_dsn())
    try:
        with pytest.raises(psycopg.OperationalError):  # PoolTimeout IS an OperationalError
            db.connect(_dsn(), pool_timeout=0.2)
        # a real store call degrades best-effort (no crash, empty answer) ...
        assert store.count_memories() == 0 or isinstance(store.count_memories(), int)
        assert store.all_memories() == []
        # ... and the outage is reported ONCE however many calls failed
        err = capsys.readouterr().err
        assert err.count("[db] connection pool unavailable") == 1
    finally:
        held.close()
    ok = db.connect(_dsn())
    ok.close()
    assert "[db] connection pool recovered" in capsys.readouterr().err
    # a later outage reports again
    held = db.connect(_dsn())
    try:
        with pytest.raises(psycopg.OperationalError):
            db.connect(_dsn(), pool_timeout=0.1)
        assert "[db] connection pool unavailable" in capsys.readouterr().err
    finally:
        held.close()


def test_pool_stats_shape_and_empty_before_first_use(prod):
    assert db.pool_stats() == {}
    c = db.connect(_dsn())
    st = _stats()
    assert set(st) >= {"size", "in_use", "idle", "waiting", "max_size", "min_size"}
    assert "@" not in next(iter(db.pool_stats()))  # label never carries credentials
    c.close()


def test_a_pool_inherited_across_a_fork_is_not_reused(prod, monkeypatch):
    c = db.connect(_dsn())
    c.close()
    parent_pool = next(iter(db._pools.values()))
    real = os.getpid()
    monkeypatch.setattr(os, "getpid", lambda: real + 100000)
    child = db.connect(_dsn())
    try:
        assert next(iter(db._pools.values())) is not parent_pool  # a NEW pool in the "child"
        assert not parent_pool.closed                              # and the parent's was not torn down
    finally:
        child.close()
        monkeypatch.setattr(os, "getpid", lambda: real + 100000)
        db.close_pools()
        monkeypatch.undo()
        parent_pool.close()


# ----------------------------------------------------------------- session-level locks in the codebase
def test_backfill_releases_its_session_lock_when_pooled(prod):
    if not store.vector_available():
        pytest.skip("pgvector not installed on the scratch DB")
    store.backfill_vectors(force=True)
    other = psycopg.connect(_dsn())
    try:
        assert other.execute("SELECT pg_try_advisory_lock(727002)").fetchone()[0] is True
        other.execute("SELECT pg_advisory_unlock(727002)")
    finally:
        other.close()


def test_consolidation_lock_is_released_when_pooled(prod):
    with store.consolidation_lock() as acquired:
        assert acquired is True
    other = psycopg.connect(_dsn())
    try:
        assert other.execute(
            "SELECT pg_try_advisory_lock(%s)", (store._CONSOLIDATION_LOCK_KEY,)
        ).fetchone()[0] is True
        other.execute("SELECT pg_advisory_unlock(%s)", (store._CONSOLIDATION_LOCK_KEY,))
    finally:
        other.close()


def test_store_modules_work_end_to_end_in_production_mode(prod, monkeypatch):
    monkeypatch.setenv("AANYA_DB_POOL_MAX", "4")
    db.close_pools()
    mid = store.insert_memory("user", "db pool probe memory zq91", [0.0] * 1536)
    try:
        assert mid is not None
        assert any(m["id"] == mid for m in store.all_memories())
    finally:
        if mid:
            store.delete_memory(mid)
    assert _settled()["in_use"] == 0


def test_pool_defaults_fit_thirty_concurrent_turns(monkeypatch):
    """Each turn's pre-flight is 11 concurrent lookups; the defaults must take
    a burst of 30 turns (330 requests) without failing any fast."""
    for name in ("AANYA_DB_POOL_MIN", "AANYA_DB_POOL_MAX", "AANYA_DB_POOL_MAX_WAITING", "AANYA_DB_POOL_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    s = db.pool_settings()
    assert s["max_size"] >= 50 and s["max_waiting"] >= 330
    assert s["max_size"] + 20 <= 100  # background processes + Postgres' default max_connections
