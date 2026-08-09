import os
import sys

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

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'tui',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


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
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(_SCHEMA)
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
