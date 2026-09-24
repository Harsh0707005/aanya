"""Durable shadow of background tasks (Postgres) — so a task's identity,
status, and outcome survive a process restart, instead of vanishing along
with the in-memory TaskRegistry the moment the process that owned it dies.

Real incident this exists for: a background task doing a multi-round
build-verify-fix cycle got killed by the auto-reloader's (since-removed)
defer cap. The NEW process that came up afterward had zero memory of the
task — not what it was, how far it got, or what remained — so asked "is it
done", it had to reconstruct everything from git log and guesswork, and went
down an unrelated rabbit hole instead of finishing the one real step left.

Best-effort and self-migrating, same pattern as schedules/store.py and
workflows/store.py: a missing/unreachable DB degrades to empty/no-op, never
crashes the caller.

**This is a SHADOW, not a replacement for TaskRegistry.** The in-memory
registry (tasks/registry.py) is still the fast path a live process uses
moment-to-moment (activity log, cancel_event, etc.) — this table just mirrors
enough identity (pid, status, timestamps, title, request, result/error) at
the same lifecycle points runner.py already has, so a query after a restart
can find out what happened. The detailed step-by-step trail a task made is
NOT duplicated here — it already lives in the `actions`/`exchanges` tables,
keyed by the same `source` string (`task:<id>:<title>`) runner.py already
tags every tool call and exchange with; `source` is stored here purely as the
join key back to that existing detail (see memory.store.query_actions'
`source` filter).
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

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id SERIAL PRIMARY KEY,
    pid INTEGER NOT NULL,
    local_id TEXT NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    request TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    result TEXT,
    error TEXT,
    review TEXT,
    rechecked BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    resumed_from INTEGER REFERENCES tasks(id),
    UNIQUE (pid, local_id)
);
"""

# A task whose owning process died while it was queued/running is neither
# "cancelled" (nobody asked) nor "failed" (it may have been making real
# progress) — a distinct, honest status so a later query says what actually
# happened instead of guessing.
INTERRUPTED = "interrupted"

_last_failure: str | None = None


def _note_failure(exc: Exception) -> None:
    global _last_failure
    summary = (str(exc).strip().splitlines() or [str(exc)])[0]
    if summary == _last_failure:
        return
    _last_failure = summary
    print(f"[tasks.store] warning: store unavailable: {summary}", file=sys.stderr)


def _note_success() -> None:
    global _last_failure
    if _last_failure is not None:
        _last_failure = None
        print("[tasks.store] store is reachable again.", file=sys.stderr)


# Shared advisory-lock key across every self-migrating module in this
# project on purpose — schema DDL is rare and fast, so one system-wide mutex
# for it is simpler than a lock per table set (see memory/store.py's
# _ensure_schema for the deadlock this pattern was built to avoid).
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
            # Per-user scoping — see orchestrator/user_scope.py. Stamped on
            # insert; list/get reads apply scope_clause. Pre-existing NULL
            # rows stay the owner's (no backfill).
            user_scope.add_user_id_column(cur, "tasks")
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


def upsert(
    *,
    pid: int,
    local_id: str,
    source: str,
    title: str,
    request: str,
    status: str,
    result: str | None = None,
    error: str | None = None,
    review: tuple[str, str, str] | None = None,
    rechecked: bool = False,
    started_at=None,
    finished_at=None,
    resumed_from: int | None = None,
) -> int | None:
    """Create or update this (pid, local_id) task's durable row. Called at
    every lifecycle transition runner.py already has (queued -> running ->
    terminal) — cheap upserts, not a hot per-tool-call path (that detail
    stays in `actions`, not duplicated here). Returns the durable row id."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            # Stamp user_id only on INSERT — never overwrite on conflict, so a
            # later lifecycle upsert from a rebound worker can't reassign
            # ownership. Pre-existing NULL rows are left alone (no backfill).
            cur.execute(
                "INSERT INTO tasks (pid, local_id, source, title, request, status, "
                "result, error, review, rechecked, started_at, finished_at, resumed_from, "
                "user_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (pid, local_id) DO UPDATE SET "
                "  source = EXCLUDED.source, title = EXCLUDED.title, "
                "  request = EXCLUDED.request, status = EXCLUDED.status, "
                "  result = EXCLUDED.result, error = EXCLUDED.error, "
                "  review = EXCLUDED.review, rechecked = EXCLUDED.rechecked, "
                "  started_at = COALESCE(tasks.started_at, EXCLUDED.started_at), "
                "  finished_at = EXCLUDED.finished_at "
                "RETURNING id",
                (
                    pid, local_id, source, title, request, status, result, error,
                    json.dumps(review) if review else None, rechecked,
                    started_at, finished_at, resumed_from,
                    user_scope.stamp_user_id(),
                ),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
        return new_id
    except Exception as exc:
        print(f"[tasks.store] warning: failed to save task: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just owned by someone else
    else:
        return True


def mark_orphans_interrupted() -> list[dict]:
    """Sweep tasks left QUEUED/RUNNING by a process that's no longer alive
    (this process's own pid is exempt — never touch your own live tasks) and
    mark them INTERRUPTED. Meant to run once per process lifetime, early —
    the same "sweep once, cheap" shape as busy_marker's stale-file sweep.
    Returns the rows it just marked, for optional logging by the caller."""
    conn = _connect()
    if conn is None:
        return []
    my_pid = os.getpid()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, pid, local_id, title FROM tasks "
                "WHERE status IN ('queued', 'running') AND pid != %s",
                (my_pid,),
            )
            candidates = cur.fetchall()
        dead = [(row[0], row[1], row[2], row[3]) for row in candidates if not _pid_alive(row[1])]
        if not dead:
            return []
        with conn.cursor() as cur:
            cur.executemany(
                "UPDATE tasks SET status = %s, finished_at = now() WHERE id = %s",
                [(INTERRUPTED, row[0]) for row in dead],
            )
        conn.commit()
        return [{"id": r[0], "pid": r[1], "local_id": r[2], "title": r[3]} for r in dead]
    except Exception as exc:
        print(f"[tasks.store] warning: orphan sweep failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def recent_tasks(limit: int = 20) -> list[dict]:
    """Recent tasks across ALL process lifetimes (not just this one), newest
    first — for `list_tasks` to also surface interrupted/finished work from
    before the current process started, not just what's live in memory.
    Scoped to the effective caller (owner still sees NULL + own rows)."""
    conn = _connect()
    if conn is None:
        return []
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, pid, local_id, source, title, request, status, result, "
                "error, review, rechecked, created_at, started_at, finished_at, resumed_from "
                f"FROM tasks WHERE {clause} ORDER BY created_at DESC LIMIT %s",
                (*params, limit),
            )
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as exc:
        print(f"[tasks.store] warning: failed to list tasks: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def find_by_local_id(local_id: str) -> dict | None:
    """Most recent persisted row matching this process-local id (e.g. 't1') —
    local_id is only unique WITHIN one process lifetime, so this is a
    best-guess fallback for task_status after a restart, not a precise
    lookup; resume_task's task_key (the durable id) is the precise one.
    Scoped to the effective caller — another user's row is invisible."""
    local_id = (local_id or "").strip()
    if not local_id:
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, pid, local_id, source, title, request, status, result, "
                "error, review, rechecked, created_at, started_at, finished_at, resumed_from "
                f"FROM tasks WHERE local_id = %s AND {clause} "
                "ORDER BY created_at DESC LIMIT 1",
                (local_id, *params),
            )
            row = cur.fetchone()
        return _row_to_dict(row) if row else None
    except Exception:
        return None
    finally:
        conn.close()


def get_task(task_key: int) -> dict | None:
    """One task by its durable row id (not the in-process local_id, which is
    ambiguous across process lifetimes — use this for resume_task).
    Scoped to the effective caller — another user's row returns None."""
    conn = _connect()
    if conn is None:
        return None
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, pid, local_id, source, title, request, status, result, "
                "error, review, rechecked, created_at, started_at, finished_at, resumed_from "
                f"FROM tasks WHERE id = %s AND {clause}",
                (task_key, *params),
            )
            row = cur.fetchone()
        return _row_to_dict(row) if row else None
    except Exception as exc:
        print(f"[tasks.store] warning: failed to fetch task {task_key}: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def _row_to_dict(r) -> dict:
    return {
        "id": r[0], "pid": r[1], "local_id": r[2], "source": r[3], "title": r[4],
        "request": r[5], "status": r[6], "result": r[7], "error": r[8],
        "review": json.loads(r[9]) if r[9] else None, "rechecked": r[10],
        "created_at": r[11], "started_at": r[12], "finished_at": r[13],
        "resumed_from": r[14],
    }
