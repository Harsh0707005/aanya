"""Durable schedule store (Postgres) — schedules must survive restarts, so
unlike in-memory background tasks they live in the DB.

Best-effort like the rest of the DB layer: a missing/unreachable DB degrades to
empty/no-op rather than crashing. The one operation that must be exactly-once
is claim_due(), which uses SELECT ... FOR UPDATE SKIP LOCKED so the standalone
`aanya-scheduler` daemon and an interactive process (voice/chat) can both run
the scheduler loop without ever double-firing a job.
"""

import json
import os
import sys
import threading

try:
    import psycopg
except ImportError:
    psycopg = None

from .. import user_scope
from .spec import compute_next_run, describe

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    request TEXT NOT NULL,
    kind TEXT NOT NULL,
    spec TEXT NOT NULL DEFAULT '{}',
    next_run_at TIMESTAMPTZ,
    last_run_at TIMESTAMPTZ,
    enabled BOOLEAN NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


# Last connection failure already reported, so a persistent outage is announced
# once rather than on every poll. The scheduler polls every 20s, so an
# unreachable database used to print the same multi-line psycopg error three
# times a minute and bury everything else in the terminal. What's worth saying
# is that the state CHANGED — it broke, or it came back.
_last_failure: str | None = None


def _note_failure(exc: Exception) -> None:
    global _last_failure
    # psycopg reports every attempted host/address on its own line; the first
    # line carries the actual reason ("database ... does not exist").
    summary = (str(exc).strip().splitlines() or [str(exc)])[0]
    if summary == _last_failure:
        return
    _last_failure = summary
    print(f"[schedules] warning: store unavailable: {summary}", file=sys.stderr)


def _note_success() -> None:
    global _last_failure
    if _last_failure is not None:
        _last_failure = None
        print("[schedules] store is reachable again.", file=sys.stderr)


# DDL run at most once per process, not on every connection — a real deadlock
# was traced to exactly this pattern re-running its multi-table DDL on every
# call (see memory/store.py's _ensure_schema for the full incident writeup).
# The advisory-lock key is shared across every self-migrating module in this
# project on purpose: schema DDL is rare and fast, so one system-wide mutex
# for it is simpler than a lock per table set.
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001


def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            cur.execute(_SCHEMA)
            # Per-user scoping foundation — see orchestrator/user_scope.py.
            # Schema-only for now: claim_due() must stay system-wide (the
            # scheduler daemon fires every user's due jobs, not just one),
            # and schedules are typically created from a dispatched worker
            # thread that doesn't yet carry request-scoped user identity —
            # see that module's docstring on the propagation gap.
            user_scope.add_user_id_column(cur, "schedules")
        conn.commit()
        _schema_ready = True


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = psycopg.connect(dsn, connect_timeout=5)
        _ensure_schema(conn)
        _note_success()
        return conn
    except Exception as exc:
        _note_failure(exc)
        return None


def create(title: str, request: str, kind: str, spec: dict, next_run_at) -> int | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO schedules (title, request, kind, spec, next_run_at) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (title, request, kind, json.dumps(spec), next_run_at),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
        return new_id
    except Exception as exc:
        print(f"[schedules] warning: failed to create schedule: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def all_schedules() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            # Scoped like every other per-user store: the owner sees the
            # pre-existing NULL-stamped rows, everyone else sees only rows
            # stamped with their own id (see user_scope.py).
            cur.execute(
                "SELECT id, title, request, kind, spec, next_run_at, last_run_at, enabled "
                f"FROM schedules WHERE {scope_sql} "
                "ORDER BY enabled DESC, next_run_at ASC NULLS LAST",
                scope_params,
            )
            rows = cur.fetchall()
        out = []
        for r in rows:
            spec = json.loads(r[4] or "{}")
            out.append({
                "id": r[0], "title": r[1], "request": r[2], "kind": r[3],
                "spec": spec, "cadence": describe(r[3], spec),
                "next_run_at": r[5], "last_run_at": r[6], "enabled": r[7],
            })
        return out
    except Exception as exc:
        print(f"[schedules] warning: failed to list schedules: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def cancel(schedule_id: int) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM schedules WHERE id = %s", (schedule_id,))
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception as exc:
        print(f"[schedules] warning: failed to cancel schedule: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def claim_due() -> dict | None:
    """Atomically claim the single most-overdue enabled schedule and advance its
    next_run_at (or disable it if it's a 'once'), returning the claimed job to
    run — or None if nothing is due. SKIP LOCKED means concurrent schedulers
    never grab the same job."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, title, request, kind, spec FROM schedules "
                "WHERE enabled AND next_run_at IS NOT NULL AND next_run_at <= now() "
                "ORDER BY next_run_at FOR UPDATE SKIP LOCKED LIMIT 1"
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return None
            sid, title, request, kind, spec_json = row
            spec = json.loads(spec_json or "{}")
            nxt = compute_next_run(kind, spec) if kind != "once" else None
            if nxt is None:
                cur.execute(
                    "UPDATE schedules SET enabled = false, last_run_at = now() WHERE id = %s", (sid,)
                )
            else:
                cur.execute(
                    "UPDATE schedules SET next_run_at = %s, last_run_at = now() WHERE id = %s",
                    (nxt, sid),
                )
        conn.commit()
        return {"id": sid, "title": title, "request": request, "kind": kind, "next_run_at": nxt}
    except Exception as exc:
        print(f"[schedules] warning: failed to claim due schedule: {exc}", file=sys.stderr)
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    finally:
        conn.close()
