"""Durable saved-workflow store (Postgres).

Distinct from `memory/consolidate.py`'s `mine_procedures()` (which passively
notices a pattern repeated 3+ times across separate exchanges and surfaces it
as a hint) — this is the EXPLICIT counterpart: a workflow is captured once and
becomes directly runnable (see `tools/run_workflow.py`) rather than just a
nudge.

Captured two ways, both writing straight to 'active' — no proposal/confirm
step. The user was explicit that aanya must never ask before saving one: after
a big task, she decides for herself in the background (`workflows/capture.py`,
triggered from `core.py`); a user can also explicitly ask her to save one via
the `save_workflow` tool. Either way, if it's wrong or unwanted, `forget_workflow`
removes it — correcting after the fact, not gating before it.

Best-effort like every other store in this project: a missing/unreachable DB
degrades to empty/no-op, never crashes the caller.
"""

import os
import sys
import threading

try:
    import psycopg
except ImportError:
    psycopg = None

from .. import db
from .. import user_scope

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    description_embedding FLOAT4[],
    mode TEXT NOT NULL DEFAULT 'guided',
    steps TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    source_exchange_id INTEGER,
    use_count INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at TIMESTAMPTZ
);
"""

# Same warn-on-state-CHANGE pattern as schedules/store.py: the scheduler-style
# repeated polling that motivated it doesn't apply here, but a long voice/chat
# session still calls into this store on every turn, so the same "don't spam
# the same error every call" reasoning holds.
_last_failure: str | None = None


def _note_failure(exc: Exception) -> None:
    global _last_failure
    summary = (str(exc).strip().splitlines() or [str(exc)])[0]
    if summary == _last_failure:
        return
    _last_failure = summary
    print(f"[workflows] warning: store unavailable: {summary}", file=sys.stderr)


def _note_success() -> None:
    global _last_failure
    if _last_failure is not None:
        _last_failure = None
        print("[workflows] store is reachable again.", file=sys.stderr)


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
        fp = db.schema_fingerprint(__file__)  # once per code version, not per process
        if db.schema_current(conn, __name__, fp):
            _schema_ready = True
            return
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            cur.execute(_SCHEMA)
            # Per-user scoping foundation — see orchestrator/user_scope.py.
            # Schema-only for now: workflows are captured autonomously from
            # a background worker thread (workflows/capture.py) that
            # doesn't yet carry request-scoped user identity — see that
            # module's docstring on the propagation gap.
            user_scope.add_user_id_column(cur, "workflows")
            db.mark_schema_current(cur, __name__, fp)
        conn.commit()
        _schema_ready = True


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        _ensure_schema(conn)
        _note_success()
        return conn
    except Exception as exc:
        _note_failure(exc)
        return None


_COLS = (
    "id, title, description, description_embedding, mode, steps, params, "
    "status, source_exchange_id, use_count, success_count, failure_count, "
    "created_at, last_used_at"
)


def _row_to_dict(r) -> dict:
    return {
        "id": r[0], "title": r[1], "description": r[2], "description_embedding": r[3],
        "mode": r[4], "steps": r[5], "params": r[6], "status": r[7],
        "source_exchange_id": r[8], "use_count": r[9], "success_count": r[10],
        "failure_count": r[11], "created_at": r[12], "last_used_at": r[13],
    }


def create(
    title: str,
    description: str,
    description_embedding: list[float] | None,
    mode: str,
    steps: str,
    params: str,
    source_exchange_id: int | None = None,
) -> int | None:
    """Writes a workflow straight to 'active' — see the module docstring for
    why there is no separate propose/confirm step."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO workflows (title, description, description_embedding, mode, "
                "steps, params, status, source_exchange_id, user_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'active', %s, %s) RETURNING id",
                (title, description, description_embedding, mode, steps, params,
                 source_exchange_id, user_scope.stamp_user_id()),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
        return new_id
    except Exception as exc:
        print(f"[workflows] warning: failed to save workflow: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def get(workflow_id: int) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            # Scoped: run_workflow(workflow_id) takes an id the model names, and a
            # workflow's steps carry the saving user's real arguments.
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT {_COLS} FROM workflows WHERE id = %s AND {scope_sql}",
                        (workflow_id, *scope_params))
            row = cur.fetchone()
        return _row_to_dict(row) if row else None
    except Exception as exc:
        print(f"[workflows] warning: failed to fetch workflow: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def all_workflows() -> list[dict]:
    """Every saved workflow — used for dedup checks and the list_workflows
    tool. Newest first."""
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT {_COLS} FROM workflows WHERE {scope_sql} ORDER BY created_at DESC",
                        scope_params)
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as exc:
        print(f"[workflows] warning: failed to list workflows: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def all_active() -> list[dict]:
    """Workflows eligible for matching against a new request — everything
    saved gets created 'active' immediately (see the module docstring), so
    today this is every row; kept as its own query so a future "disable
    without deleting" feature has somewhere to plug in without touching every
    call site."""
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLS} FROM workflows WHERE status = 'active' AND {scope_sql}",
                scope_params,
            )
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as exc:
        print(f"[workflows] warning: failed to list active workflows: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def delete(workflow_id: int) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"DELETE FROM workflows WHERE id = %s AND {scope_sql}", (workflow_id, *scope_params))
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception as exc:
        print(f"[workflows] warning: failed to delete workflow: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def record_use(workflow_id: int, success: bool | None = None) -> None:
    """Bumps use_count/last_used_at unconditionally; success/failure counts
    only move when the caller actually has a pass/fail signal (a 'direct' run
    that completed or errored) — a 'guided' resolve has no such signal at this
    layer, since nothing was actually executed here."""
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            if success is True:
                cur.execute(
                    "UPDATE workflows SET use_count = use_count + 1, "
                    "success_count = success_count + 1, last_used_at = now() WHERE id = %s",
                    (workflow_id,),
                )
            elif success is False:
                cur.execute(
                    "UPDATE workflows SET use_count = use_count + 1, "
                    "failure_count = failure_count + 1, last_used_at = now() WHERE id = %s",
                    (workflow_id,),
                )
            else:
                cur.execute(
                    "UPDATE workflows SET use_count = use_count + 1, last_used_at = now() "
                    "WHERE id = %s",
                    (workflow_id,),
                )
        conn.commit()
    except Exception as exc:
        print(f"[workflows] warning: failed to record workflow use: {exc}", file=sys.stderr)
    finally:
        conn.close()
