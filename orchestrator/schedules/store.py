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

from .. import db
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
-- The conversation the schedule was created in, so a fired job's result is
-- delivered back to the right place (e.g. the WhatsApp thread it was asked in).
ALTER TABLE schedules ADD COLUMN IF NOT EXISTS conversation_id TEXT;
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
            # Zero-LLM precheck state (see spec.py "prechecks"): the last
            # fingerprint the check produced, when it last ran, how many checks
            # in a row errored, and when the worker was last actually fired.
            for ddl in (
                "ALTER TABLE schedules ADD COLUMN IF NOT EXISTS last_check_fingerprint TEXT",
                "ALTER TABLE schedules ADD COLUMN IF NOT EXISTS last_check_at TIMESTAMPTZ",
                "ALTER TABLE schedules ADD COLUMN IF NOT EXISTS check_failures INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE schedules ADD COLUMN IF NOT EXISTS last_fired_at TIMESTAMPTZ",
            ):
                cur.execute(ddl)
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


def create(title: str, request: str, kind: str, spec: dict, next_run_at,
           conversation_id: str | None = None) -> int | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO schedules (title, request, kind, spec, next_run_at, user_id, conversation_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                # Stamped with the creating user: without it every user's
                # schedule was an unowned (NULL) row — i.e. the OWNER's — so it
                # fired with the owner's memory and credentials and any user
                # could see or cancel it.
                (title, request, kind, json.dumps(spec), next_run_at,
                 user_scope.stamp_user_id(), conversation_id or None),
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
                "SELECT id, title, request, kind, spec, next_run_at, last_run_at, enabled, "
                "last_check_at, last_fired_at, check_failures "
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
                "precheck": spec.get("precheck"),
                "last_check_at": r[8], "last_fired_at": r[9], "check_failures": r[10] or 0,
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
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"DELETE FROM schedules WHERE id = %s AND {scope_sql}", (schedule_id, *scope_params))
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception as exc:
        print(f"[schedules] warning: failed to cancel schedule: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def set_enabled(schedule_id: int, enabled: bool) -> bool | None:
    """Turn a schedule on or off without deleting it.

    ``claim_due`` only claims rows with ``enabled`` true, and a fired one-shot
    already sets ``enabled = false``, so this is the same flag. Returns True
    when the row was updated, False when no such id exists, and None when the
    store is unreachable — so a caller can 404 a missing id and degrade on a
    down database instead of treating both as "not found".
    """
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                f"UPDATE schedules SET enabled = %s WHERE id = %s AND {scope_sql}",
                (bool(enabled), schedule_id, *scope_params),
            )
            updated = cur.rowcount > 0
        conn.commit()
        return updated
    except Exception as exc:
        print(f"[schedules] warning: failed to set enabled on schedule #{schedule_id}: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


# A run more than this late was missed (aanya was closed, the Mac was asleep):
# it is skipped, not fired the moment aanya comes back. A recurring job moves on
# to its next slot; a one-off is turned off. Far above the 20s poll, so a job is
# never skipped while aanya is running normally. 0 or less restores catch-up.
_MISSED_GRACE_SECONDS = float(os.environ.get("AANYA_SCHEDULE_MISSED_GRACE_SECONDS", "300"))
_MAX_SKIPS_PER_CLAIM = 500


def claim_due() -> dict | None:
    """Atomically claim the single most-overdue enabled schedule and advance its
    next_run_at (or disable it if it's a 'once'), returning the claimed job to
    run — or None if nothing is due. SKIP LOCKED means concurrent schedulers
    never grab the same job. Runs missed by more than _MISSED_GRACE_SECONDS are
    skipped (advanced or disabled) without being returned."""
    for _ in range(_MAX_SKIPS_PER_CLAIM):
        job = _claim_one()
        if job is None or not job.get("missed"):
            return job
    return None


def _claim_one() -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, title, request, kind, spec, last_check_fingerprint, check_failures, user_id, "
                "conversation_id, EXTRACT(EPOCH FROM (now() - next_run_at)) "
                "FROM schedules "
                "WHERE enabled AND next_run_at IS NOT NULL AND next_run_at <= now() "
                "ORDER BY next_run_at FOR UPDATE SKIP LOCKED LIMIT 1"
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return None
            sid, title, request, kind, spec_json, last_fp, failures, owner_uid, convo_id, late = row
            spec = json.loads(spec_json or "{}")
            nxt = compute_next_run(kind, spec) if kind != "once" else None
            missed = _MISSED_GRACE_SECONDS > 0 and float(late or 0) > _MISSED_GRACE_SECONDS
            if missed:
                if nxt is None:
                    cur.execute("UPDATE schedules SET enabled = false WHERE id = %s", (sid,))
                else:
                    cur.execute("UPDATE schedules SET next_run_at = %s WHERE id = %s", (nxt, sid))
                conn.commit()
                what = "turned off" if nxt is None else f"next run {nxt:%Y-%m-%d %H:%M}"
                print(f"[schedules] skipped missed run of #{sid} '{title}' "
                      f"({int(float(late) // 60)} min late; {what})", file=sys.stderr, flush=True)
                return {"id": sid, "missed": True}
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
        return {
            "id": sid, "title": title, "request": request, "kind": kind, "next_run_at": nxt,
            "spec": spec, "precheck": spec.get("precheck"),
            "last_check_fingerprint": last_fp, "check_failures": failures or 0,
            # Whose job this is (None = the owner's legacy rows). A fired job
            # must run AS this user — their memory, their credentials, their
            # quota — never as whoever happens to run the scheduler loop.
            "user_id": owner_uid,
            # Where to deliver the result (e.g. the WhatsApp thread it was
            # asked in). None = no specific channel.
            "conversation_id": convo_id,
        }
    except Exception as exc:
        print(f"[schedules] warning: failed to claim due schedule: {exc}", file=sys.stderr)
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    finally:
        conn.close()


def record_check(schedule_id: int, fingerprint: str | None, failed: bool = False,
                 fired: bool = False) -> bool:
    """Persist the outcome of one precheck run: the new fingerprint (left
    untouched when None, so an errored check can't erase the baseline), the
    check time, the consecutive-failure counter (reset on any non-failed
    check), and the fire time when a worker was dispatched."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE schedules SET "
                "  last_check_fingerprint = COALESCE(%s, last_check_fingerprint), "
                "  last_check_at = now(), "
                "  check_failures = CASE WHEN %s THEN check_failures + 1 ELSE 0 END, "
                "  last_fired_at = CASE WHEN %s THEN now() ELSE last_fired_at END "
                "WHERE id = %s",
                (fingerprint, bool(failed), bool(fired), schedule_id),
            )
            ok = cur.rowcount > 0
        conn.commit()
        return ok
    except Exception as exc:
        print(f"[schedules] warning: failed to record precheck for #{schedule_id}: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def update_precheck(schedule_id: int, precheck: dict | None) -> bool:
    """Set (or with None, remove) the precheck on an existing schedule without
    recreating it. Resets the stored fingerprint/failure count so the next
    run records a fresh baseline. False when the id doesn't exist."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT spec FROM schedules WHERE id = %s AND {scope_sql} FOR UPDATE",
                        (schedule_id, *scope_params))
            row = cur.fetchone()
            if row is None:
                conn.rollback()
                return False
            spec = json.loads(row[0] or "{}")
            if precheck:
                spec["precheck"] = precheck
            else:
                spec.pop("precheck", None)
            cur.execute(
                "UPDATE schedules SET spec = %s, last_check_fingerprint = NULL, "
                "check_failures = 0 WHERE id = %s",
                (json.dumps(spec), schedule_id),
            )
        conn.commit()
        return True
    except Exception as exc:
        print(f"[schedules] warning: failed to update precheck for #{schedule_id}: {exc}", file=sys.stderr)
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        conn.close()


def get_schedule(schedule_id: int) -> dict | None:
    """One schedule row with its precheck state (None if missing/unreachable)."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "SELECT id, title, request, kind, spec, next_run_at, last_run_at, enabled, "
                "last_check_fingerprint, last_check_at, check_failures, last_fired_at "
                f"FROM schedules WHERE id = %s AND {scope_sql}",
                (schedule_id, *scope_params),
            )
            r = cur.fetchone()
        if r is None:
            return None
        spec = json.loads(r[4] or "{}")
        return {
            "id": r[0], "title": r[1], "request": r[2], "kind": r[3], "spec": spec,
            "cadence": describe(r[3], spec), "next_run_at": r[5], "last_run_at": r[6],
            "enabled": r[7], "precheck": spec.get("precheck"),
            "last_check_fingerprint": r[8], "last_check_at": r[9],
            "check_failures": r[10] or 0, "last_fired_at": r[11],
        }
    except Exception as exc:
        print(f"[schedules] warning: failed to read schedule #{schedule_id}: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


# ------------------------------------------------------------------ monitors
#
# Read-only views behind the SCHEDULED half of the /monitors API in
# orchestrator/server.py — mirroring watchers/store.py's
# monitors_snapshot/monitor_detail shape so the server can treat the two alike.
#
# WHY TWO ENTRIES FOR ONE LOGICAL MONITOR: Harsh's "Ishita email monitor"
# exists as BOTH a schedule (fires every 10 min) and a watcher (Gmail IMAP
# instant push). They are genuinely different mechanisms with different ids,
# cadences and coverage, so they are exposed as two entries rather than fused.
#
# RUN HISTORY — where it actually lives: every scheduled fire is dispatched
# through the task runner (schedules/runner._run_job -> tasks.runner.dispatch),
# so its outcome is already in the durable tasks shadow (tasks/store.py) under
# source 'schedule:<local_id>:<title>'. That IS the run history — no extra
# table needed, and it already holds the runs from before this endpoint existed.
# The link back to a schedule is exact: the title is embedded verbatim in the
# source, so the text after the second colon == schedules.title. (A schedule whose
# title is EDITED would orphan its earlier history — the same trade-off as any
# name-keyed lookup; the run rows themselves are never lost.)
#
# "found" is DERIVED, not recorded: the scheduler emits no found/not-found
# signal (only watchers emit a change event), so a run reports found=True when
# it finished 'done' with a non-empty result, False otherwise, and None while
# its outcome is unknown. status + summary are the honest signal; "found" is a
# best-effort convenience with that caveat.


def _one_line(exc: Exception) -> str:
    """First line of an exception message — matches watchers/store._one_line."""
    return (str(exc).strip().splitlines() or [str(exc)])[0]


def _store_unavailable_error() -> str:
    return _last_failure or "the schedule store is unavailable"


def _first_line(text, limit: int = 300) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    return " ".join(raw.splitlines()[0].split())[:limit]


def _run_row(row) -> dict:
    tid, local_id, status, result, error, created_at, finished_at, title = row
    result = (result or "").strip()
    # found is DERIVED — see the module note above. None == outcome unknown.
    found = None if status is None else (status == "done" and bool(result))
    return {
        "id": int(tid),
        "at": created_at,
        "title": title or "",
        "task_local_id": local_id,
        "status": status,
        "error": error,
        "found": found,
        "summary": _first_line(result) or None,
        "finished_at": finished_at,
    }


# The scheduled-run rows for one title, newest first. `%%` is a literal % for
# psycopg's pyformat parameter style. The substring() yields everything
# after the second colon, i.e. the title verbatim (titles may contain colons).
_RUNS_SQL = (
    "SELECT id, local_id, status, result, error, created_at, finished_at, title "
    "FROM tasks WHERE source LIKE 'schedule:%%' "
    "AND substring(source from '^[^:]*:[^:]*:(.*)$') = %s{scope} "
    "ORDER BY created_at DESC, id DESC LIMIT %s"
)


def _schedule_title(cur, schedule_id: int) -> str | None:
    scope_sql, scope_params = user_scope.scope_clause()
    cur.execute(f"SELECT title FROM schedules WHERE id = %s AND {scope_sql}", (schedule_id, *scope_params))
    row = cur.fetchone()
    return row[0] if row else None


def runs_for(schedule_id: int, limit: int = 50) -> list[dict]:
    """This schedule's runs, newest first, read from the durable task shadow.
    Degrades to [] on an unreachable DB (or a DB without the tasks table)."""
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            title = _schedule_title(cur, schedule_id)
            if title is None:
                return []
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                _RUNS_SQL.format(scope=f" AND ({scope_sql})"),
                (title, *scope_params, limit),
            )
            rows = cur.fetchall()
        return [_run_row(r) for r in rows]
    except Exception as exc:
        print(f"[schedules] warning: failed to read runs for #{schedule_id}: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def _run_total(title: str) -> int:
    """How many runs this schedule has on record (independent of the page
    size the caller asked for)."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "SELECT count(*) FROM tasks WHERE source LIKE 'schedule:%%' "
                f"AND substring(source from '^[^:]*:[^:]*:(.*)$') = %s AND ({scope_sql})",
                (title, *scope_params),
            )
            return int(cur.fetchone()[0])
    except Exception:
        return 0
    finally:
        conn.close()


def _empty_scheduled() -> dict:
    return {"ok": False, "error": None, "schedules": [], "run_counts": {}, "latest_runs": {}}


def schedules_snapshot() -> dict:
    """Every scheduled job plus, per job, its run count and most recent run —
    the scheduled half of GET /monitors in one connection.

    Returns {"ok", "error", "schedules", "run_counts", "latest_runs"}. On an
    unreachable store everything is empty and `ok` is False, so a caller can
    tell "no schedules" from "couldn't read them"."""
    conn = _connect()
    if conn is None:
        return {**_empty_scheduled(), "error": _store_unavailable_error()}
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "SELECT id, title, request, kind, spec, next_run_at, last_run_at, enabled, "
                f"created_at FROM schedules WHERE {scope_sql} "
                "ORDER BY enabled DESC, next_run_at ASC NULLS LAST",
                scope_params,
            )
            schedules = []
            for r in cur.fetchall():
                spec = json.loads(r[4] or "{}")
                schedules.append({
                    "id": r[0], "title": r[1], "request": r[2], "kind": r[3],
                    "spec": spec, "cadence": describe(r[3], spec),
                    "next_run_at": r[5], "last_run_at": r[6], "enabled": r[7],
                    "created_at": r[8],
                })

            counts_by_title: dict[str, int] = {}
            latest_by_title: dict[str, dict] = {}
            try:
                # Scoped like runs_for/_run_total: runs are matched to a
                # schedule by TITLE, so without the clause another user's
                # same-titled schedule would leak its run count and last
                # result (status + first line) into this caller's list.
                cur.execute(
                    "SELECT substring(source from '^[^:]*:[^:]*:(.*)$') AS ttl, count(*) FROM tasks "
                    f"WHERE source LIKE 'schedule:%%' AND ({scope_sql}) GROUP BY 1",
                    scope_params,
                )
                counts_by_title = {ttl: int(n) for ttl, n in cur.fetchall()}
                cur.execute(
                    "SELECT DISTINCT ON (substring(source from '^[^:]*:[^:]*:(.*)$')) "
                    "       substring(source from '^[^:]*:[^:]*:(.*)$'), created_at, status, result "
                    f"FROM tasks WHERE source LIKE 'schedule:%%' AND ({scope_sql}) "
                    "ORDER BY 1 ASC, created_at DESC, id DESC",
                    scope_params,
                )
                for ttl, created_at, status, result in cur.fetchall():
                    latest_by_title[ttl] = {
                        "at": created_at, "title": ttl, "status": status,
                        "summary": _first_line(result) or None,
                    }
            except Exception:
                # tasks table absent / unreadable — the job list still works,
                # only the run counts / "last found" line are unavailable.
                conn.rollback()

        run_counts = {
            int(s["id"]): counts_by_title.get(s["title"] or "", 0) for s in schedules
        }
        latest_runs = {
            int(s["id"]): latest_by_title[s["title"] or ""]
            for s in schedules
            if (s["title"] or "") in latest_by_title
        }
        return {
            "ok": True, "error": None, "schedules": schedules,
            "run_counts": run_counts, "latest_runs": latest_runs,
        }
    except Exception as exc:  # noqa: BLE001 — degrade, never raise into a request
        print(f"[schedules] warning: failed to read scheduled monitors: {exc}", file=sys.stderr)
        return {**_empty_scheduled(), "error": _one_line(exc)}
    finally:
        conn.close()


def _empty_schedule_detail() -> dict:
    return {"ok": False, "error": None, "found": False, "schedule": None, "runs": [], "run_count": 0}


def schedule_detail(schedule_id: int, limit: int = 50) -> dict:
    """One scheduled job plus its newest `limit` runs (newest first).

    Returns {"ok", "error", "found", "schedule", "runs", "run_count"}. `found`
    False with `ok` True means the id isn't in the table (the API turns that
    into a 404); `ok` False means the store is unreachable."""
    conn = _connect()
    if conn is None:
        return {**_empty_schedule_detail(), "error": _store_unavailable_error()}
    try:
        with conn.cursor() as cur:
            # Scoped to the caller: this backs GET /monitors/scheduled/{id}, and
            # without the clause any signed-in user could read any user's
            # schedule (title, the full request text, cadence) by id.
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "SELECT id, title, request, kind, spec, next_run_at, last_run_at, enabled, created_at "
                f"FROM schedules WHERE id = %s AND {scope_sql}",
                (schedule_id, *scope_params),
            )
            row = cur.fetchone()
            if row is None:
                return {"ok": True, "error": None, "found": False, "schedule": None,
                        "runs": [], "run_count": 0}
            spec = json.loads(row[4] or "{}")
            schedule = {
                "id": row[0], "title": row[1], "request": row[2], "kind": row[3],
                "spec": spec, "cadence": describe(row[3], spec),
                "next_run_at": row[5], "last_run_at": row[6], "enabled": row[7],
                "created_at": row[8],
            }
    except Exception as exc:
        print(f"[schedules] warning: failed to read schedule #{schedule_id}: {exc}", file=sys.stderr)
        return {**_empty_schedule_detail(), "error": _one_line(exc)}
    finally:
        conn.close()
    return {"ok": True, "error": None, "found": True, "schedule": schedule,
            "runs": runs_for(schedule_id, limit=limit),
            "run_count": _run_total(schedule["title"] or "")}
