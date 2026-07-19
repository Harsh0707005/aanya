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
"""


def log_exchange(provider: str, model: str, query: str, response: str) -> None:
    """Best-effort logging: a missing/unreachable DB must never break the CLI."""
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return
    try:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(_SCHEMA)
                cur.execute(
                    "INSERT INTO exchanges (provider, model, query, response) VALUES (%s, %s, %s, %s)",
                    (provider, model, query, response),
                )
            conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: failed to log exchange: {exc}", file=sys.stderr)
