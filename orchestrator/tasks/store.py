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
from datetime import datetime, timedelta, timezone

try:
    import psycopg
except ImportError:
    psycopg = None

from .. import db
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
    archived_at TIMESTAMPTZ,
    archived_reason TEXT,
    UNIQUE (pid, local_id)
);
"""

# A task whose owning process died while it was queued/running is neither
# "cancelled" (nobody asked) nor "failed" (it may have been making real
# progress) — a distinct, honest status so a later query says what actually
# happened instead of guessing.
INTERRUPTED = "interrupted"

# TERMINAL and honest: "auto-closed as stale". The task was interrupted, its
# owning process is long gone, and the work is old enough that it is plainly
# abandoned or superseded — so it stops presenting itself as pending. Kept,
# never deleted: it stays retrievable on request (and resumable).
ARCHIVED = "archived"

# An interrupted task older than this (measured from finished_at, falling back
# to created_at) is treated as stale.
STALE_INTERRUPTED_AFTER_DAYS = int(os.environ.get("AANYA_TASK_STALE_DAYS", "7"))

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
            # Existing databases predate the archive columns — CREATE TABLE
            # IF NOT EXISTS won't add them, so migrate in place.
            cur.execute("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS archived_reason TEXT")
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
        conn = db.connect(dsn, connect_timeout=5)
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


def is_stale(row: dict, *, now=None, older_than_days: int = STALE_INTERRUPTED_AFTER_DAYS) -> bool:
    """True for an INTERRUPTED row whose last known timestamp (finished_at,
    falling back to created_at) is older than `older_than_days`. Pure — no DB."""
    if row.get("status") != INTERRUPTED:
        return False
    when = row.get("finished_at") or row.get("created_at")
    if when is None:
        return False
    now = now or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return now - when > timedelta(days=older_than_days)


def archive_stale_interrupted(
    *, older_than_days: int = STALE_INTERRUPTED_AFTER_DAYS, reason: str | None = None
) -> list[dict]:
    """Close old INTERRUPTED rows as ARCHIVED so they stop looking pending.
    Never deletes — the row, its result and its action trail all stay. Global
    maintenance (not user-scoped): staleness is a property of the row's age,
    not of who is asking. Returns the rows it just archived, for logging."""
    conn = _connect()
    if conn is None:
        return []
    if reason is None:
        reason = (
            f"auto-archived as stale: interrupted more than {older_than_days}d ago and its "
            "owning process is long gone (superseded or abandoned) — row kept, not deleted"
        )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE tasks SET status = %s, archived_at = now(), archived_reason = %s, "
                "finished_at = COALESCE(finished_at, now()) "
                "WHERE status = %s "
                "AND COALESCE(finished_at, created_at) < now() - make_interval(days => %s) "
                "RETURNING id, pid, local_id, title",
                (ARCHIVED, reason, INTERRUPTED, older_than_days),
            )
            rows = cur.fetchall()
        conn.commit()
        return [{"id": r[0], "pid": r[1], "local_id": r[2], "title": r[3]} for r in rows]
    except Exception as exc:
        print(f"[tasks.store] warning: stale-archive sweep failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def archive_task(task_id: int, *, reason: str, force: bool = False) -> tuple[bool, str]:
    """Close ONE row as ARCHIVED — a maintenance/CLI operation, so it is
    deliberately NOT user-scoped (the operator naming a row by id is the
    authority here, unlike the per-caller read paths). Refuses a missing or
    already-terminal row, and one whose pid is still alive unless `force`:
    pids get recycled, so liveness of an old row's pid number proves little
    and `force=True` is the deliberate override. Never deletes."""
    conn = _connect()
    if conn is None:
        return False, "database unavailable"
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT status, pid FROM tasks WHERE id = %s", (task_id,))
            row = cur.fetchone()
            if row is None:
                return False, f"no task with id {task_id}"
            status, pid = row
            if status in ("done", "failed", "cancelled", ARCHIVED):
                return False, f"task {task_id} is already terminal ('{status}') — left alone"
            if _pid_alive(pid) and not force:
                return False, (
                    f"task {task_id} is under pid {pid}, which is alive — but pid numbers get "
                    "recycled, so that is unreliable for old rows. Pass force=True to close it anyway."
                )
            cur.execute(
                "UPDATE tasks SET status = %s, archived_at = now(), archived_reason = %s, "
                "finished_at = COALESCE(finished_at, now()) WHERE id = %s",
                (ARCHIVED, reason, task_id),
            )
        conn.commit()
        return True, f"task {task_id} archived (row kept, not deleted)"
    except Exception as exc:
        print(f"[tasks.store] warning: failed to archive task {task_id}: {exc}", file=sys.stderr)
        return False, f"failed to archive: {exc}"
    finally:
        conn.close()


def count_archived() -> int:
    """How many archived rows the effective caller can see."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT count(*) FROM tasks WHERE ({clause}) AND status = %s",
                (*params, ARCHIVED),
            )
            return cur.fetchone()[0]
    except Exception as exc:
        print(f"[tasks.store] warning: failed to count archived tasks: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


def recent_tasks(
    limit: int = 20, include_archived: bool = False, only_archived: bool = False
) -> list[dict]:
    """Recent tasks across ALL process lifetimes (not just this one), newest
    first — for `list_tasks` to also surface interrupted/finished work from
    before the current process started, not just what's live in memory.
    Archived (auto-closed stale) rows are hidden unless `include_archived`;
    `only_archived` returns just those (they're old by definition, so a shared
    newest-first window would almost never reach them).
    Scoped to the effective caller (owner still sees NULL + own rows)."""
    conn = _connect()
    if conn is None:
        return []
    try:
        clause, params = user_scope.scope_clause()
        if only_archived:
            clause = f"({clause}) AND status = %s"
            params = (*params, ARCHIVED)
        elif not include_archived:
            clause = f"({clause}) AND status <> %s"
            params = (*params, ARCHIVED)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, pid, local_id, source, title, request, status, result, "
                "error, review, rechecked, created_at, started_at, finished_at, resumed_from, "
                "archived_at, archived_reason "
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


def monitor_runs(source_kind: str, title: str, limit: int = 30) -> list[dict]:
    """One monitor's earlier runs, newest first: every durable task row whose
    source is ``<source_kind>:<local id>:<title>``. A schedule's runs all carry
    the schedule's title and a watcher's all carry "Watcher: <name>", so the
    title names the monitor (schedules/store.runs_for groups the same way).
    Scoped to the caller. [] on an unreachable store."""
    if source_kind not in ("schedule", "watcher") or not title:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, pid, local_id, source, title, request, status, result, "
                "error, review, rechecked, created_at, started_at, finished_at, resumed_from, "
                "archived_at, archived_reason "
                "FROM tasks WHERE source LIKE %s AND substring(source from '^[^:]*:[^:]*:(.*)$') = %s "
                f"AND ({clause}) ORDER BY created_at DESC, id DESC LIMIT %s",
                (f"{source_kind}:%", title, *params, max(1, min(int(limit), 200))),
            )
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as exc:
        print(f"[tasks.store] warning: failed to read monitor runs: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def highest_local_number() -> int:
    """The largest N among every saved "tN" id, whoever's and whenever. A new
    process starts counting above it, so an id never names two tasks: before
    this, a restart reused t1, t2... and a new helper's progress landed on an
    older message that had a helper with the same id. 0 when unknown."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(MAX(substring(local_id from 2)::bigint), 0) FROM tasks "
                "WHERE local_id ~ '^t[0-9]{1,15}$'"
            )
            row = cur.fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0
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
                "error, review, rechecked, created_at, started_at, finished_at, resumed_from, "
                "archived_at, archived_reason "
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


def rows_for_auto_resume(task_ids: list[int], within_hours: float) -> list[dict]:
    """The just-interrupted rows that are recent enough to resume, with their
    owner and how many times the chain has been resumed already. Not scoped to
    a caller: startup recovery runs as the system, and each resume is
    dispatched as the row's own user."""
    if not task_ids:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "WITH RECURSIVE chain AS ("
                "  SELECT id AS start, id, resumed_from, 0 AS depth FROM tasks WHERE id = ANY(%s)"
                "  UNION ALL"
                "  SELECT c.start, t.id, t.resumed_from, c.depth + 1 FROM tasks t"
                "  JOIN chain c ON t.id = c.resumed_from WHERE c.depth < 20"
                ") "
                "SELECT t.id, t.title, t.request, t.source, t.user_id, "
                "  (SELECT max(depth) FROM chain WHERE start = t.id) "
                "FROM tasks t WHERE t.id = ANY(%s) "
                "AND t.created_at > now() - %s * interval '1 hour' ORDER BY t.id",
                (task_ids, task_ids, float(within_hours)),
            )
            return [
                {"id": r[0], "title": r[1], "request": r[2], "source": r[3],
                 "user_id": r[4], "resumes_so_far": int(r[5] or 0)}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        print(f"[tasks.store] warning: auto-resume lookup failed: {exc}", file=sys.stderr)
        return []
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
                "error, review, rechecked, created_at, started_at, finished_at, resumed_from, "
                "archived_at, archived_reason "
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
        "resumed_from": r[14], "archived_at": r[15], "archived_reason": r[16],
    }


def mark_cancel_requested(pid: int, local_id: str) -> None:
    """Record at once that the person stopped this task (see runner.request_cancel)."""
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE tasks SET status='cancelled', finished_at=COALESCE(finished_at, now()), "
                "error=COALESCE(error, 'stopped by user') "
                "WHERE pid=%s AND local_id=%s AND status IN ('queued','running')",
                (pid, local_id),
            )
        conn.commit()
    except Exception as exc:
        print(f"[tasks.store] warning: cancel mark failed: {exc}", file=sys.stderr)
    finally:
        conn.close()
