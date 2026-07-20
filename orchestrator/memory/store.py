import os
import sys

try:
    import psycopg
except ImportError:
    psycopg = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id SERIAL PRIMARY KEY,
    type TEXT NOT NULL,
    content TEXT NOT NULL,
    embedding FLOAT4[] NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS memory_state (
    id INTEGER PRIMARY KEY DEFAULT 1,
    consolidated_through_id INTEGER NOT NULL DEFAULT 0,
    CONSTRAINT single_row CHECK (id = 1)
);

INSERT INTO memory_state (id, consolidated_through_id)
VALUES (1, 0)
ON CONFLICT (id) DO NOTHING;
"""


def _connect():
    """Returns a live, schema-initialized connection, or None if the DB is
    unavailable — every function here degrades to a no-op/empty result in
    that case, matching logging_store.py's best-effort philosophy."""
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = psycopg.connect(dsn)
        with conn.cursor() as cur:
            cur.execute(_SCHEMA)
        conn.commit()
        return conn
    except Exception as exc:
        print(f"[orchestrator] warning: memory store unavailable: {exc}", file=sys.stderr)
        return None


def recent_exchanges(limit: int, within_minutes: int) -> list[dict]:
    """The most recent exchanges within the time window, oldest first (the
    order a conversation would actually read in)."""
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT query, response FROM exchanges
                WHERE created_at >= now() - (%s || ' minutes')::interval
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (within_minutes, limit),
            )
            rows = cur.fetchall()
        return [{"query": q, "response": r} for q, r in reversed(rows)]
    except Exception as exc:
        print(f"[orchestrator] warning: failed to read recent exchanges: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def all_memories() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, type, content, embedding FROM memories")
            rows = cur.fetchall()
        return [{"id": r[0], "type": r[1], "content": r[2], "embedding": r[3]} for r in rows]
    except Exception as exc:
        print(f"[orchestrator] warning: failed to read memories: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def insert_memory(type_: str, content: str, embedding: list[float]) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO memories (type, content, embedding) VALUES (%s, %s, %s)",
                (type_, content, embedding),
            )
        conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: failed to save memory: {exc}", file=sys.stderr)
    finally:
        conn.close()


def exchanges_since_marker() -> tuple[list[dict], int]:
    """Exchanges past the last consolidation marker (oldest first), and the
    highest exchange id among them — the value to advance the marker to
    once those exchanges have actually been consolidated."""
    conn = _connect()
    if conn is None:
        return [], 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT consolidated_through_id FROM memory_state WHERE id = 1")
            row = cur.fetchone()
            marker = row[0] if row else 0
            cur.execute(
                "SELECT id, query, response FROM exchanges WHERE id > %s ORDER BY id",
                (marker,),
            )
            rows = cur.fetchall()
        if not rows:
            return [], marker
        max_id = max(r[0] for r in rows)
        return [{"query": r[1], "response": r[2]} for r in rows], max_id
    except Exception as exc:
        print(f"[orchestrator] warning: failed to read exchanges for consolidation: {exc}", file=sys.stderr)
        return [], 0
    finally:
        conn.close()


def unconsolidated_count() -> int:
    exchanges, _ = exchanges_since_marker()
    return len(exchanges)


def advance_consolidation_marker(through_id: int) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE memory_state SET consolidated_through_id = %s WHERE id = 1",
                (through_id,),
            )
        conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: failed to advance consolidation marker: {exc}", file=sys.stderr)
    finally:
        conn.close()
