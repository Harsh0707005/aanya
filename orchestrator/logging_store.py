import json
import os
import sys
import threading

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
-- `conversation_id` ties an exchange to a durable TUI (or other) chat thread.
-- NULL means unscoped (voice / one-shot / REPL) — those still show up in the
-- TUI sidebar as synthetic Voice · day groups.
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS conversation_id TEXT;
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS trace TEXT;

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'tui',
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
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            cur.execute(_SCHEMA)
        _schema_ready = True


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
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO exchanges "
                    "(provider, model, query, response, actions, source, conversation_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    (
                        provider,
                        model,
                        query,
                        response,
                        actions or None,
                        source or None,
                        conversation_id or None,
                    ),
                )
                new_id = cur.fetchone()[0]
                if conversation_id:
                    cur.execute(
                        "UPDATE conversations SET updated_at = now() WHERE id = %s",
                        (conversation_id,),
                    )
            conn.commit()
            return new_id
    except Exception as exc:
        print(f"[orchestrator] warning: failed to log exchange: {exc}", file=sys.stderr)
        return None


def latest_user_exchange_id(conversation_id: str) -> int | None:
    """The most recent non-worker exchange in this conversation — the manager
    turn the PWA should attach a live activity trace to. None if the DB is
    down or the thread has no user-facing exchanges yet."""
    if not conversation_id:
        return None
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id FROM exchanges
                    WHERE conversation_id = %s
                      AND (source IS NULL
                           OR (source NOT LIKE 'task:%%'
                               AND source NOT LIKE 'schedule:%%'))
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (conversation_id,),
                )
                row = cur.fetchone()
                return int(row[0]) if row else None
    except Exception as exc:
        print(
            f"[orchestrator] warning: failed to look up latest exchange: {exc}",
            file=sys.stderr,
        )
        return None


def update_exchange_trace(exchange_id: int | None, trace: dict) -> None:
    """Best-effort: persist the PWA thought/activity trail onto an exchange.
    Never raises — a DB blip must not break the live stream."""
    if not exchange_id or not isinstance(trace, dict):
        return
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return
    try:
        payload = json.dumps(trace, ensure_ascii=False, default=str)
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            _ensure_schema(conn)
            with conn.cursor() as cur:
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
