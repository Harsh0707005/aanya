import json
import os
import sys
import threading

from . import db
from . import user_scope

try:
    import psycopg
except ImportError:
    psycopg = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS exchanges (
    id SERIAL PRIMARY KEY,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    query TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- `actions` records a short summary of the tool calls made during the run, so
-- a later turn can recall what aanya actually DID, not just what it said.
-- `source` records where the exchange came from — NULL/'manager' for a normal
-- (foreground) turn, or 'task:<id>:<title>' when it was run by a background
-- worker — so aanya can later say whether something was done by a sub-worker.
-- ADD COLUMN IF NOT EXISTS self-migrates a table created before these columns.
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS actions TEXT;
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS source TEXT;
-- `conversation_id` ties an exchange to a durable chat thread.
-- NULL means unscoped (voice / one-shot / REPL) — those still show up in the
-- conversation list as synthetic Voice · day groups.
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS conversation_id TEXT;
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS trace TEXT;
-- Edited messages keep the old version: each chat turn points at the turn it
-- followed (0 = first message; NULL = written before branching existed, then
-- it follows the previous such turn). `active_leaf` is the last turn of the
-- version currently shown (NULL = the newest turn).
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS parent_id BIGINT;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS active_leaf BIGINT;

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'app',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# DDL run at most once per process, not on every log_exchange() call — this
# function fires on EVERY completed exchange, often from several concurrent
# background workers, which made it the highest-frequency site of a pattern
# that caused a real, live deadlock (see memory/store.py's _ensure_schema for
# the full incident writeup: re-running multi-table DDL on every call took
# AccessExclusiveLock on both tables every time, and a concurrent connection
# touching them in a different relative order produced a classic AB/BA cycle).
# The advisory-lock key is shared across every self-migrating module in this
# project on purpose — schema DDL is rare and fast, so one system-wide mutex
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
            # Per-user scoping — additive NULL column; never backfill existing
            # rows (NULL = owner under user_scope owner semantics).
            user_scope.add_user_id_column(cur, "exchanges")
            db.mark_schema_current(cur, __name__, fp)
        conn.commit()
        _schema_ready = True


def _is_worker_source(source: str | None) -> bool:
    s = (source or "")
    return s.startswith(("task:", "schedule:", "watcher:", "initiative:", "ephemeral"))


def log_exchange(
    provider: str,
    model: str,
    query: str,
    response: str,
    actions: str | None = None,
    source: str | None = None,
    conversation_id: str | None = None,
) -> int | None:
    """Best-effort logging: a missing/unreachable DB must never break the CLI.
    Returns the new exchange id (so structured actions can be linked to it), or
    None if not written."""
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        with db.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                # A chat turn continues from the shown version's last turn; a
                # background worker's own exchange is not part of that chain.
                is_turn = bool(conversation_id) and not _is_worker_source(source)
                parent_id = None
                if is_turn:
                    cur.execute(
                        "SELECT active_leaf FROM conversations WHERE id = %s FOR UPDATE",
                        (conversation_id,),
                    )
                    row = cur.fetchone()
                    if row is not None and row[0] is not None:
                        parent_id = int(row[0])
                    else:
                        cur.execute(
                            "SELECT id FROM exchanges WHERE conversation_id = %s "
                            "AND COALESCE(source,'') !~ '^(task|schedule|watcher|ephemeral)' "
                            "ORDER BY created_at DESC, id DESC LIMIT 1",
                            (conversation_id,),
                        )
                        last = cur.fetchone()
                        parent_id = int(last[0]) if last else 0
                cur.execute(
                    "INSERT INTO exchanges "
                    "(provider, model, query, response, actions, source, conversation_id, user_id, parent_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    (
                        provider,
                        model,
                        query,
                        response,
                        actions or None,
                        source or None,
                        conversation_id or None,
                        user_scope.stamp_user_id(),
                        parent_id,
                    ),
                )
                new_id = cur.fetchone()[0]
                if conversation_id:
                    cur.execute(
                        "UPDATE conversations SET updated_at = now()"
                        + (", active_leaf = %s" if is_turn else "")
                        + " WHERE id = %s",
                        ((new_id, conversation_id) if is_turn else (conversation_id,)),
                    )
            conn.commit()
            if conversation_id:
                try:
                    from .conversations import maybe_generate_title

                    maybe_generate_title(conversation_id)
                except Exception:
                    pass
            return new_id
    except Exception as exc:
        print(f"[orchestrator] warning: failed to log exchange: {exc}", file=sys.stderr)
        return None


def latest_user_exchange_id(conversation_id: str) -> int | None:
    """The most recent non-worker exchange in this conversation — the manager
    turn the app should attach a live activity trace to. None if the DB is
    down or the thread has no user-facing exchanges yet."""
    if not conversation_id:
        return None
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        with db.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                scope_sql, scope_params = user_scope.scope_clause()
                cur.execute(
                    f"""
                    SELECT id FROM exchanges
                    WHERE conversation_id = %s AND {scope_sql}
                      AND (source IS NULL
                           OR (source NOT LIKE 'task:%%'
                               AND source NOT LIKE 'schedule:%%'))
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (conversation_id, *scope_params),
                )
                row = cur.fetchone()
                return int(row[0]) if row else None
    except Exception as exc:
        print(
            f"[orchestrator] warning: failed to look up latest exchange: {exc}",
            file=sys.stderr,
        )
        return None


def latest_exchange_id_for_source(source: str) -> int | None:
    """Most recent exchange logged with this exact ``source`` string
    (``task:t1:…`` / ``schedule:…``), IGNORING its conversation.

    NOTE: prefer :func:`latest_worker_exchange_id_for_source` when writing a
    task's trail — this source-only match can land on a stale row that belongs
    to a different conversation (local task ids reset per process, and
    schedule/watcher titles repeat), which is how a result used to leak into
    the wrong chat."""
    if not source:
        return None
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        with db.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                # `source` strings (task:t1:Title) repeat across USERS as well as
                # across restarts — scope, or one user's result lands on another's row.
                scope_sql, scope_params = user_scope.scope_clause()
                cur.execute(
                    f"""
                    SELECT id FROM exchanges
                    WHERE source = %s AND {scope_sql}
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (source, *scope_params),
                )
                row = cur.fetchone()
                return int(row[0]) if row else None
    except Exception as exc:
        print(
            f"[orchestrator] warning: failed to look up source exchange: {exc}",
            file=sys.stderr,
        )
        return None


def latest_worker_exchange_id_for_source(
    source: str, conversation_id: str | None
) -> int | None:
    """The worker's OWN exchange row for ``source``, constrained to the task's
    conversation.

    Unlike :func:`latest_exchange_id_for_source` — which matches on the source
    string ALONE — this also requires the row to be owned by the task's
    conversation: a task with a conversation matches only rows in that same
    conversation, and a conversation-less task (a watcher / schedule / any
    dispatch with no chat thread) matches only rows whose ``conversation_id``
    is NULL.

    That ownership check is load-bearing. Local task ids (``t1``, ``t2``, …)
    reset every process, and scheduled/watcher titles repeat on every fire, so
    the same ``task:tN:…`` / ``schedule:tN:…`` source string recurs across
    restarts. A bare source match can therefore land on a STALE row that
    belongs to a different conversation — which is exactly how a task's result
    used to get written onto whichever chat happened to hold the newest
    matching row. Scoping by conversation is what makes that impossible.

    Returns None when the DB is down or no owned row exists.
    """
    if not source:
        return None
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        with db.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                scope_sql, scope_params = user_scope.scope_clause()
                if conversation_id:
                    cur.execute(
                        f"""
                        SELECT id FROM exchanges
                        WHERE source = %s AND conversation_id = %s AND {scope_sql}
                        ORDER BY id DESC
                        LIMIT 1
                        """,
                        (source, conversation_id, *scope_params),
                    )
                else:
                    # Conversation-less (schedule / watcher) tasks are the ones
                    # whose source strings collide across users — scope matters most here.
                    cur.execute(
                        f"""
                        SELECT id FROM exchanges
                        WHERE source = %s AND conversation_id IS NULL AND {scope_sql}
                        ORDER BY id DESC
                        LIMIT 1
                        """,
                        (source, *scope_params),
                    )
                row = cur.fetchone()
                return int(row[0]) if row else None
    except Exception as exc:
        print(
            f"[orchestrator] warning: failed to look up worker source exchange: {exc}",
            file=sys.stderr,
        )
        return None


def find_parent_exchange_for_task(conversation_id: str, task_id: str) -> int | None:
    """The manager turn in this conversation that dispatched ``task_id``.

    Looks at recent non-worker traces for the task id rather than blindly
    taking the latest user-facing exchange — a follow-up message while the
    worker was still running would otherwise steal the outcome.
    """
    if not conversation_id or not task_id:
        return None
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        with db.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                scope_sql, scope_params = user_scope.scope_clause()
                cur.execute(
                    f"""
                    SELECT id, trace FROM exchanges
                    WHERE conversation_id = %s AND {scope_sql}
                      AND (source IS NULL
                           OR (source NOT LIKE 'task:%%'
                               AND source NOT LIKE 'schedule:%%'))
                    ORDER BY id DESC
                    LIMIT 20
                    """,
                    (conversation_id, *scope_params),
                )
                rows = cur.fetchall()
    except Exception as exc:
        print(
            f"[orchestrator] warning: failed to find parent exchange: {exc}",
            file=sys.stderr,
        )
        return None
    needle = str(task_id)
    for eid, raw in rows:
        parsed = _trace_as_dict(raw)
        for task in parsed.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            if (task.get("id") or task.get("task_id")) == needle:
                return int(eid)
        for entry in parsed.get("activity") or []:
            text = entry if isinstance(entry, str) else (entry or {}).get("text") or ""
            if needle in text:
                return int(eid)
    return None


def _trace_as_dict(raw) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def get_exchange_trace(exchange_id: int | None) -> dict:
    """One exchange's trace dict (activity/tasks/outcome/attachments), or {}
    if missing/unreachable. Used to surface a just-attached file (see
    outbound_files.py / the send_file tool) immediately in the /ask and
    /ask/stream responses, without waiting for the client to reload the
    conversation."""
    if not exchange_id:
        return {}
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return {}
    try:
        with db.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute("SELECT trace FROM exchanges WHERE id = %s", (exchange_id,))
                row = cur.fetchone()
                return _trace_as_dict(row[0] if row else None)
    except Exception:
        return {}


def merge_exchange_trace(exchange_id: int | None, patch: dict) -> None:
    """Best-effort: merge ``patch`` into an existing exchange trace.

    Activity lines append (deduped by text); tasks upsert by id; ``outcome``
    overwrites when provided; ``attachments`` (files aanya sends back, see
    outbound_files.py) append (deduped by id). Never raises.
    """
    if not exchange_id or not isinstance(patch, dict):
        return
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return
    try:
        with db.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute("SELECT trace FROM exchanges WHERE id = %s", (exchange_id,))
                row = cur.fetchone()
                current = _trace_as_dict(row[0] if row else None)
                if patch.get("activity"):
                    existing = list(current.get("activity") or [])
                    seen = {
                        (a if isinstance(a, str) else (a or {}).get("text") or "")
                        for a in existing
                    }
                    for entry in patch["activity"]:
                        text = entry if isinstance(entry, str) else (entry or {}).get("text") or ""
                        if text and text not in seen:
                            existing.append(entry if isinstance(entry, dict) else {"text": text})
                            seen.add(text)
                    current["activity"] = existing[-400:]
                if patch.get("tasks"):
                    by_id: dict = {}
                    for task in list(current.get("tasks") or []):
                        if isinstance(task, dict):
                            tid = task.get("id") or task.get("task_id")
                            if tid:
                                by_id[tid] = dict(task)
                    for task in patch["tasks"]:
                        if not isinstance(task, dict):
                            continue
                        tid = task.get("id") or task.get("task_id")
                        if not tid:
                            continue
                        prev = by_id.get(tid, {})
                        prev.update({k: v for k, v in task.items() if v is not None})
                        prev["id"] = tid
                        by_id[tid] = prev
                    current["tasks"] = list(by_id.values())
                if patch.get("outcome"):
                    current["outcome"] = patch["outcome"]
                if patch.get("attachments"):
                    existing_files = list(current.get("attachments") or [])
                    seen_ids = {f.get("id") for f in existing_files if isinstance(f, dict)}
                    for f in patch["attachments"]:
                        if isinstance(f, dict) and f.get("id") and f["id"] not in seen_ids:
                            existing_files.append(f)
                            seen_ids.add(f["id"])
                    current["attachments"] = existing_files
                # Inbound uploads the user attached to this turn — replace
                # (not append): one ask has one definitive list. Distinct
                # from outbound ``attachments`` (files aanya sends back).
                if patch.get("interjections"):
                    current["interjections"] = (list(current.get("interjections") or [])
                                                + [str(x) for x in patch["interjections"] if x])[-20:]
                if "user_attachments" in patch:
                    current["user_attachments"] = list(patch["user_attachments"] or [])
                cur.execute(
                    "UPDATE exchanges SET trace = %s WHERE id = %s",
                    (json.dumps(current, ensure_ascii=False, default=str), exchange_id),
                )
            conn.commit()
    except Exception as exc:
        print(
            f"[orchestrator] warning: failed to merge exchange trace: {exc}",
            file=sys.stderr,
        )


def update_exchange_trace(exchange_id: int | None, trace: dict) -> None:
    """Best-effort: persist the chat thought/activity trail onto an exchange.
    Never raises — a DB blip must not break the live stream.

    This is a full REPLACE of the trace column (unlike merge_exchange_trace's
    incremental merge) — session.trace_payload() (activity.py) has no notion
    of outbound-file attachments, so a blind replace here would silently wipe
    out anything core.run() already merged in via merge_exchange_trace before
    this fires (real ordering risk: /ask/stream calls this on every `task`
    event AND right after the run finishes, which is AFTER core.run() already
    did its own merge). Preserve whatever attachments are already on the row
    unless the caller explicitly provided some in `trace` itself.
    """
    if not exchange_id or not isinstance(trace, dict):
        return
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return
    try:
        with db.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                # Full REPLACE would wipe fields session.trace_payload()
                # doesn't know about — preserve outbound + inbound file
                # lists unless the caller set them explicitly.
                # ...and not only the attachments: core.run() merges `usage`
                # (per-run token/cache totals) before this fires, and this
                # replace was silently dropping it. Every key the caller did
                # not set is carried over; the caller's own keys win.
                cur.execute("SELECT trace FROM exchanges WHERE id = %s", (exchange_id,))
                row = cur.fetchone()
                existing = _trace_as_dict(row[0] if row else None)
                for key, value in existing.items():
                    if key not in trace and value not in (None, "", [], {}):
                        trace = {**trace, key: value}
                payload = json.dumps(trace, ensure_ascii=False, default=str)
                cur.execute(
                    "UPDATE exchanges SET trace = %s WHERE id = %s",
                    (payload, exchange_id),
                )
            conn.commit()
    except Exception as exc:
        print(
            f"[orchestrator] warning: failed to update exchange trace: {exc}",
            file=sys.stderr,
        )
