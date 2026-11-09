"""The one place a PostgreSQL connection is opened.

Every store module used to call ``psycopg.connect(dsn, connect_timeout=5)``
for each operation: a fresh TCP + auth handshake (3-5 ms locally, much more
across a network) and a fresh backend process on the server, per call. That
is fine for one user and a connection storm at fifty — Postgres' default
``max_connections`` is 100 and every request touches several stores.

``connect()`` keeps the call sites unchanged (``conn = db.connect(dsn)``,
``with db.connect(dsn) as conn:``, ``conn.close()``) and changes what is
behind it, by deployment mode (see ``deployment.py``):

  dev          exactly ``psycopg.connect(dsn, connect_timeout=5, **kw)`` — what
               ran before, byte for byte. A one-user Mac gains nothing from a
               pool and a pool would only add moving parts.
  production   a connection from a per-process, per-(DSN, options)
               ``psycopg_pool.ConnectionPool``, wrapped so ``close()`` RETURNS
               it to the pool instead of closing it.

Production details that matter:

* The wrapper is a drop-in: ``.cursor() .execute() .commit() .rollback()
  .transaction() .autocommit .info …`` pass straight through; ``with conn:``
  has psycopg's semantics (commit on a clean exit, rollback on an error, then
  close — here, release); closing twice is harmless; a wrapper garbage-
  collected without ``close()`` still returns its connection, so one call
  site that forgets cannot slowly drain the pool.
* A returned connection is rolled back if it was mid-transaction and then
  RESET before anyone else can get it (the pool does this on a background
  worker, so pool counts settle a moment after ``close()``; the next
  ``connect()`` simply waits for it): ``RESET ALL`` (session settings),
  ``pg_advisory_unlock_all()`` (session-level advisory locks — several
  modules use ``pg_try_advisory_lock``), ``DISCARD TEMP``, ``CLOSE ALL``,
  autocommit/row_factory/isolation restored. ``DISCARD ALL`` is deliberately
  NOT used: it also deallocates server-side prepared statements that psycopg
  still believes exist, which makes the next auto-prepared query fail.
* Startup options (image_harvest pins ``search_path`` this way) belong to the
  connection, so pools are keyed by (DSN, options) and a reset restores the
  startup value rather than clearing it.
* A connection is validated on checkout, so a Postgres restart costs one
  transparently replaced connection instead of a failed query that a module
  would quietly swallow as "no database".
* Pool exhaustion (``PoolTimeout`` / ``TooManyRequests``) is an
  ``OperationalError``, the same family a refused connection raises, so every
  module's existing try/except degrades it the same best-effort way. This
  module prints ONE condensed line when an outage starts and one when it
  ends, not one per failed call.
* Per process. ``uvicorn --workers N`` (or several systemd units) means N
  pools, so ``AANYA_DB_POOL_MAX`` x N plus background processes (consolidation,
  scheduler, watchers) must stay under Postgres' ``max_connections``. A pool
  created before a ``fork()`` is never reused in the child (it would share the
  parent's sockets): the pool key includes the pid.

Settings (production defaults): ``AANYA_DB_POOL_MIN`` 2, ``AANYA_DB_POOL_MAX``
50, ``AANYA_DB_POOL_TIMEOUT`` 10 s (how long a caller waits for a free
connection), ``AANYA_DB_POOL_MAX_WAITING`` 1000 (callers queued before new ones
fail fast), ``AANYA_DB_POOL_MAX_LIFETIME`` 1800 s, ``AANYA_DB_POOL_MAX_IDLE``
600 s, ``AANYA_DB_POOL_CHECK`` 1 (validate on checkout).

Why 50 / 1000 (2026-11-09 load test, 30 people chatting at once on the live
box): every turn's pre-flight fires 11 store lookups concurrently, so 30
turns are 330 connection requests at once. With max 20 and 200 waiting the
excess failed instantly ("already 200 requests waiting"), the rest waited the
full 10 s per lookup and timed out, and answers took 60-200 s with no memory
in them. The lookups themselves take tens of milliseconds, so a wider pool
and a longer queue clear the same burst in about a second. 50 stays under
Postgres' default ``max_connections`` of 100 together with the background
processes; raise both together if the pool is widened further.
"""

from __future__ import annotations

import atexit
import logging
import os
import sys
import threading

try:
    import psycopg
    from psycopg import pq
except ImportError:  # pragma: no cover - psycopg is a hard dependency in practice
    psycopg = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]

try:
    from psycopg_pool import ConnectionPool
except ImportError:  # pragma: no cover
    ConnectionPool = None  # type: ignore[assignment]

from . import deployment

_DEFAULT_CONNECT_TIMEOUT = 5

# What a returned connection is reset with. One simple-protocol round trip.
_RESET_SQL = "RESET ALL; SELECT pg_advisory_unlock_all(); DISCARD TEMP; CLOSE ALL"

_pools: dict[tuple, "ConnectionPool"] = {}
_pools_lock = threading.Lock()
_outage = False  # an outage is in progress: one line when it starts, one when it ends
_outage_lock = threading.Lock()


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------
def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return default


def _float_env(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return default


def _bool_env(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


def pool_settings() -> dict:
    mn = max(0, _int_env("AANYA_DB_POOL_MIN", 2))
    mx = max(1, _int_env("AANYA_DB_POOL_MAX", 50))
    return {
        "min_size": min(mn, mx),
        "max_size": mx,
        "timeout": _float_env("AANYA_DB_POOL_TIMEOUT", 10.0),
        "max_waiting": max(0, _int_env("AANYA_DB_POOL_MAX_WAITING", 1000)),
        "max_lifetime": _float_env("AANYA_DB_POOL_MAX_LIFETIME", 1800.0),
        "max_idle": _float_env("AANYA_DB_POOL_MAX_IDLE", 600.0),
        "check": _bool_env("AANYA_DB_POOL_CHECK", True),
    }


# ---------------------------------------------------------------------------
# outage reporting
# ---------------------------------------------------------------------------
def _note_failure(exc: BaseException) -> None:
    global _outage
    with _outage_lock:
        if _outage:
            return
        _outage = True
    first = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
    print(f"[db] connection pool unavailable: {first} "
          "(repeats are suppressed until it recovers)", file=sys.stderr, flush=True)


def _note_success() -> None:
    global _outage
    with _outage_lock:
        if not _outage:
            return
        _outage = False
    print("[db] connection pool recovered.", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# the pooled-connection wrapper
# ---------------------------------------------------------------------------
class PooledConnection:
    """A checked-out pool connection that behaves like ``psycopg.Connection``
    but whose ``close()`` returns it to the pool. See the module docstring."""

    __slots__ = ("_conn", "_pool", "_released")

    def __init__(self, conn, pool) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_pool", pool)
        object.__setattr__(self, "_released", False)

    # -- passthrough ---------------------------------------------------------
    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_conn"), name)

    def __setattr__(self, name, value) -> None:
        if name in PooledConnection.__slots__:
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_conn"), name, value)

    # -- lifecycle -----------------------------------------------------------
    @property
    def closed(self) -> bool:
        return object.__getattribute__(self, "_released") or self._conn.closed

    def close(self) -> None:
        """Return the connection to the pool (idempotent)."""
        if object.__getattribute__(self, "_released"):
            return
        object.__setattr__(self, "_released", True)
        conn = object.__getattribute__(self, "_conn")
        pool = object.__getattribute__(self, "_pool")
        try:
            if not conn.closed and conn.info.transaction_status != pq.TransactionStatus.IDLE:
                conn.rollback()  # a read-only caller that never committed: not an error
        except Exception:
            pass
        try:
            pool.putconn(conn)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

    def __enter__(self) -> "PooledConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                try:
                    self._conn.commit()
                except Exception:
                    try:
                        self._conn.rollback()
                    except Exception:
                        pass
                    raise
            else:
                try:
                    self._conn.rollback()
                except Exception:
                    pass
        finally:
            self.close()

    def __del__(self) -> None:  # a call site that forgot close() must not drain the pool
        try:
            self.close()
        except Exception:
            pass

    def __repr__(self) -> str:
        return f"<PooledConnection {'released' if object.__getattribute__(self, '_released') else 'in use'} {self._conn!r}>"


# ---------------------------------------------------------------------------
# the pool
# ---------------------------------------------------------------------------
def _reset(conn) -> None:
    """Called by the pool after a connection is returned, in IDLE state, and it
    must leave it idle. Restores everything a caller could have changed."""
    conn.autocommit = True
    try:
        conn.execute(_RESET_SQL, prepare=False)
    finally:
        conn.autocommit = False
    # client-side knobs a caller might have set
    from psycopg.rows import tuple_row

    if conn.row_factory is not tuple_row:
        conn.row_factory = tuple_row
    if conn.cursor_factory is not psycopg.Cursor:
        conn.cursor_factory = psycopg.Cursor
    if conn.prepare_threshold != 5:
        conn.prepare_threshold = 5
    if conn.isolation_level is not None:
        conn.isolation_level = None
    if conn.read_only is not None:
        conn.read_only = None
    if conn.deferrable is not None:
        conn.deferrable = None


def _label(dsn: str) -> str:
    """host:port/dbname — never the credentials."""
    try:
        from psycopg.conninfo import conninfo_to_dict

        d = conninfo_to_dict(dsn)
        return f"{d.get('host') or 'local'}:{d.get('port') or 5432}/{d.get('dbname') or ''}"
    except Exception:
        return "db"


def _get_pool(dsn: str, kw: dict):
    key = (os.getpid(), dsn, tuple(sorted((k, str(v)) for k, v in kw.items())))
    pool = _pools.get(key)
    if pool is not None:
        return pool
    with _pools_lock:
        pool = _pools.get(key)
        if pool is not None:
            return pool
        # Drop pools inherited across a fork() WITHOUT closing them: the child
        # shares the parent's sockets, and closing here would tear them down.
        me = os.getpid()
        for stale in [k for k in _pools if k[0] != me]:
            _pools.pop(stale, None)
        if ConnectionPool is None:
            raise RuntimeError("psycopg_pool is not installed (pip install 'psycopg[pool]')")
        s = pool_settings()
        # psycopg.pool logs a WARNING per failed (re)connect attempt; db.py
        # reports an outage once itself.
        logging.getLogger("psycopg.pool").setLevel(logging.ERROR)
        pool = ConnectionPool(
            conninfo=dsn,
            kwargs={"connect_timeout": _DEFAULT_CONNECT_TIMEOUT, **kw},
            min_size=s["min_size"],
            max_size=s["max_size"],
            timeout=s["timeout"],
            max_waiting=s["max_waiting"],
            max_lifetime=s["max_lifetime"],
            max_idle=s["max_idle"],
            check=ConnectionPool.check_connection if s["check"] else None,
            reset=_reset,
            name=f"aanya-{_label(dsn)}",
            open=False,
        )
        pool.open(wait=False)
        _pools[key] = pool
        return pool


def connect(dsn: str | None = None, *, connect_timeout: int | float = _DEFAULT_CONNECT_TIMEOUT,
            pool_timeout: float | None = None, **kw):
    """Open (dev) or check out (production) a connection.

    ``dsn`` defaults to ``DATABASE_URL``. ``connect_timeout`` bounds a dev
    connect attempt (and a pool's own connection attempts); ``pool_timeout``,
    production only, bounds how long this caller waits for a free pooled
    connection (default ``AANYA_DB_POOL_TIMEOUT``). Extra keyword arguments
    are libpq connection options (e.g. ``options="-c search_path=..."``)."""
    if psycopg is None:
        raise RuntimeError("psycopg is not installed")
    if dsn is None:
        dsn = os.environ["DATABASE_URL"]

    if not deployment.is_production():
        return psycopg.connect(dsn, connect_timeout=connect_timeout, **kw)

    autocommit = kw.pop("autocommit", None)
    try:
        pool = _get_pool(dsn, kw)
        raw = pool.getconn(timeout=pool_timeout)
    except Exception as exc:
        _note_failure(exc)
        raise
    _note_success()
    if autocommit:
        raw.autocommit = True
    return PooledConnection(raw, pool)


# ---------------------------------------------------------------------------
# diagnostics / shutdown
# ---------------------------------------------------------------------------
def pool_stats() -> dict:
    """{label: {size, in_use, idle, waiting, max_size, ...}} for this process's
    pools. Empty in dev and before the first production connection."""
    out: dict = {}
    me = os.getpid()
    for (pid, dsn, _kw), pool in list(_pools.items()):
        if pid != me:
            continue
        try:
            st = pool.get_stats()
        except Exception:
            continue
        size = st.get("pool_size", 0)
        avail = st.get("pool_available", 0)
        out[_label(dsn)] = {
            "size": size,
            "in_use": max(0, size - avail),
            "idle": avail,
            "waiting": st.get("requests_waiting", 0),
            "min_size": st.get("pool_min"),
            "max_size": st.get("pool_max"),
            "requests_num": st.get("requests_num", 0),
            "requests_errors": st.get("requests_errors", 0),
            "usage_ms": st.get("usage_ms", 0),
        }
    return out


def close_pools(timeout: float = 3.0) -> None:
    """Close this process's pools (shutdown / tests). Pools inherited from a
    parent process are forgotten, never closed."""
    me = os.getpid()
    with _pools_lock:
        items = list(_pools.items())
        _pools.clear()
    for (pid, _dsn, _kw), pool in items:
        if pid != me:
            continue
        try:
            pool.close(timeout=timeout)
        except Exception:
            pass


def reset_outage_state() -> None:
    """Test helper."""
    global _outage
    with _outage_lock:
        _outage = False


atexit.register(close_pools, 1.0)


# ---------------------------------------------------------------------------
# schema fingerprints: run a module's DDL once per CODE VERSION, not once per
# PROCESS
# ---------------------------------------------------------------------------
# Every self-migrating module ran its CREATE TABLE / ALTER TABLE ... IF NOT
# EXISTS block on first use in each process. Harmless for one long-lived
# brain; not for the detached learner subprocesses (consolidation, workflow
# capture) that are spawned per turn: each new process re-ran the memory
# store's 17 ALTER TABLEs, each taking a brief AccessExclusiveLock. Under a
# burst of 30 turns (2026-11-09) those ALTERs queued behind the brain's own
# reads, every new SELECT on `exchanges`/`memories` then queued behind the
# pending ALTER, and the whole second wave answered in 85-90 s with 24
# deadlocks logged — the same memory_state/exchanges AB/BA cycle fixed once
# before, back by another route.
#
# A module now records a fingerprint of the code that produced its schema in
# `schema_applied`; a later process whose fingerprint matches skips the DDL
# with one plain SELECT (AccessShareLock on a one-row table). Any edit to the
# module file (or to the shared helpers the DDL calls) changes the
# fingerprint, so the DDL runs again exactly once per deploy — never stale,
# never per process. A database without the table (fresh, or restored from
# an older dump) simply runs the DDL.
_SCHEMA_APPLIED_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_applied ("
    " module TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,"
    " applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
)


def schema_fingerprint(*paths: str, extra: str = "") -> str:
    """sha256 over the given source files plus the deployment mode and the
    shared DDL helpers every module's schema block may call."""
    import hashlib

    here = os.path.dirname(os.path.abspath(__file__))
    files = list(paths) + [os.path.join(here, "user_scope.py"), os.path.join(here, "shared_knowledge.py")]
    h = hashlib.sha256()
    for f in files:
        try:
            with open(f, "rb") as fh:
                h.update(fh.read())
        except OSError:
            h.update(b"missing:" + f.encode())
        h.update(b"\0")
    h.update(("production" if deployment.is_production() else "dev").encode())
    h.update(extra.encode())
    return h.hexdigest()[:32]


def schema_current(conn, module: str, fingerprint: str) -> bool:
    """True when this module's DDL already ran for exactly this code version.
    Never raises; a missing table or any error means 'run the DDL'."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('schema_applied')")
            if cur.fetchone()[0] is None:
                return False
            cur.execute("SELECT fingerprint FROM schema_applied WHERE module = %s", (module,))
            row = cur.fetchone()
        return bool(row and row[0] == fingerprint)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def mark_schema_current(cur, module: str, fingerprint: str) -> None:
    """Record that the DDL ran (same transaction as the DDL itself)."""
    cur.execute(_SCHEMA_APPLIED_DDL)
    cur.execute(
        "INSERT INTO schema_applied (module, fingerprint) VALUES (%s, %s) "
        "ON CONFLICT (module) DO UPDATE SET fingerprint = EXCLUDED.fingerprint, applied_at = now()",
        (module, fingerprint),
    )
