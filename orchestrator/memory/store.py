import contextlib
import difflib
import json
import os
import re
import sys
import threading

from .. import db, deployment
from .. import user_scope
from .redact import redact

try:
    import psycopg
except ImportError:
    psycopg = None

_SCHEMA = """
-- Also defined in logging_store.py — IF NOT EXISTS makes creating it here
-- too harmless, and lets clear_all() below work even if that module has
-- never run in this process (e.g. DATABASE_URL was only just configured).
CREATE TABLE IF NOT EXISTS exchanges (
    id SERIAL PRIMARY KEY,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    query TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- self-migrate the actions/source columns (see logging_store.py) for older tables.
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS actions TEXT;
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS conversation_id TEXT;
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS trace TEXT;

-- Durable chat threads (also created by logging_store /
-- conversations.py — IF NOT EXISTS keeps all three paths aligned).
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'app',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS memories (
    id SERIAL PRIMARY KEY,
    type TEXT NOT NULL,
    content TEXT NOT NULL,
    embedding FLOAT4[] NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Memory-quality columns (self-migrating for pre-existing rows).
-- confidence: 1.0 = user stated it explicitly, lower = LLM-inferred.
-- source_exchange_id: provenance — the exchange this fact came from.
-- superseded_by: if a newer fact replaced this one, that memory's id (old row
--   kept for history, but filtered out of normal retrieval).
-- valid_until: soft expiry.
-- last_accessed_at / access_count: usage-based ranking + eventual pruning.
ALTER TABLE memories ADD COLUMN IF NOT EXISTS confidence FLOAT4 NOT NULL DEFAULT 0.7;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS source_exchange_id INTEGER;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS superseded_by INTEGER;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS valid_until TIMESTAMPTZ;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS last_accessed_at TIMESTAMPTZ;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS access_count INTEGER NOT NULL DEFAULT 0;
-- archived: the "cold storage" tier for old, rarely-touched memories — still
-- fully searchable on demand (include_archived=True), but excluded from the
-- default per-turn context so a fact nobody has needed in months doesn't
-- keep spending prompt budget forever. Set by consolidate.archive_stale_memories().
ALTER TABLE memories ADD COLUMN IF NOT EXISTS archived BOOLEAN NOT NULL DEFAULT false;
-- Full-text index for the keyword half of hybrid retrieval (built-in, no dep).
CREATE INDEX IF NOT EXISTS memories_fts_idx ON memories USING gin (to_tsvector('english', content));

-- Entities: first-class things memories attach to (a person, project, company,
-- service, place, ...). `summary` is a rolling paragraph rewritten during
-- consolidation — a cheap "what is this thing" without pulling every fact.
CREATE TABLE IF NOT EXISTS entities (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'thing',
    summary TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS entities_name_lower_idx ON entities (lower(name));

-- Aliases resolve a vague reference ("the food thing") to a canonical entity.
CREATE TABLE IF NOT EXISTS entity_aliases (
    id SERIAL PRIMARY KEY,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    alias TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS entity_aliases_lower_idx ON entity_aliases (lower(alias));

-- Which memories are attached to which entities (many-to-many).
CREATE TABLE IF NOT EXISTS memory_entities (
    memory_id INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    PRIMARY KEY (memory_id, entity_id)
);

-- Directed edges between entities (the graph): "Bistro uses Stripe", etc.
CREATE TABLE IF NOT EXISTS relations (
    id SERIAL PRIMARY KEY,
    from_entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    to_entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'related_to',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (from_entity_id, to_entity_id, kind)
);

-- Episodic memory: a session/work-arc summarized as a narrative unit — the
-- "remember when we fixed that payment thing" layer, between raw turns and
-- atomic facts. Embedded for semantic recall; linked to the entities it touched.
CREATE TABLE IF NOT EXISTS episodes (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    narrative TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT '',
    embedding FLOAT4[],
    started_at TIMESTAMPTZ,
    ended_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS episode_entities (
    episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    PRIMARY KEY (episode_id, entity_id)
);

-- Structured action history: one row per tool call (was only a semicolon
-- string on exchanges). Makes "how many times did you touch X this week",
-- "did that call succeed", "what did you do while I was out" real queries.
CREATE TABLE IF NOT EXISTS actions (
    id SERIAL PRIMARY KEY,
    exchange_id INTEGER,
    tool_name TEXT NOT NULL,
    args_preview TEXT,
    status TEXT NOT NULL DEFAULT 'ok',
    duration_ms INTEGER,
    source TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS actions_tool_idx ON actions (tool_name);
CREATE INDEX IF NOT EXISTS actions_created_idx ON actions (created_at);

-- Learned procedures: frequently-repeated successful tool sequences, mined
-- from the action log (e.g. deploy -> check logs).
CREATE TABLE IF NOT EXISTS procedures (
    id SERIAL PRIMARY KEY,
    steps TEXT NOT NULL,
    support_count INTEGER NOT NULL DEFAULT 1,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (steps)
);

-- Durable "how to use this tool correctly" knowledge, learned from a call that
-- FAILED on a usage error followed by one that worked. Keyed per tool so it can
-- be injected only when that tool is actually on the table.
CREATE TABLE IF NOT EXISTS lessons (
    id SERIAL PRIMARY KEY,
    tool_name TEXT NOT NULL,
    lesson TEXT NOT NULL,
    support_count INTEGER NOT NULL DEFAULT 1,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tool_name, lesson)
);
CREATE INDEX IF NOT EXISTS lessons_tool_idx ON lessons (tool_name);

ALTER TABLE actions ADD COLUMN IF NOT EXISTS result_preview TEXT;

-- Full-fidelity arguments (redacted, capped — see workflows/capture.py), kept
-- SEPARATE from args_preview (a short string preview used by tool lessons and
-- procedure mining, and safe to inject into a live prompt). full_args is only
-- ever read by the background workflow-capture process, never injected into
-- any conversation prompt, so it can afford to hold the real JSON a saved
-- workflow's steps need to replay exactly — args_preview alone (60-600 chars,
-- a key=value string, not valid JSON) isn't enough to reconstruct a runnable
-- step from.
ALTER TABLE actions ADD COLUMN IF NOT EXISTS full_args TEXT;

CREATE TABLE IF NOT EXISTS memory_state (
    id INTEGER PRIMARY KEY DEFAULT 1,
    consolidated_through_id INTEGER NOT NULL DEFAULT 0,
    CONSTRAINT single_row CHECK (id = 1)
);

ALTER TABLE memory_state ADD COLUMN IF NOT EXISTS mined_through_action_id INTEGER NOT NULL DEFAULT 0;

INSERT INTO memory_state (id, consolidated_through_id)
VALUES (1, 0)
ON CONFLICT (id) DO NOTHING;
"""

# ---------------- pgvector side tables (optional accelerator) ----------------
# Nearest-neighbour retrieval used to load EVERY memory's FLOAT4[] embedding
# into Python on every core.run (measured: ~7,959 rows, ~46 MB, 1.8s just to
# fetch, ~3s for the whole semantic stage). pgvector turns that into one
# indexed ORDER BY ... <=> ... LIMIT n query.
#
# Deliberately SIDE TABLES, not a new column on `memories`/`episodes`:
#   * the existing `embedding FLOAT4[]` columns and every existing row stay
#     byte-for-byte untouched (a hard constraint — memory must never be
#     modified or lost by this), and the full-scan path keeps reading them;
#   * state_sync copies `memories`/`episodes` to the EC2 server with
#     SELECT * — the server has no pgvector, so a vector-typed column on those
#     tables would break the push. state_sync's table list is explicit, so a
#     table it has never heard of is simply never synced;
#   * ON DELETE CASCADE keeps them consistent with the rows they shadow.
# Everything here is conditional on the extension being installed: without it
# the DO block is a no-op, `vector_available()` is False, and retrieval runs
# exactly the pre-pgvector full-scan code.
_VECTOR_DIM = 1536

_VECTOR_SCHEMA = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        CREATE TABLE IF NOT EXISTS memory_vectors (
            memory_id INTEGER PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
            embedding vector(1536) NOT NULL
        );
        CREATE TABLE IF NOT EXISTS episode_vectors (
            episode_id INTEGER PRIMARY KEY REFERENCES episodes(id) ON DELETE CASCADE,
            embedding vector(1536) NOT NULL
        );
    END IF;
END
$$;
"""



# DDL guard: run the schema-migration block AT MOST ONCE per process, not on
# every single connection.
#
# Before this, _connect() re-executed the full multi-statement CREATE
# TABLE/ALTER TABLE block (13 tables) on literally every call, taking
# AccessExclusiveLock on all 13 in a row each time. That caused a real, live
# deadlock: exchanges_since_marker() queries memory_state THEN exchanges in
# one transaction — the opposite relative order from this schema's own DDL
# (exchanges first, memory_state last, 13th of 13) — so a concurrent
# _connect() call (e.g. a background task's tool call, racing the detached
# consolidation subprocess) could hold exchanges while the other held
# memory_state, and vice versa: a textbook AB/BA cycle. IF NOT EXISTS DDL is
# idempotent and only meaningfully needs to run once per process lifetime, so
# re-running it on every call was pure waste that also happened to create
# this hazard.
_schema_ready = False
_schema_lock = threading.Lock()

# Arbitrary shared key for a Postgres advisory lock, held only for the
# duration of the DDL transaction (released automatically at commit). Not
# strictly needed once the flag above is in place — that alone removes the
# race for the overwhelming majority of real traffic, since most connections
# share one long-running process — but this is the standard, cheap idiom for
# the residual case: two SEPARATE processes (e.g. aanya-server and a
# freshly-spawned consolidation subprocess) racing their very first
# _connect() call against a cold database. Shared across every self-migrating
# module in this project on purpose — schema DDL is rare and fast, so one
# system-wide mutex for it is simpler than a lock per table set and just as
# effective.
_SCHEMA_LOCK_KEY = 727001


# Separate key from the schema lock above — a consolidation run and a schema
# migration have nothing to do with each other and must never block one another.
_CONSOLIDATION_LOCK_KEY = 727002


@contextlib.contextmanager
def consolidation_lock():
    """Yields True if THIS process may consolidate, False if another already is.

    Consolidation reads the unconsolidated backlog, extracts facts from it, and
    only advances the marker at the very end. Two runs overlapping therefore
    both see the same backlog and both extract the same facts — and neither can
    dedup against the other, because each snapshots `all_memories()` once at the
    start and never sees rows the other inserts afterwards.

    That is not hypothetical: a run reporting "9 memories" actually created 70,
    because a second run was started concurrently by the live voice process.
    Measured afterwards, the duplicate pairs scored 0.95-0.96 cosine — well
    above the dedup threshold — so they would have been caught easily had a
    single process seen both. The defect was concurrency, not the threshold.

    Deliberately pg_try_advisory_lock (non-blocking): a skipped run costs
    nothing, since the marker has not advanced and the very next trigger
    picks the same backlog up. Queueing instead would just run the duplicate
    work later. Session-scoped, so closing the connection always releases it,
    even if this process is killed mid-run.
    """
    conn = _connect()
    if conn is None:
        # No database: nothing else can be consolidating either, and every
        # store call downstream degrades to a no-op. Don't block the caller.
        yield True
        return
    acquired = False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_CONSOLIDATION_LOCK_KEY,))
            acquired = bool(cur.fetchone()[0])
        conn.commit()
        yield acquired
    finally:
        try:
            if acquired:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (_CONSOLIDATION_LOCK_KEY,))
                conn.commit()
        except Exception:
            pass  # closing the connection releases it anyway
        try:
            conn.close()
        except Exception:
            pass


_OWNER_UUID_SQL = "'00000000-0000-0000-0000-000000000001'::uuid"


_GLOBAL_UNIQUE_STATEMENTS = (
    "CREATE UNIQUE INDEX IF NOT EXISTS entities_name_lower_idx ON entities (lower(name));",
    "CREATE UNIQUE INDEX IF NOT EXISTS entity_aliases_lower_idx ON entity_aliases (lower(alias));",
)


def _schema_sql() -> str:
    """The base schema. In production the two GLOBAL uniqueness indexes are
    left out — re-running them on every process start would re-create (and,
    once per-user duplicates exist, FAIL on) the very indexes the isolation
    hook below replaced."""
    if not deployment.is_production():
        return _SCHEMA
    sql = _SCHEMA
    for stmt in _GLOBAL_UNIQUE_STATEMENTS:
        sql = sql.replace(stmt, "")
    return sql


def production_isolation_schema(cur) -> None:
    """Make two uniqueness rules per-user (production only; additive in effect —
    the new indexes are strictly looser than the ones they replace, no row is
    touched):

    * procedures: UNIQUE(steps) was global, so a second user's identical tool
      sequence bumped the FIRST user's row and never got their own.
    * entity_aliases: UNIQUE(lower(alias)) was global, so a second user adding
      an alias another user already had silently got nothing.
    * entities: UNIQUE(lower(name)) was global (see below).
    """
    cur.execute("ALTER TABLE procedures DROP CONSTRAINT IF EXISTS procedures_steps_key")
    cur.execute("DROP INDEX IF EXISTS procedures_steps_key")
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS procedures_uniq_user_idx "
        f"ON procedures (steps, (COALESCE(user_id, {_OWNER_UUID_SQL})))"
    )
    # entities.name was UNIQUE across ALL users: a second user creating an
    # entity the first already had ("Harsh", "Aanya") hit the index, failed
    # silently, and ended up with no entity at all.
    cur.execute("DROP INDEX IF EXISTS entities_name_lower_idx")
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS entities_uniq_user_idx "
        f"ON entities (lower(name), (COALESCE(user_id, {_OWNER_UUID_SQL})))"
    )
    cur.execute("DROP INDEX IF EXISTS entity_aliases_lower_idx")
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS entity_aliases_uniq_entity_idx "
        "ON entity_aliases (entity_id, lower(alias))"
    )


def _schema_fingerprint() -> str:
    return db.schema_fingerprint(__file__)


def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:  # another thread in this process may have just finished
            return
        # Once per code version, not once per process (see db.schema_current):
        # the detached learner subprocesses used to re-run the 17 ALTER
        # TABLEs below on every spawn and deadlock the brain's reads.
        fp = _schema_fingerprint()
        if db.schema_current(conn, __name__, fp):
            _schema_ready = True
            return
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            cur.execute(_schema_sql())
            cur.execute(_VECTOR_SCHEMA)
            cur.execute(f"CREATE INDEX IF NOT EXISTS exchanges_chat_fts ON exchanges USING gin (({_CHAT_TEXT}))")
            # Per-user scoping foundation (application-layer only — see
            # user_scope.py's module docstring; RLS is explicit future
            # hardening). Purely additive: a fresh column on every one of
            # these tables, defaulting every pre-existing row to NULL (never
            # backfilled/migrated — see the project's own constraints on
            # this). `exchanges` is owned by logging_store's CREATE TABLE
            # but lives in the same DB; we add the column here too so
            # memory reads (recent_work/recent_exchanges/get_exchange) and
            # consolidation can scope/group by user even if logging_store
            # hasn't been imported yet this process.
            for _table in (
                "memories", "entities", "relations", "episodes",
                "actions", "procedures", "lessons", "exchanges",
            ):
                user_scope.add_user_id_column(cur, _table)
            if deployment.is_production():
                from .. import shared_knowledge

                shared_knowledge.production_schema(cur, "lessons")
                production_isolation_schema(cur)
            db.mark_schema_current(cur, __name__, fp)
        conn.commit()
        _schema_ready = True


def _connect():
    """Returns a live, schema-initialized connection, or None if the DB is
    unavailable — every function here degrades to a no-op/empty result in
    that case, matching logging_store.py's best-effort philosophy."""
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        _ensure_schema(conn)
        return conn
    except Exception as exc:
        print(f"[orchestrator] warning: memory store unavailable: {exc}", file=sys.stderr)
        return None



def recent_work(limit: int = 6, within_hours: int = 24) -> list[dict]:
    """The distinct things worked on lately, newest first.

    Separate from recent_exchanges because it answers a different question.
    Conversation replay is bounded to a short window so a follow-up has
    something to attach to; this is for resolving WHICH thing a bare reference
    means ("the server", "that instance") long after the conversation window
    has closed.
    """
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT DISTINCT ON (COALESCE(source, 'chat'))
                       COALESCE(source, 'chat') AS src, query, created_at
                FROM exchanges
                WHERE created_at >= now() - (%s || ' hours')::interval
                  AND (source IS NULL OR source NOT LIKE 'ephemeral:%%')
                  AND {scope_sql}
                ORDER BY COALESCE(source, 'chat'), created_at DESC
                """,
                (within_hours, *scope_params),
            )
            rows = cur.fetchall()
        rows.sort(key=lambda r: r[2], reverse=True)
        return [{"source": r[0], "query": r[1], "created_at": r[2]} for r in rows[:limit]]
    except Exception:
        return []
    finally:
        conn.close()


# What a past chat is searched by. The index below is built on exactly this expression.
_CHAT_TEXT = "to_tsvector('english', left(coalesce(query, ''), 4000) || ' ' || left(coalesce(response, ''), 8000))"


def search_exchanges(query: str, limit: int = 5) -> list[dict]:
    """Past messages (the person's own chats only) that talk about this, best
    first: {when, asked, snippet, conversation_id}. Facts are distilled into
    memories later and only some of them are, so "what did we plan for the
    party?" asked in a new chat needs the chats themselves."""
    words = [w for w in re.findall(r"[^\W_]{3,}", query or "", re.UNICODE)][:12]
    if not words:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"""
                WITH q AS (SELECT to_tsquery('english', %s) AS any_of)
                SELECT created_at, query, conversation_id,
                       ts_headline('english', left(coalesce(response, ''), 8000), q.any_of,
                                   'MaxWords=55, MinWords=25, MaxFragments=2, StartSel="", StopSel=""'),
                       ts_rank_cd({_CHAT_TEXT}, q.any_of) AS score
                FROM exchanges, q
                WHERE {_CHAT_TEXT} @@ q.any_of AND {scope_sql}
                  AND (source IS NULL OR source NOT LIKE 'ephemeral%%')
                ORDER BY score DESC, created_at DESC LIMIT %s
                """,
                (" | ".join(words), *scope_params, int(limit)),
            )
            return [{"when": r[0], "asked": " ".join(str(r[1] or "").split())[:160], "conversation_id": r[2],
                     "snippet": " ".join(str(r[3] or "").split())[:520]} for r in cur.fetchall()]
    except Exception as exc:
        print(f"[orchestrator] warning: failed to search past chats: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def recent_exchanges(limit: int, within_minutes: int) -> list[dict]:
    """The most recent exchanges within the time window, oldest first (the
    order a conversation would actually read in)."""
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, query, response, actions, source FROM exchanges
                WHERE created_at >= now() - (%s || ' minutes')::interval
                  AND (source IS NULL OR source NOT LIKE 'ephemeral:%%')
                  AND {scope_sql}
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (within_minutes, *scope_params, limit),
            )
            rows = cur.fetchall()
        return [
            {"id": i, "query": q, "response": r, "actions": a, "source": s}
            for i, q, r, a, s in reversed(rows)
        ]
    except Exception as exc:
        print(f"[orchestrator] warning: failed to read recent exchanges: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def get_exchange(exchange_id: int) -> dict | None:
    """One exchange by id — used by workflows/capture.py to see the request
    and final answer for the specific task it's deciding whether to save."""
    conn = _connect()
    if conn is None:
        return None
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, query, response, source FROM exchanges "
                f"WHERE id = %s AND {scope_sql}",
                (exchange_id, *scope_params),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return {"id": row[0], "query": row[1], "response": row[2], "source": row[3]}
    except Exception as exc:
        print(f"[orchestrator] warning: failed to read exchange {exchange_id}: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


_MEMORY_COLS_LIST = [
    "id", "type", "content", "embedding", "confidence", "superseded_by",
    "valid_until", "created_at", "last_accessed_at", "access_count", "archived",
]
_MEMORY_COLS = ", ".join(_MEMORY_COLS_LIST)


def _row_to_memory(r) -> dict:
    return dict(zip(_MEMORY_COLS_LIST, r))


def _memory_where(include_superseded: bool, include_archived: bool) -> tuple[str, tuple]:
    """WHERE clause (with its %s params) for the memories table, ALWAYS
    including the per-user scope clause — see user_scope.py. Owner scope
    covers pre-existing NULL-user_id rows too, so this is purely additive
    for every caller that predates accounts."""
    clauses = []
    params: list = []
    if not include_superseded:
        clauses.append("superseded_by IS NULL AND (valid_until IS NULL OR valid_until > now())")
    if not include_archived:
        clauses.append("archived = false")
    scope_sql, scope_params = user_scope.scope_clause()
    clauses.append(scope_sql)
    params.extend(scope_params)
    return " WHERE " + " AND ".join(clauses), tuple(params)


def all_memories(include_superseded: bool = False, include_archived: bool = False) -> list[dict]:
    """Every current memory the effective user can see. By default excludes
    superseded/expired/archived ones so retrieval only sees what's currently
    true and actively relevant; pass include_superseded/include_archived to
    see the full history or to search on demand into the cold-storage tier."""
    conn = _connect()
    if conn is None:
        return []
    try:
        where, where_params = _memory_where(include_superseded, include_archived)
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_MEMORY_COLS} FROM memories{where}", where_params)
            rows = cur.fetchall()
        return [_row_to_memory(r) for r in rows]
    except Exception as exc:
        print(f"[orchestrator] warning: failed to read memories: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def count_memories(include_superseded: bool = False, include_archived: bool = False) -> int:
    """Count of memories visible to the effective user (same filters as
    ``all_memories``). Best-effort — returns 0 on store failure."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        where, where_params = _memory_where(include_superseded, include_archived)
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM memories{where}", where_params)
            return int(cur.fetchone()[0])
    except Exception as exc:
        print(f"[orchestrator] warning: failed to count memories: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


def list_memories_page(
    limit: int,
    offset: int,
    include_superseded: bool = False,
    include_archived: bool = False,
) -> list[dict]:
    """Paginated memories for the effective user, newest ``created_at`` first.
    Same filter semantics as ``all_memories``. Best-effort — returns [] on
    store failure."""
    conn = _connect()
    if conn is None:
        return []
    try:
        where, where_params = _memory_where(include_superseded, include_archived)
        limit = max(0, int(limit))
        offset = max(0, int(offset))
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_MEMORY_COLS} FROM memories{where} "
                "ORDER BY created_at DESC LIMIT %s OFFSET %s",
                (*where_params, limit, offset),
            )
            rows = cur.fetchall()
        return [_row_to_memory(r) for r in rows]
    except Exception as exc:
        print(f"[orchestrator] warning: failed to list memories page: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def insert_memory(
    type_: str,
    content: str,
    embedding: list[float],
    confidence: float = 0.7,
    source_exchange_id: int | None = None,
) -> int | None:
    """Insert a memory, returning its new id (needed to attach entities).
    Stamped with the effective user (defaults to the owner — see
    user_scope.py) so a fresh memory is always attributable, even though
    pre-existing rows stay NULL. Time-sensitive wording gets a check-by date
    (freshness.py), and a memory saved without a source is noted so the
    turn's exchange becomes its source when the turn is logged
    (provenance.py)."""
    from . import provenance
    from .freshness import check_by

    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO memories (type, content, embedding, confidence, source_exchange_id, user_id, valid_until) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (type_, content, embedding, confidence, source_exchange_id, user_scope.stamp_user_id(),
                 check_by(content)),
            )
            new_id = cur.fetchone()[0]
            _write_vector(cur, "memory_vectors", "memory_id", new_id, embedding)
        conn.commit()
        invalidate_scan_cache()
        if source_exchange_id is None:
            provenance.note(new_id)
        return new_id
    except Exception as exc:
        print(f"[orchestrator] warning: failed to save memory: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def supersede_memory(old_id: int, new_id: int) -> None:
    """Mark old_id as replaced by new_id — kept for history, hidden from
    normal retrieval (supersession over deletion)."""
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                f"UPDATE memories SET superseded_by = %s WHERE id = %s AND {scope_sql}",
                (new_id, old_id, *scope_params),
            )
        conn.commit()
        invalidate_scan_cache()
    except Exception as exc:
        print(f"[orchestrator] warning: failed to supersede memory: {exc}", file=sys.stderr)
    finally:
        conn.close()


def update_memory(
    memory_id: int, content: str, embedding: list[float], confidence: float | None = None
) -> bool:
    """Rewrite a memory in place. The check-by date follows the new wording
    (see freshness.py); ``confidence`` is set when given (1.0 for a person's
    own correction)."""
    from .freshness import check_by

    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            # Scoped: memory ids are small sequential integers the model can
            # name (update_memory / forget take one), so an unscoped id UPDATE
            # let any user rewrite any other user's memory.
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "UPDATE memories SET content = %s, embedding = %s, valid_until = %s, "
                f"confidence = COALESCE(%s, confidence) WHERE id = %s AND {scope_sql}",
                (content, embedding, check_by(content), confidence, memory_id, *scope_params),
            )
            ok = cur.rowcount > 0
            if ok:
                _write_vector(cur, "memory_vectors", "memory_id", memory_id, embedding)
        conn.commit()
        invalidate_scan_cache()
        return ok
    except Exception as exc:
        print(f"[orchestrator] warning: failed to update memory: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def delete_memory(memory_id: int) -> bool:
    """Forget a memory, including every older wording it replaced (rows whose
    superseded_by chain leads to it) — forgetting must not leave the old text
    stored. Returns True if the memory existed for this user."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT 1 FROM memories WHERE id = %s AND {scope_sql}", (memory_id, *scope_params))
            ok = cur.fetchone() is not None
            if ok:
                cur.execute(
                    f"""
                    WITH RECURSIVE chain(id) AS (
                        SELECT %s::int
                        UNION
                        SELECT m.id FROM memories m JOIN chain c ON m.superseded_by = c.id
                    )
                    DELETE FROM memories WHERE id IN (SELECT id FROM chain) AND {scope_sql}
                    """,
                    (memory_id, *scope_params),
                )
        conn.commit()
        invalidate_scan_cache()
        return ok
    except Exception as exc:
        print(f"[orchestrator] warning: failed to delete memory: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def archive_stale_memories(older_than_days: int = 90, max_access_count: int = 0) -> int:
    """Move old, rarely-used memories into the archive tier: excluded from
    default retrieval/context (`all_memories()`, `keyword_search()`,
    `entity_neighborhood()` all default to hiding them) but never deleted —
    still fully searchable on demand via `include_archived=True`. Never
    touches an already-superseded row (already hidden by that mechanism) or
    anything genuinely used recently. One bulk UPDATE, run periodically from
    consolidation. Returns how many rows were archived."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            # Archive only the caller's own memories (consolidation runs this
            # once per user group under acting_as), never everyone's at once.
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                f"UPDATE memories SET archived = true WHERE {scope_sql} "
                "AND archived = false AND superseded_by IS NULL "
                "AND created_at < now() - (%s || ' days')::interval "
                "AND access_count <= %s "
                "AND (last_accessed_at IS NULL "
                "     OR last_accessed_at < now() - (%s || ' days')::interval)",
                (*scope_params, older_than_days, max_access_count, older_than_days),
            )
            n = cur.rowcount
        conn.commit()
        invalidate_scan_cache()
        return n
    except Exception as exc:
        print(f"[orchestrator] warning: failed to archive stale memories: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


def set_memory_sources(memory_ids: list[int], exchange_id: int) -> None:
    """Record ``exchange_id`` as the source of memories saved without one."""
    if not memory_ids:
        return
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "UPDATE memories SET source_exchange_id = %s "
                f"WHERE id = ANY(%s) AND source_exchange_id IS NULL AND {scope_sql}",
                (exchange_id, list(memory_ids), *scope_params),
            )
        conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: failed to record memory sources: {exc}", file=sys.stderr)
    finally:
        conn.close()


def confirm_memory(memory_id: int) -> bool:
    """A person said this memory is still true: trust it fully and restart its
    check-by clock (a time-sensitive fact gets a fresh date; anything else
    loses its expiry). It comes back out of archive if it was there."""
    from .freshness import check_by

    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT content FROM memories WHERE id = %s AND {scope_sql}", (memory_id, *scope_params))
            row = cur.fetchone()
            if row is None:
                return False
            cur.execute(
                "UPDATE memories SET valid_until = %s, confidence = 1.0, archived = FALSE "
                f"WHERE id = %s AND {scope_sql}",
                (check_by(row[0]), memory_id, *scope_params),
            )
        conn.commit()
        return True
    except Exception as exc:
        print(f"[orchestrator] warning: failed to confirm memory: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def touch_memories(memory_ids: list[int]) -> None:
    """Record that these memories were just retrieved (usage-based ranking)."""
    if not memory_ids:
        return
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "UPDATE memories SET last_accessed_at = now(), access_count = access_count + 1 "
                f"WHERE id = ANY(%s) AND {scope_sql}",
                (list(memory_ids), *scope_params),
            )
        conn.commit()
    except Exception:
        pass  # best-effort telemetry; never worth surfacing
    finally:
        conn.close()


def keyword_search(
    query_text: str,
    limit: int = 20,
    include_superseded: bool = False,
    include_archived: bool = False,
) -> list[dict]:
    """Postgres full-text (BM25-ish) search over current memory content — the
    keyword half of hybrid retrieval, catching exact tokens semantic search
    misses. Returns memories with a 'text_rank' score, ordered by rank desc."""
    conn = _connect()
    if conn is None or not query_text.strip():
        return []
    try:
        where, where_params = _memory_where(include_superseded, include_archived)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_MEMORY_COLS}, "
                "ts_rank(to_tsvector('english', content), plainto_tsquery('english', %s)) AS rank "
                f"FROM memories{where} AND "
                "to_tsvector('english', content) @@ plainto_tsquery('english', %s) "
                "ORDER BY rank DESC LIMIT %s",
                (query_text, *where_params, query_text, limit),
            )
            rows = cur.fetchall()
        out = []
        for r in rows:
            m = _row_to_memory(r)
            m["text_rank"] = float(r[-1])  # ts_rank is always the last selected column
            out.append(m)
        return out
    except Exception as exc:
        print(f"[orchestrator] warning: keyword search failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def keyword_search_any(
    query_text: str,
    limit: int = 20,
    include_superseded: bool = False,
    include_archived: bool = False,
    min_token_len: int = 5,
) -> list[dict]:
    """Full-text search matching ANY of the query's longer tokens (OR), for
    when the strict AND query finds little: a rare proper noun ("orderly")
    should still pull every memory that mentions it even when the rest of the
    sentence matches nothing."""
    toks = [t for t in re.findall(r"[a-z0-9][a-z0-9_\-]*", (query_text or "").lower())
            if len(t) >= min_token_len and t not in _GENERIC_ENTITY_TERMS]
    if not toks:
        return []
    tsq = " | ".join(dict.fromkeys(toks))
    conn = _connect()
    if conn is None:
        return []
    try:
        where, where_params = _memory_where(include_superseded, include_archived)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_MEMORY_COLS}, "
                "ts_rank(to_tsvector('english', content), to_tsquery('english', %s)) AS rank "
                f"FROM memories{where} AND "
                "to_tsvector('english', content) @@ to_tsquery('english', %s) "
                "ORDER BY rank DESC LIMIT %s",
                (tsq, *where_params, tsq, limit),
            )
            rows = cur.fetchall()
        out = []
        for r in rows:
            m = _row_to_memory(r)
            m["text_rank"] = float(r[-1])
            out.append(m)
        return out
    except Exception as exc:
        print(f"[orchestrator] warning: keyword_search_any failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


# ---------------- entity graph ----------------

# ---------------------------------------------------------------------------
# Entity canonicalisation.
#
# The graph accumulated dozens of near-duplicate entities for one thing
# ("Ishita Master", "Ishita Rohit Master", "Ishita Master's PhD
# defense deck", "Ishita PhD Defense Deck", ...) because extraction named
# things slightly differently each batch and get_or_create_entity only matched
# an exact lowercase name. Facts about one thing ended up split across many
# rows, and retrieval showed several near-identical entity summaries.
#
# Two mechanisms, both additive: new names are matched against existing names
# AND aliases after normalisation (possessives, punctuation, spacing), and an
# entity can be MERGED into a canonical one — its memories/episodes/relations
# are re-pointed, its name becomes an alias, and the row stays (merged_into
# set) so nothing is deleted and old ids keep resolving.
# ---------------------------------------------------------------------------
_entity_merge_schema_ready = False
_entity_merge_schema_lock = threading.Lock()


def _ensure_entity_merge_column(conn) -> None:
    global _entity_merge_schema_ready
    if _entity_merge_schema_ready:
        return
    with _entity_merge_schema_lock:
        if _entity_merge_schema_ready:
            return
        try:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE entities ADD COLUMN IF NOT EXISTS merged_into INTEGER")
            conn.commit()
            _entity_merge_schema_ready = True
        except Exception:
            conn.rollback()


def normalize_entity_name(name: str) -> str:
    """Case/punctuation/possessive-insensitive key: "Ishita Master's CV" and
    "ishita master cv" share one key. Paths keep their slashes so two
    different files never collide."""
    text = (name or "").strip().lower()
    text = re.sub(r"[’']s\b", "", text)          # possessives
    text = re.sub(r"[^a-z0-9/]+", " ", text)       # punctuation -> space
    return re.sub(r"\s+", " ", text).strip()


def find_entity_canonical(name: str) -> int | None:
    """Resolve a name to an existing entity WITHOUT creating one: exact name,
    an alias, or the same normalised key as a name/alias. Follows merged_into
    so a name that was folded into a canonical entity resolves to the
    survivor. None when nothing matches."""
    name = (name or "").strip()
    if not name:
        return None
    key = normalize_entity_name(name)
    if not key:
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        _ensure_entity_merge_column(conn)
        scope_sql, scope_params = user_scope.scope_clause("e.user_id")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT e.id, e.name, e.merged_into FROM entities e "
                "LEFT JOIN entity_aliases a ON a.entity_id = e.id "
                f"WHERE (lower(e.name) = lower(%s) OR lower(a.alias) = lower(%s)) AND {scope_sql} "
                "ORDER BY (e.merged_into IS NOT NULL), e.id LIMIT 1",
                (name, name, *scope_params),
            )
            row = cur.fetchone()
            if row is None:
                # Normalised match: compare keys in Python (small table, no
                # expression index needed).
                cur.execute(
                    "SELECT e.id, e.name, e.merged_into FROM entities e "
                    f"WHERE {scope_sql} AND e.merged_into IS NULL",
                    (*scope_params,),
                )
                for eid, ename, merged in cur.fetchall():
                    if normalize_entity_name(ename) == key:
                        row = (eid, ename, merged)
                        break
            if row is None:
                # alias keys
                cur.execute(
                    "SELECT a.entity_id, a.alias, e.merged_into FROM entity_aliases a "
                    f"JOIN entities e ON e.id = a.entity_id WHERE {scope_sql}",
                    (*scope_params,),
                )
                for eid, alias, merged in cur.fetchall():
                    if normalize_entity_name(alias) == key:
                        row = (eid, alias, merged)
                        break
            if row is None:
                return None
            eid, _n, merged = row
            hops = 0
            while merged is not None and hops < 5:
                cur.execute("SELECT id, merged_into FROM entities WHERE id = %s", (merged,))
                nxt = cur.fetchone()
                if nxt is None:
                    break
                eid, merged = nxt
                hops += 1
            return eid
    except Exception as exc:
        print(f"[orchestrator] warning: find_entity_canonical failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def merge_entities(keep_id: int, dup_ids: list[int]) -> int:
    """Fold `dup_ids` into `keep_id`: re-point memory links, episode links and
    relations; keep each duplicate's name and aliases as aliases of the
    survivor; keep the longest non-empty summary; mark the duplicates
    merged_into=keep_id (rows are kept, never deleted). Returns how many were
    merged."""
    dup_ids = [int(d) for d in dup_ids if d and int(d) != int(keep_id)]
    if not dup_ids:
        return 0
    conn = _connect()
    if conn is None:
        return 0
    try:
        _ensure_entity_merge_column(conn)
        merged = 0
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT id, name, summary FROM entities WHERE id = %s AND {scope_sql}",
                        (keep_id, *scope_params))
            keep = cur.fetchone()
            if keep is None:
                return 0
            best_summary = keep[2] or ""
            for d in dup_ids:
                cur.execute(f"SELECT name, summary FROM entities WHERE id = %s AND merged_into IS NULL AND {scope_sql}",
                            (d, *scope_params))
                row = cur.fetchone()
                if row is None:
                    continue
                dname, dsummary = row
                cur.execute(
                    "INSERT INTO memory_entities (memory_id, entity_id) "
                    "SELECT memory_id, %s FROM memory_entities WHERE entity_id = %s "
                    "ON CONFLICT DO NOTHING",
                    (keep_id, d),
                )
                cur.execute("DELETE FROM memory_entities WHERE entity_id = %s", (d,))
                cur.execute(
                    "INSERT INTO episode_entities (episode_id, entity_id) "
                    "SELECT episode_id, %s FROM episode_entities WHERE entity_id = %s "
                    "ON CONFLICT DO NOTHING",
                    (keep_id, d),
                )
                cur.execute("DELETE FROM episode_entities WHERE entity_id = %s", (d,))
                cur.execute(
                    "INSERT INTO relations (from_entity_id, to_entity_id, kind, user_id) "
                    "SELECT %s, to_entity_id, kind, user_id FROM relations "
                    "WHERE from_entity_id = %s AND to_entity_id <> %s ON CONFLICT DO NOTHING",
                    (keep_id, d, keep_id),
                )
                cur.execute(
                    "INSERT INTO relations (from_entity_id, to_entity_id, kind, user_id) "
                    "SELECT from_entity_id, %s, kind, user_id FROM relations "
                    "WHERE to_entity_id = %s AND from_entity_id <> %s ON CONFLICT DO NOTHING",
                    (keep_id, d, keep_id),
                )
                cur.execute("DELETE FROM relations WHERE from_entity_id = %s OR to_entity_id = %s", (d, d))
                # the duplicate's aliases and its own name become aliases of the survivor
                cur.execute("UPDATE entity_aliases SET entity_id = %s WHERE entity_id = %s "
                            "AND lower(alias) NOT IN (SELECT lower(alias) FROM entity_aliases WHERE entity_id = %s)",
                            (keep_id, d, keep_id))
                cur.execute("DELETE FROM entity_aliases WHERE entity_id = %s", (d,))
                cur.execute(
                    "INSERT INTO entity_aliases (entity_id, alias) VALUES (%s, %s) ON CONFLICT (lower(alias)) DO NOTHING",
                    (keep_id, dname),
                )
                if dsummary and len(dsummary) > len(best_summary):
                    best_summary = dsummary
                cur.execute("UPDATE entities SET merged_into = %s, updated_at = now() WHERE id = %s", (keep_id, d))
                merged += 1
            if best_summary and best_summary != (keep[2] or ""):
                cur.execute("UPDATE entities SET summary = %s, updated_at = now() WHERE id = %s", (best_summary, keep_id))
        conn.commit()
        invalidate_entity_cache()
        return merged
    except Exception as exc:
        print(f"[orchestrator] warning: merge_entities failed: {exc}", file=sys.stderr)
        try:
            conn.rollback()
        except Exception:
            pass
        return 0
    finally:
        conn.close()


def all_entity_names() -> list[dict]:
    """Every live (unmerged) entity's id/name/type plus its aliases — for the
    cleanup pass that groups duplicates."""
    conn = _connect()
    if conn is None:
        return []
    try:
        _ensure_entity_merge_column(conn)
        scope_sql, scope_params = user_scope.scope_clause("e.user_id")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT e.id, e.name, e.type, e.summary, "
                "(SELECT count(*) FROM memory_entities me WHERE me.entity_id = e.id) AS n_mem, "
                "COALESCE((SELECT array_agg(a.alias) FROM entity_aliases a WHERE a.entity_id = e.id), '{}') "
                f"FROM entities e WHERE e.merged_into IS NULL AND {scope_sql} ORDER BY e.id",
                (*scope_params,),
            )
            return [
                {"id": r[0], "name": r[1], "type": r[2], "summary": r[3] or "", "memories": r[4],
                 "aliases": list(r[5] or [])}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        print(f"[orchestrator] warning: all_entity_names failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def get_or_create_entity(name: str, type_: str = "thing") -> int | None:
    """Resolve a canonical entity by name (case-insensitive), creating it if
    new. Returns its id. Lookup and create are both scoped to the effective
    user so one account never reuses (or mutates) another's entity graph."""
    name = (name or "").strip()
    if not name:
        return None
    # Name, alias, or normalised-key match (and merged duplicates follow their
    # survivor) BEFORE creating anything — see "Entity canonicalisation".
    canonical = find_entity_canonical(name)
    if canonical is not None:
        return canonical
    conn = _connect()
    if conn is None:
        return None
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id FROM entities WHERE lower(name) = lower(%s) AND {scope_sql}",
                (name, *scope_params),
            )
            row = cur.fetchone()
            if row:
                return row[0]
            cur.execute(
                "INSERT INTO entities (name, type, user_id) VALUES (%s, %s, %s) RETURNING id",
                (name, type_, user_scope.stamp_user_id()),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
        invalidate_entity_cache()
        return new_id
    except Exception as exc:
        print(f"[orchestrator] warning: get_or_create_entity failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def add_alias(entity_id: int, alias: str) -> None:
    alias = (alias or "").strip()
    if not alias:
        return
    conn = _connect()
    if conn is None:
        return
    try:
        scope_sql, scope_params = user_scope.scope_clause("e.user_id")
        with conn.cursor() as cur:
            # Only onto an entity the caller can see, and only if THIS entity
            # lacks the alias. (The old global ON CONFLICT (lower(alias)) made
            # a second user's identical alias silently vanish; production now
            # has a per-entity unique index — see production_isolation_schema.)
            cur.execute(
                "INSERT INTO entity_aliases (entity_id, alias) "
                "SELECT e.id, %s FROM entities e WHERE e.id = %s "
                f"AND {scope_sql} AND NOT EXISTS ("
                "  SELECT 1 FROM entity_aliases a WHERE a.entity_id = e.id AND lower(a.alias) = lower(%s))",
                (alias, entity_id, *scope_params, alias),
            )
        conn.commit()
        invalidate_entity_cache()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        conn.close()


def link_memory_entity(memory_id: int, entity_id: int) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        mem_scope, mem_params = user_scope.scope_clause("m.user_id")
        ent_scope, ent_params = user_scope.scope_clause("e.user_id")
        with conn.cursor() as cur:
            # Both ends must belong to the caller: linking a memory of mine to
            # someone else's entity (or the reverse) would pull theirs into
            # my retrieval, or mine into theirs.
            cur.execute(
                "INSERT INTO memory_entities (memory_id, entity_id) "
                "SELECT m.id, e.id FROM memories m, entities e "
                f"WHERE m.id = %s AND e.id = %s AND {mem_scope} AND {ent_scope} "
                "ON CONFLICT DO NOTHING",
                (memory_id, entity_id, *mem_params, *ent_params),
            )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def add_relation(from_entity_id: int, to_entity_id: int, kind: str = "related_to") -> None:
    if from_entity_id == to_entity_id:
        return
    conn = _connect()
    if conn is None:
        return
    try:
        ent_scope, ent_params = user_scope.scope_clause("e.user_id")
        with conn.cursor() as cur:
            # Both entities must be the caller's; the row is stamped with the
            # caller (it used to be NULL — i.e. the OWNER's — for everyone).
            cur.execute(
                "INSERT INTO relations (from_entity_id, to_entity_id, kind, user_id) "
                "SELECT %s, %s, %s, %s WHERE ("
                f"  SELECT count(*) FROM entities e WHERE e.id IN (%s, %s) AND {ent_scope}) = 2 "
                "ON CONFLICT (from_entity_id, to_entity_id, kind) DO NOTHING",
                (from_entity_id, to_entity_id, kind, user_scope.stamp_user_id(),
                 from_entity_id, to_entity_id, *ent_params),
            )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def update_entity_summary(entity_id: int, summary: str) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                f"UPDATE entities SET summary = %s, updated_at = now() WHERE id = %s AND {scope_sql}",
                (summary, entity_id, *scope_params),
            )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Entity resolution.
#
# The first version matched every entity name and alias as a bare SUBSTRING of
# the query, with no word boundary and no length floor. Measured on real
# queries: "what EC2 servers do I have on the personal aws account" resolved
# Cleveland Clinic (alias "CC" inside "account") and Williams-Sonoma (alias
# "WS" inside "aws"); "cadsynq" resolved iOS; "server" resolved qwen3-8b-
# server; "she" resolved a person. Each false seed then pulled that entity's
# whole neighbourhood into the candidate pool as "strong" hits.
#
# Now: whole-word/phrase matches only; short terms (<= 3 chars) match only as
# a standalone token and only when the entity's own spelling is an acronym
# (EC2, S3, PWA); generic words are never entity evidence; each match carries
# its specificity (how much of the query it covers) and a `hub` flag for
# entities so broadly linked (the user, the assistant) that their graph
# neighbourhood is everything — see retrieval.py for how both are used.
# ---------------------------------------------------------------------------
_HUB_MEMORY_THRESHOLD = 300
_ENTITY_TERM_MIN_LEN = 4
_GENERIC_ENTITY_TERMS = frozenset(
    """server servers account accounts project projects app apps email emails mail file files folder
    deck personal client user users instance instances browser desktop phone gmail tool tools agent
    agents clinic repo database db website site page team company he she they it this that them her
    his my mine our your x ok yes no new old main dev prod test work home mac pc laptop machine box
    script code data task tasks job jobs plan list note notes""".split()
) | frozenset([
    "the clinic", "the server", "the project", "the repo", "the app", "the site", "the user",
    "my mac", "my phone", "my account", "personal account", "the deck", "the file", "the box",
    "production", "staging", "deploy", "deployment", "your email", "my email", "chrome", "browser",
])
_entity_terms_cache: dict = {}  # scope key -> {"at": t, "terms": [...]}; one entry per user
_ENTITY_TERMS_TTL = 60.0
_entity_terms_lock = threading.Lock()
_entity_terms_gen = 0  # bumped on invalidate; a load started earlier must not store


def invalidate_entity_cache() -> None:
    """Drop the cached name/alias list so a just-created entity or alias
    resolves on the next query (called on every entity/alias write)."""
    global _entity_terms_gen
    with _entity_terms_lock:
        _entity_terms_gen += 1
        _entity_terms_cache.clear()


def _entity_terms() -> list[tuple]:
    """(term_lower, entity_id, name, type, summary, n_memories, is_alias),
    for every live entity name and alias — cached briefly per process."""
    import time as _time

    scope_sql, scope_params = user_scope.scope_clause("e.user_id")
    key = (scope_sql, tuple(scope_params))
    now = _time.monotonic()
    hit = _entity_terms_cache.get(key)
    if hit and now - hit["at"] < _ENTITY_TERMS_TTL:
        return hit["terms"]
    if hit:
        # Stale: serve what we have and refresh in the background. Loading
        # takes ~1s (a per-entity memory count over ~1.5k entities), and
        # waiting for it put that second in front of any message sent more
        # than a minute after the last one. A write still clears the cache
        # (invalidate_entity_cache), so a new entity resolves on the next query.
        _refresh_entity_terms_async(key, scope_sql, scope_params)
        return hit["terms"]
    return _load_entity_terms(key, scope_sql, scope_params)


_entity_terms_refreshing: set = set()


def _refresh_entity_terms_async(key, scope_sql, scope_params) -> None:
    with _entity_terms_lock:
        if key in _entity_terms_refreshing:
            return
        _entity_terms_refreshing.add(key)

    def _run():
        try:
            _load_entity_terms(key, scope_sql, scope_params)
        finally:
            with _entity_terms_lock:
                _entity_terms_refreshing.discard(key)

    threading.Thread(target=_run, daemon=True, name="aanya-entity-terms").start()


def _load_entity_terms(key, scope_sql, scope_params) -> list[tuple]:
    import time as _time

    now = _time.monotonic()
    gen = _entity_terms_gen
    hit = _entity_terms_cache.get(key)
    conn = _connect()
    if conn is None:
        return hit["terms"] if hit else []
    try:
        _ensure_entity_merge_column(conn)
        with conn.cursor() as cur:
            cur.execute(
                # One grouped count joined in, not a count subquery per entity:
                # same numbers, 5ms instead of ~850ms over ~1.7k entities.
                "SELECT e.id, e.name, e.type, e.summary, coalesce(n.c, 0) AS n "
                "FROM entities e LEFT JOIN ("
                "  SELECT me.entity_id, count(*) AS c FROM memory_entities me "
                "  JOIN memories m ON m.id = me.memory_id "
                "  WHERE m.superseded_by IS NULL AND m.archived = false GROUP BY me.entity_id"
                ") n ON n.entity_id = e.id "
                f"WHERE e.merged_into IS NULL AND {scope_sql}",
                (*scope_params,),
            )
            rows = cur.fetchall()
            cur.execute(
                "SELECT a.entity_id, a.alias FROM entity_aliases a JOIN entities e ON e.id = a.entity_id "
                f"WHERE e.merged_into IS NULL AND {scope_sql}",
                (*scope_params,),
            )
            alias_rows = cur.fetchall()
        info = {r[0]: (r[1], r[2], r[3] or "", int(r[4])) for r in rows}
        terms = []
        for eid, (name, type_, summary, n) in info.items():
            terms.append((_match_text(name), eid, name, type_, summary, n, False, name))
        for eid, alias in alias_rows:
            if eid in info:
                name, type_, summary, n = info[eid]
                terms.append((_match_text(alias), eid, name, type_, summary, n, True, alias))
        with _entity_terms_lock:
            if gen == _entity_terms_gen:  # no write happened while loading
                if len(_entity_terms_cache) > 256:  # bounded: one entry per recently-active user
                    _entity_terms_cache.clear()
                _entity_terms_cache[key] = {"at": now, "terms": terms}
        return terms
    except Exception as exc:
        print(f"[orchestrator] warning: entity term load failed: {exc}", file=sys.stderr)
        return hit["terms"] if hit else []
    finally:
        conn.close()


def _match_text(text: str) -> str:
    """Normalise for phrase matching: lowercase, possessives dropped, and
    underscores/hyphens/dots treated as spaces — so "orderly's production
    server" matches "Orderly production server" and "msp jira sync" matches
    "MSP_Jira_Sync"."""
    t = (text or "").lower().replace("\u2019", "'")
    t = re.sub(r"'s\b", "", t)
    t = re.sub(r"[_\-./]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _term_matches(term: str, raw_term: str, text: str, tokens: set[str]) -> bool:
    if not term or term in _GENERIC_ENTITY_TERMS:
        return False
    if len(term) < _ENTITY_TERM_MIN_LEN:
        # A short term is evidence only as a standalone token, and only when
        # the entity's own spelling is an acronym (EC2, S3, PWA, GTA).
        return term in tokens and raw_term.isupper() and any(c.isalpha() for c in raw_term)
    if " " not in term:
        return term in tokens
    if term not in text:            # cheap test first; the regex only confirms word edges
        return False
    return re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text) is not None


def resolve_entities(text: str) -> list[dict]:
    """Entities named in `text` — by whole word/phrase, not substring. Each
    dict: id, name, type, summary, specificity (chars of the query the match
    covers), n_memories, hub (too broadly linked to seed a graph walk),
    matched (the name/alias that matched). Sorted most-specific first."""
    text_l = _match_text(text)
    if not text_l:
        return []
    tokens = set(text_l.split())
    best: dict[int, dict] = {}
    # Terms are normalised once, when the list is cached: doing it here ran
    # three regex passes per entity name on every message (0.3 s of a 1.2 s
    # memory lookup, measured over ~3,600 names).
    for term, eid, name, type_, summary, n, is_alias, raw in _entity_terms():
        if not _term_matches(term, raw, text_l, tokens):
            continue
        spec = len(term)
        cur = best.get(eid)
        if cur is None or spec > cur["specificity"]:
            best[eid] = {
                "id": eid, "name": name, "type": type_, "summary": summary,
                "specificity": spec, "n_memories": n,
                "hub": n >= _HUB_MEMORY_THRESHOLD, "matched": raw,
            }
    ents = list(best.values())
    ents.sort(key=lambda e: (e["specificity"], e["n_memories"]), reverse=True)
    return ents


def memories_mentioning(terms: list[str], limit: int = 80, include_archived: bool = False) -> list[dict]:
    """Current memories whose CONTENT names one of `terms` as a whole word or
    phrase (case-insensitive, possessive/underscore tolerant). The entity
    graph's links are incomplete and duplicates were split across entities,
    so "about Franz Weathers" is also decided by the text itself."""
    clean = [t for t in {(_match_text(t) or "") for t in (terms or [])} if len(t) >= _ENTITY_TERM_MIN_LEN]
    if not clean:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        where, where_params = _memory_where(False, include_archived)
        pats = [r"(^|[^a-z0-9])" + re.escape(t).replace("\\ ", "[\\s_./-]+") + r"([^a-z0-9]|$)" for t in clean]
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_MEMORY_COLS} FROM memories{where} "
                "AND regexp_replace(lower(content), %s, '', 'g') ~ ANY(%s) LIMIT %s",
                (*where_params, "'s", pats, limit),
            )
            return [_row_to_memory(r) for r in cur.fetchall()]
    except Exception as exc:
        print(f"[orchestrator] warning: memories_mentioning failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def memories_for_entities(entity_ids: list[int], include_archived: bool = False) -> list[dict]:
    """Current memories DIRECTLY attached to any of `entity_ids`, each with
    'entity_ids' (the subset of the requested ids it is attached to)."""
    ids = [int(i) for i in (entity_ids or []) if i is not None]
    if not ids:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        archived_clause = "" if include_archived else "AND m.archived = false "
        scope_sql, scope_params = user_scope.scope_clause("m.user_id")
        cols = ", ".join("m." + c for c in _MEMORY_COLS.split(", "))
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {cols}, array_agg(me.entity_id) FROM memories m "
                "JOIN memory_entities me ON me.memory_id = m.id "
                "WHERE me.entity_id = ANY(%s) AND m.superseded_by IS NULL "
                "AND (m.valid_until IS NULL OR m.valid_until > now()) "
                + archived_clause + f"AND {scope_sql} GROUP BY m.id",
                (ids, *scope_params),
            )
            out = []
            for r in cur.fetchall():
                m = _row_to_memory(r[:-1])
                m["entity_ids"] = list(r[-1] or [])
                out.append(m)
            return out
    except Exception as exc:
        print(f"[orchestrator] warning: memories_for_entities failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def neighbor_entities(entity_ids: list[int], max_memories: int = 150) -> list[int]:
    """Entities one relation-hop from `entity_ids`, EXCLUDING the seeds
    themselves, merged duplicates, and any entity with more than
    `max_memories` current memories (a hub whose neighbourhood is everything —
    the user, the assistant)."""
    ids = [int(i) for i in (entity_ids or []) if i is not None]
    if not ids:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        _ensure_entity_merge_column(conn)
        with conn.cursor() as cur:
            cur.execute(
                "WITH hops AS ("
                "  SELECT to_entity_id AS id FROM relations WHERE from_entity_id = ANY(%s) "
                "  UNION SELECT from_entity_id FROM relations WHERE to_entity_id = ANY(%s)) "
                "SELECT h.id FROM hops h JOIN entities e ON e.id = h.id "
                "WHERE e.merged_into IS NULL AND NOT (h.id = ANY(%s)) AND ("
                "  SELECT count(*) FROM memory_entities me JOIN memories m ON m.id = me.memory_id "
                "  WHERE me.entity_id = h.id AND m.superseded_by IS NULL AND m.archived = false) <= %s",
                (ids, ids, ids, max_memories),
            )
            return [r[0] for r in cur.fetchall()]
    except Exception as exc:
        print(f"[orchestrator] warning: neighbor_entities failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def entity_neighborhood(
    entity_ids: list[int], include_archived: bool = False
) -> tuple[list[int], list[dict]]:
    """Given seed entity ids, return (all_entity_ids_incl_one_hop, current
    memories attached to any of them). This is the graph traversal behind
    'the food thing' surfacing everything one hop away."""
    if not entity_ids:
        return [], []
    conn = _connect()
    if conn is None:
        return list(entity_ids), []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT to_entity_id FROM relations WHERE from_entity_id = ANY(%s) "
                "UNION SELECT from_entity_id FROM relations WHERE to_entity_id = ANY(%s)",
                (list(entity_ids), list(entity_ids)),
            )
            hops = [r[0] for r in cur.fetchall()]
            all_ids = list(dict.fromkeys(list(entity_ids) + hops))
            archived_clause = "" if include_archived else "AND m.archived = false "
            # THE main cross-user leak was here: entity links pulled every
            # user's memories attached to a shared/resolvable entity.
            scope_sql, scope_params = user_scope.scope_clause("m.user_id")
            cur.execute(
                f"SELECT DISTINCT {', '.join('m.' + c for c in _MEMORY_COLS.split(', '))} "
                "FROM memories m JOIN memory_entities me ON me.memory_id = m.id "
                "WHERE me.entity_id = ANY(%s) AND m.superseded_by IS NULL "
                "AND (m.valid_until IS NULL OR m.valid_until > now()) "
                + archived_clause
                + f"AND {scope_sql}",
                (all_ids, *scope_params),
            )
            mems = [_row_to_memory(r) for r in cur.fetchall()]
        return all_ids, mems
    except Exception as exc:
        print(f"[orchestrator] warning: entity_neighborhood failed: {exc}", file=sys.stderr)
        return list(entity_ids), []
    finally:
        conn.close()


def entities_for_memories(memory_ids: list[int]) -> dict[int, list[int]]:
    """{memory_id: [entity_id, ...]} for the given memories — used by context
    assembly to dedupe/cap contributions per entity."""
    ids = [i for i in (memory_ids or []) if i is not None]
    if not ids:
        return {}
    conn = _connect()
    if conn is None:
        return {}
    try:
        scope_sql, scope_params = user_scope.scope_clause("m.user_id")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT me.memory_id, me.entity_id FROM memory_entities me "
                "JOIN memories m ON m.id = me.memory_id "
                f"WHERE me.memory_id = ANY(%s) AND {scope_sql}",
                (ids, *scope_params),
            )
            rows = cur.fetchall()
        out: dict[int, list[int]] = {}
        for mid, eid in rows:
            out.setdefault(mid, []).append(eid)
        return out
    except Exception:
        return {}
    finally:
        conn.close()


def recent_entity_names(limit: int = 60) -> list[str]:
    """Entity names AND their aliases, most-recently-touched first.

    These are the proper nouns most likely to show up in whatever the user says
    next — and precisely the words speech recognition mangles (a service name, a
    repo, a person). Feeding them to the transcriber as vocabulary hints is what
    turns "Biosynth" back into "cadsynq". Aliases are included because they're
    literally recorded as the spoken variants of a thing."""
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("e.user_id")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT term FROM ("
                f"  SELECT e.name AS term, e.updated_at AS ts FROM entities e WHERE {scope_sql}"
                "  UNION ALL"
                "  SELECT a.alias AS term, e.updated_at AS ts"
                "    FROM entity_aliases a JOIN entities e ON e.id = a.entity_id"
                f"   WHERE {scope_sql}"
                ") t ORDER BY ts DESC LIMIT %s",
                (*scope_params, *scope_params, limit),
            )
            return [r[0] for r in cur.fetchall() if r[0]]
    except Exception:
        return []
    finally:
        conn.close()


def entity_summaries(entity_ids: list[int]) -> list[dict]:
    if not entity_ids:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        _ensure_entity_merge_column(conn)
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, name, type, summary FROM entities "
                f"WHERE id = ANY(%s) AND summary <> '' AND merged_into IS NULL AND {scope_sql}",
                (list(entity_ids), *scope_params),
            )
            rows = cur.fetchall()
        return [{"id": r[0], "name": r[1], "type": r[2], "summary": r[3]} for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def exchanges_since_marker() -> tuple[list[dict], int]:
    """Exchanges past the last consolidation marker (oldest first), and the
    highest exchange id among them — the value to advance the marker to
    once those exchanges have actually been consolidated.

    Deliberately NOT scoped to the current user: consolidation must see every
    user's backlog so it can group by ``user_id`` and stamp derived rows under
    the right ``acting_as`` identity. Each returned dict includes ``user_id``
    (UUID or None for pre-accounts / owner-legacy rows).
    """
    conn = _connect()
    if conn is None:
        return [], 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT consolidated_through_id FROM memory_state WHERE id = 1")
            row = cur.fetchone()
            marker = row[0] if row else 0
            # End this transaction before touching `exchanges`: holding the
            # memory_state lock while waiting on exchanges is one half of the
            # AB/BA deadlock with the schema DDL (which locks them the other
            # way round).
            conn.commit()
            cur.execute(
                "SELECT id, query, response, user_id, source FROM exchanges WHERE id > %s "
                "AND (source IS NULL OR source NOT LIKE 'ephemeral:%%') ORDER BY id",
                (marker,),
            )
            rows = cur.fetchall()
        if not rows:
            return [], marker
        max_id = max(r[0] for r in rows)
        return [
            {"id": r[0], "query": r[1], "response": r[2], "user_id": r[3], "source": r[4]}
            for r in rows
        ], max_id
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


# ---------------- structured actions ----------------

def log_actions(exchange_id: int | None, records: list[dict], source: str | None) -> None:
    """Bulk-insert one row per tool call for the just-logged exchange. Each
    record: {tool_name, args_preview, status, duration_ms, result_preview,
    full_args (optional)}.

    Arguments AND results are stored (redacted) because that's where the
    reusable knowledge lives — which parameters actually worked, and what a
    pathway returned. Without the result, consolidation can't tell a successful
    approach from a useless one. Best-effort."""
    if not records:
        return
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO actions (exchange_id, tool_name, args_preview, status, "
                "duration_ms, source, result_preview, full_args, user_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    # user_id was never written (0 of 51,660 live rows): every
                    # user's tool calls — arguments AND results — were one pool.
                    (exchange_id, r.get("tool_name"), redact(r.get("args_preview")),
                     r.get("status", "ok"), r.get("duration_ms"), source,
                     redact(r.get("result_preview")), redact(r.get("full_args")),
                     user_scope.stamp_user_id())
                    for r in records
                ],
            )
        conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: failed to log actions: {exc}", file=sys.stderr)
    finally:
        conn.close()


# ---------------- tool-usage lessons ----------------

def record_lesson(tool_name: str, lesson: str) -> None:
    """Save (or reinforce) a durable 'how to call this tool correctly' note."""
    tool_name, lesson = (tool_name or "").strip(), (lesson or "").strip()
    if not tool_name or not lesson:
        return
    conn = _connect()
    if conn is None:
        return
    production = deployment.is_production()
    try:
        with conn.cursor() as cur:
            if production:
                # Per-user uniqueness (shared_knowledge.production_schema): a
                # second user's identical lesson must not bump the first
                # user's row.
                from .. import shared_knowledge

                target = shared_knowledge.conflict_target("lessons")
            else:
                target = "(tool_name, lesson)"
            cur.execute(
                "INSERT INTO lessons (tool_name, lesson, user_id) VALUES (%s, %s, %s) "
                f"ON CONFLICT {target} DO UPDATE SET "
                "support_count = lessons.support_count + 1, last_seen_at = now()",
                (tool_name, redact(lesson), user_scope.stamp_user_id()),
            )
        conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: failed to record lesson: {exc}", file=sys.stderr)
        return
    finally:
        conn.close()
    if production:
        from .. import shared_knowledge

        shared_knowledge.submit("lessons", tool_name, redact(lesson), "lesson")


def lessons_for_tools(tool_names, limit_per_tool: int = 3) -> list[dict]:
    """Lessons for the given tools, most-reinforced first — injected into the
    prompt only for tools actually available this run, so the hint stays small
    and relevant however many tools exist."""
    names = [n for n in (tool_names or []) if n]
    if not names:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tool_name, lesson, support_count FROM ("
                "  SELECT tool_name, lesson, support_count,"
                "         row_number() OVER (PARTITION BY tool_name"
                "                            ORDER BY support_count DESC,"
                # A lesson that states the fix beats one that only quotes the
                # failure. Older mechanical lessons were verbatim error dumps
                # ('Calling X with (...) fails: ...'); at equal support those
                # used to win purely by being newer, so the model was shown
                # three examples of the wrong call and never the right name.
                "                                     (lesson LIKE 'Calling %% fails:%%') ASC,"
                "                                     last_seen_at DESC) AS rn"
                f"  FROM lessons WHERE tool_name = ANY(%s) AND {scope_sql}"
                ") ranked WHERE rn <= %s "
                "ORDER BY support_count DESC, (lesson LIKE 'Calling %% fails:%%') ASC, tool_name",
                (names, *scope_params, limit_per_tool),
            )
            private = [{"tool_name": r[0], "lesson": r[1], "support_count": r[2]} for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()
    if not deployment.is_production():
        return private
    # Production: this user's own lessons first, then lessons other users
    # learned about the same tools (global tier, non-hidden), de-duplicated
    # and held to the same per-tool limit.
    from .. import shared_knowledge

    shared = shared_knowledge.read_global_lessons(names, limit_per_tool)
    out: list[dict] = []
    per_tool: dict[str, int] = {}
    seen: set[tuple] = set()
    for r in private + shared:
        key = (r["tool_name"], shared_knowledge.norm_text(r["lesson"]))
        if key in seen or per_tool.get(r["tool_name"], 0) >= limit_per_tool:
            continue
        seen.add(key)
        per_tool[r["tool_name"]] = per_tool.get(r["tool_name"], 0) + 1
        out.append(r)
    return out


def dedupe_lessons(similarity: float = 0.85) -> int:
    """Merge near-duplicate lessons for the same tool.

    Lessons are free text extracted independently across many consolidation
    runs, so the same correction can be recorded with slightly different
    phrasing each time (unlike procedures, which are keyed by an exact,
    machine-generated string) — the existing UNIQUE(tool_name, lesson)
    constraint only catches byte-identical repeats. Pure string similarity
    (difflib), no embeddings/network call: lesson text is short and
    mechanical, so this is cheap enough to run every consolidation pass.

    Within each tool, rows are considered oldest-canonical-first (highest
    support, then lowest id); each later lesson that's near-identical to an
    already-kept one is merged into it (support summed) and deleted. Returns
    how many rows were merged away."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, tool_name, lesson, support_count, "
                "COALESCE(user_id, '00000000-0000-0000-0000-000000000001'::uuid) FROM lessons "
                + ("WHERE scope = 'user' " if deployment.is_production() else "")
                + "ORDER BY tool_name, support_count DESC, id"
            )
            rows = cur.fetchall()
        # Grouped per (user, tool): two users' lessons are never merged into
        # one (the old query merged across everyone). With a single user — dev
        # mode — this is the same grouping as before (NULL and the owner id
        # are one user).
        by_tool: dict[tuple, list[dict]] = {}
        for id_, tool, lesson, support, uid in rows:
            by_tool.setdefault((str(uid), tool), []).append({"id": id_, "lesson": lesson, "support": support})

        to_delete: list[int] = []
        to_bump: dict[int, int] = {}
        for _tool, items in by_tool.items():
            kept: list[dict] = []
            for item in items:
                match = next(
                    (k for k in kept
                     if difflib.SequenceMatcher(None, k["lesson"], item["lesson"]).ratio() >= similarity),
                    None,
                )
                if match is None:
                    kept.append(item)
                else:
                    to_delete.append(item["id"])
                    to_bump[match["id"]] = to_bump.get(match["id"], 0) + item["support"]

        if not to_delete:
            return 0
        with conn.cursor() as cur:
            for keep_id, extra in to_bump.items():
                cur.execute(
                    "UPDATE lessons SET support_count = support_count + %s WHERE id = %s",
                    (extra, keep_id),
                )
            cur.execute("DELETE FROM lessons WHERE id = ANY(%s)", (to_delete,))
        conn.commit()
        return len(to_delete)
    except Exception as exc:
        print(f"[orchestrator] warning: failed to dedupe lessons: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


def tool_usage_weights(half_life_days: float = 14.0, lookback_days: int = 120) -> dict:
    """How much each tool has been used lately, as {tool_name: weight}.

    Recent calls count for more than old ones — a tool used heavily last week
    matters more than one used heavily in March — so each call is weighted by
    an exponential decay on its age. Returns {} if the store is unavailable,
    which callers must treat as "no usage signal" rather than "no tools".
    """
    conn = _connect()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "SELECT tool_name, "
                "       SUM(POWER(0.5, EXTRACT(EPOCH FROM (now() - created_at))"
                "                      / (%s * 86400))) AS weight "
                "FROM actions "
                "WHERE created_at > now() - (%s || ' days')::interval "
                "AND (source IS NULL OR source NOT LIKE 'ephemeral:%%') "
                f"AND {scope_sql} "
                "GROUP BY tool_name",
                (half_life_days, lookback_days, *scope_params),
            )
            return {r[0]: float(r[1]) for r in cur.fetchall() if r[0]}
    except Exception:
        return {}
    finally:
        conn.close()


def all_lessons() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, tool_name, lesson, support_count FROM lessons "
                f"WHERE {scope_sql} "
                "ORDER BY support_count DESC, last_seen_at DESC",
                scope_params,
            )
            return [{"id": r[0], "tool_name": r[1], "lesson": r[2], "support_count": r[3]}
                    for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def delete_lesson(lesson_id: int) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            if deployment.is_production():
                scope_sql, scope_params = user_scope.scope_clause("user_id")
                cur.execute(
                    f"DELETE FROM lessons WHERE id = %s AND scope = 'user' AND {scope_sql}",
                    (lesson_id, *scope_params),
                )
            else:
                cur.execute("DELETE FROM lessons WHERE id = %s", (lesson_id,))
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        return False
    finally:
        conn.close()


def query_actions(
    tool_name: str | None = None,
    since_minutes: int | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Query the structured action log with optional filters."""
    conn = _connect()
    if conn is None:
        return []
    scope_sql, scope_params = user_scope.scope_clause()
    clauses, params = [scope_sql], list(scope_params)
    if tool_name:
        clauses.append("tool_name = %s")
        params.append(tool_name)
    if status:
        clauses.append("status = %s")
        params.append(status)
    if since_minutes:
        clauses.append("created_at >= now() - (%s || ' minutes')::interval")
        params.append(since_minutes)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT tool_name, args_preview, status, duration_ms, source, created_at "
                f"FROM actions{where} ORDER BY created_at DESC LIMIT %s",
                (*params, limit),
            )
            rows = cur.fetchall()
        return [
            {"tool_name": r[0], "args_preview": r[1], "status": r[2],
             "duration_ms": r[3], "source": r[4], "created_at": r[5]}
            for r in rows
        ]
    except Exception as exc:
        print(f"[orchestrator] warning: query_actions failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def actions_for_exchanges(exchange_ids: list[int], limit: int = 200) -> list[dict]:
    """The tool calls belonging to the given exchanges, oldest-first — the raw
    material consolidation needs to learn HOW something was done. Without this,
    extraction only ever sees the question and the final answer, and every
    pathway, parameter and dead end is invisible to memory."""
    ids = [i for i in (exchange_ids or []) if i is not None]
    if not ids:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT exchange_id, tool_name, args_preview, status, result_preview, full_args "
                f"FROM actions WHERE exchange_id = ANY(%s) AND {user_scope.scope_clause()[0]} "
                "ORDER BY id ASC LIMIT %s",
                (ids, *user_scope.scope_clause()[1], limit),
            )
            return [
                {"exchange_id": r[0], "tool_name": r[1], "args_preview": r[2],
                 "status": r[3], "result_preview": r[4], "full_args": r[5]}
                for r in cur.fetchall()
            ]
    except Exception:
        return []
    finally:
        conn.close()


def actions_for_source(source: str, limit: int = 200) -> list[dict]:
    """The tool calls tagged with this exact `source` string (e.g.
    'task:t1:Bidirectional memory/data sync...'), oldest-first — the real
    trail a background task left, independent of which exchange each call
    happened to attach to. Used to reconstruct what an INTERRUPTED task
    already did, so resuming it doesn't have to guess or redo completed
    work."""
    source = (source or "").strip()
    if not source:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tool_name, args_preview, status, result_preview, created_at "
                # `source` is 'task:t1:<title>' — local ids restart per process
                # and titles repeat, so two users can share the exact string.
                f"FROM actions WHERE source = %s AND {user_scope.scope_clause()[0]} "
                "ORDER BY id ASC LIMIT %s",
                (source, *user_scope.scope_clause()[1], limit),
            )
            return [
                {"tool_name": r[0], "args_preview": r[1], "status": r[2],
                 "result_preview": r[3], "created_at": r[4]}
                for r in cur.fetchall()
            ]
    except Exception:
        return []
    finally:
        conn.close()


def action_tool_counts(since_minutes: int | None = None) -> list[tuple[str, int]]:
    """(tool_name, count) grouped, most-used first — for 'what have you been doing'."""
    conn = _connect()
    if conn is None:
        return []
    scope_sql, scope_params = user_scope.scope_clause()
    where, params = f" WHERE {scope_sql}", list(scope_params)
    if since_minutes:
        where += " AND created_at >= now() - (%s || ' minutes')::interval"
        params.append(since_minutes)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT tool_name, count(*) FROM actions{where} GROUP BY tool_name ORDER BY 2 DESC",
                tuple(params),
            )
            return [(r[0], r[1]) for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def actions_since_mined() -> tuple[list[dict], int]:
    """Actions logged since the last procedure-mining pass, oldest-first, with
    the max id seen — so mining processes each action exactly once (no double-
    counting a sequence's support). Returns ([], 0) if the DB is unavailable."""
    conn = _connect()
    if conn is None:
        return [], 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT mined_through_action_id FROM memory_state WHERE id = 1")
            row = cur.fetchone()
            marker = row[0] if row else 0
            # args_preview comes along so mining can key on the SPECIFIC
            # operation (e.g. the `action=` within a multi-action tool), not
            # just the tool name — otherwise a whole pathway through one tool
            # is indistinguishable from a single step.
            cur.execute(
                "SELECT id, exchange_id, tool_name, status, args_preview, user_id FROM actions "
                "WHERE id > %s AND (source IS NULL OR source NOT LIKE 'ephemeral:%%') ORDER BY id ASC",
                (marker,),
            )
            rows = cur.fetchall()
        if not rows:
            return [], marker
        records = [
            {"id": r[0], "exchange_id": r[1], "tool_name": r[2], "status": r[3],
             "args_preview": r[4], "user_id": r[5]}
            for r in rows
        ]
        return records, rows[-1][0]
    except Exception as exc:
        print(f"[orchestrator] warning: actions_since_mined failed: {exc}", file=sys.stderr)
        return [], 0
    finally:
        conn.close()


def advance_mined_marker(through_id: int) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE memory_state SET mined_through_action_id = %s WHERE id = 1",
                (through_id,),
            )
        conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: failed to advance mined marker: {exc}", file=sys.stderr)
    finally:
        conn.close()


# ---------------- episodes ----------------

def insert_episode(title, narrative, outcome, embedding, entity_ids, started_at, ended_at) -> int | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO episodes (title, narrative, outcome, embedding, started_at, ended_at, user_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (title, narrative, outcome, embedding, started_at, ended_at,
                 user_scope.stamp_user_id()),
            )
            eid = cur.fetchone()[0]
            _write_vector(cur, "episode_vectors", "episode_id", eid, embedding)
            for ent in entity_ids or []:
                cur.execute(
                    "INSERT INTO episode_entities (episode_id, entity_id) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (eid, ent),
                )
        conn.commit()
        invalidate_scan_cache()
        return eid
    except Exception as exc:
        print(f"[orchestrator] warning: failed to save episode: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def all_episodes() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, title, narrative, outcome, embedding, created_at FROM episodes "
                f"WHERE {scope_sql}",
                scope_params,
            )
            rows = cur.fetchall()
        return [
            {"id": r[0], "title": r[1], "narrative": r[2], "outcome": r[3],
             "embedding": r[4], "created_at": r[5]}
            for r in rows
        ]
    except Exception as exc:
        print(f"[orchestrator] warning: failed to read episodes: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def episodes_for_entities(entity_ids: list[int]) -> list[dict]:
    if not entity_ids:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("e.user_id")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT e.id, e.title, e.narrative, e.outcome, e.embedding, e.created_at "
                "FROM episodes e JOIN episode_entities ee ON ee.episode_id = e.id "
                f"WHERE ee.entity_id = ANY(%s) AND {scope_sql}",
                (list(entity_ids), *scope_params),
            )
            rows = cur.fetchall()
        return [
            {"id": r[0], "title": r[1], "narrative": r[2], "outcome": r[3],
             "embedding": r[4], "created_at": r[5]}
            for r in rows
        ]
    except Exception:
        return []
    finally:
        conn.close()


# ---------------- procedures ----------------

def record_procedure(steps_json: str) -> None:
    """Upsert a mined tool-sequence, bumping its support count."""
    conn = _connect()
    if conn is None:
        return
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        for _attempt in (1, 2):
            try:
                with conn.cursor() as cur:
                    # Per user. `ON CONFLICT (steps)` was a GLOBAL upsert: a
                    # second user's identical tool sequence bumped the first
                    # user's row (and never got their own).
                    cur.execute(
                        "UPDATE procedures SET support_count = support_count + 1, last_seen_at = now() "
                        f"WHERE steps = %s AND {scope_sql}",
                        (steps_json, *scope_params),
                    )
                    if cur.rowcount == 0:
                        cur.execute(
                            "INSERT INTO procedures (steps, support_count, last_seen_at, user_id) "
                            "VALUES (%s, 1, now(), %s)",
                            (steps_json, user_scope.stamp_user_id()),
                        )
                conn.commit()
                break
            except Exception:
                # Lost an insert race (or, before production's per-user index
                # exists, another user already holds these steps): retry the
                # UPDATE once, then give up quietly — best-effort telemetry.
                conn.rollback()
    except Exception:
        pass
    finally:
        conn.close()


def dedupe_procedures() -> int:
    """Merge procedure rows whose step lists are the same sequence but ended
    up as different literal JSON strings (e.g. inconsistent key/whitespace
    formatting from an older writer). `record_procedure` upserts on exact
    string equality (UNIQUE(steps)), so this only catches rows that decode to
    an identical list of steps without being byte-identical — cheap
    insurance, not expected to find much on a table written by one consistent
    `json.dumps` call site. Returns how many rows were merged away."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, steps, support_count, last_seen_at, "
                "COALESCE(user_id, '00000000-0000-0000-0000-000000000001'::uuid) FROM procedures ORDER BY id"
            )
            rows = cur.fetchall()
        canonical: dict[str, dict] = {}
        to_delete: list[int] = []
        to_update: dict[int, tuple[int, object]] = {}
        for id_, steps, support, last_seen, uid in rows:
            try:
                parsed = json.loads(steps)
            except (TypeError, ValueError):
                continue
            # Per user: two users' identical sequences are never merged.
            key = f"{uid}|{json.dumps(parsed)}"
            existing = canonical.get(key)
            if existing is None:
                canonical[key] = {"id": id_, "last_seen": last_seen}
                continue
            to_delete.append(id_)
            prev_support, prev_seen = to_update.get(existing["id"], (0, existing["last_seen"]))
            if prev_seen and last_seen:
                newest = max(prev_seen, last_seen)
            else:
                newest = prev_seen or last_seen
            to_update[existing["id"]] = (prev_support + support, newest)

        if not to_delete:
            return 0
        with conn.cursor() as cur:
            for keep_id, (extra_support, newest_seen) in to_update.items():
                cur.execute(
                    "UPDATE procedures SET support_count = support_count + %s, "
                    "last_seen_at = GREATEST(last_seen_at, %s) WHERE id = %s",
                    (extra_support, newest_seen, keep_id),
                )
            cur.execute("DELETE FROM procedures WHERE id = ANY(%s)", (to_delete,))
        conn.commit()
        return len(to_delete)
    except Exception as exc:
        print(f"[orchestrator] warning: failed to dedupe procedures: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


def reset_procedures() -> int:
    """Drop every mined procedure and rewind the mining marker so the action
    log is re-mined from scratch.

    Needed when the definition of a "step" changes: rows mined under the old
    definition (bare tool names) aren't comparable to the new ones (tool +
    operation), and because they accumulated support first they would outrank
    and hide the richer ones forever. Procedures are purely derived data —
    everything here is rebuilt from `actions` — so this loses nothing.
    Returns how many rows were removed."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM procedures")
            removed = cur.rowcount
            cur.execute("UPDATE memory_state SET mined_through_action_id = 0 WHERE id = 1")
        conn.commit()
        return removed
    except Exception as exc:
        print(f"[orchestrator] warning: failed to reset procedures: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


def top_procedures(min_support: int = 3, limit: int = 20) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT steps, support_count FROM procedures "
                f"WHERE support_count >= %s AND {scope_sql} "
                "ORDER BY support_count DESC LIMIT %s",
                (min_support, *scope_params, limit),
            )
            return [{"steps": r[0], "support_count": r[1]} for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def counts() -> tuple[int, int] | None:
    """(exchange_count, memory_count), or None if the DB is unavailable —
    used to show what a clear_all() call would delete before doing it."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM exchanges")
            exchange_count = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM memories")
            memory_count = cur.fetchone()[0]
        return exchange_count, memory_count
    except Exception as exc:
        print(f"[orchestrator] warning: failed to count exchanges/memories: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def clear_all() -> tuple[int, int] | None:
    """Permanently deletes every exchange and memory, and resets the
    consolidation marker. Returns (exchanges_deleted, memories_deleted), or
    None if the DB is unavailable. Irreversible — callers are responsible
    for confirming with the user before calling this."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM exchanges")
            exchange_count = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM memories")
            memory_count = cur.fetchone()[0]
            cur.execute("DELETE FROM exchanges")
            cur.execute("DELETE FROM conversations")
            cur.execute("DELETE FROM memories")
            # entities cascade to aliases / memory_entities / relations / episode_entities
            cur.execute("DELETE FROM entities")
            cur.execute("DELETE FROM episodes")
            cur.execute("DELETE FROM actions")
            cur.execute("DELETE FROM procedures")
            cur.execute("DELETE FROM lessons")
            cur.execute("UPDATE memory_state SET consolidated_through_id = 0 WHERE id = 1")
        conn.commit()
        return exchange_count, memory_count
    except Exception as exc:
        print(f"[orchestrator] warning: failed to clear exchanges/memories: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


# ---------------- pgvector nearest-neighbour access ----------------

# Per-process cache: whether the extension + side tables exist here. Re-checked
# every few minutes so installing pgvector later is picked up without a restart.
_vector_state = {"available": None, "checked_at": 0.0, "ensured_at": 0.0}
_VECTOR_RECHECK_SECONDS = 300.0
_VECTOR_CATCHUP_SECONDS = 600.0


def vector_available() -> bool:
    """True when pgvector is installed in THIS database and the side tables
    exist. False on the server (no extension), with no DB, or on any error —
    callers then take the full-scan path, which is today's behaviour."""
    import time as _time
    now = _time.monotonic()
    st = _vector_state
    if st["available"] is not None and now - st["checked_at"] < _VECTOR_RECHECK_SECONDS:
        return st["available"]
    ok = False
    conn = _connect()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT (SELECT 1 FROM pg_extension WHERE extname = 'vector') IS NOT NULL "
                    "AND to_regclass('memory_vectors') IS NOT NULL "
                    "AND to_regclass('episode_vectors') IS NOT NULL"
                )
                ok = bool(cur.fetchone()[0])
        except Exception:
            ok = False
        finally:
            conn.close()
    st["available"] = ok
    st["checked_at"] = now
    return ok


def _vec_literal(embedding) -> str | None:
    """pgvector's text input form, '[x,y,...]'. None when the embedding is not
    the indexed dimension (e.g. a row from a different embeddings model)."""
    if not embedding or len(embedding) != _VECTOR_DIM:
        return None
    return "[" + ",".join(repr(float(x)) for x in embedding) + "]"


def _write_vector(cur, table: str, key_col: str, row_id: int, embedding) -> None:
    """Dual-write one row's embedding into its side table, inside the caller's
    transaction. Guarded by a SAVEPOINT so a failure here (extension missing
    after the flag went stale, wrong dimension, anything) can never abort the
    memory/episode write it rides along with."""
    lit = _vec_literal(embedding)
    if lit is None or not vector_available():
        return
    try:
        cur.execute("SAVEPOINT aanya_vec")
        cur.execute(
            f"INSERT INTO {table} ({key_col}, embedding) VALUES (%s, %s::vector) "
            f"ON CONFLICT ({key_col}) DO UPDATE SET embedding = EXCLUDED.embedding",
            (row_id, lit),
        )
        cur.execute("RELEASE SAVEPOINT aanya_vec")
    except Exception as exc:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT aanya_vec")
        except Exception:
            pass
        print(f"[orchestrator] warning: vector dual-write skipped: {exc}", file=sys.stderr)


def backfill_vectors(force: bool = False) -> dict:
    """Populate the side tables from rows that have no vector yet, then make
    sure the HNSW indexes exist. The ONLY write this ever performs on existing
    data is INSERTing into the side tables (`memories`/`episodes` are read).
    Idempotent and cheap once caught up (an anti-join over ~9k ids), so it
    runs lazily from the first nearest-neighbour query of a process and again
    every few minutes — which also picks up rows state_sync pulled in from
    the server, since those arrive without a vector. Returns the counts."""
    import time as _time
    st = _vector_state
    now = _time.monotonic()
    if not force and now - st["ensured_at"] < _VECTOR_CATCHUP_SECONDS:
        return {"memories": 0, "episodes": 0, "skipped": True}
    if not vector_available():
        return {"memories": 0, "episodes": 0, "skipped": True}
    conn = _connect()
    if conn is None:
        return {"memories": 0, "episodes": 0, "skipped": True}
    locked = False
    try:
        with conn.cursor() as cur:
            # One backfiller at a time, process-wide: two processes running
            # the anti-join INSERT together deadlocked on the side table
            # (seen live between a script and the running server). The
            # loser simply skips — the winner is doing the same work.
            cur.execute("SELECT pg_try_advisory_lock(727002)")
            locked = bool(cur.fetchone()[0])
            if not locked:
                st["ensured_at"] = now
                return {"memories": 0, "episodes": 0, "skipped": True}
            cur.execute(
                "INSERT INTO memory_vectors (memory_id, embedding) "
                "SELECT m.id, m.embedding::vector FROM memories m "
                "WHERE array_length(m.embedding, 1) = %s "
                "  AND NOT EXISTS (SELECT 1 FROM memory_vectors v WHERE v.memory_id = m.id) "
                "ON CONFLICT (memory_id) DO NOTHING",
                (_VECTOR_DIM,),
            )
            n_mem = cur.rowcount
            cur.execute(
                "INSERT INTO episode_vectors (episode_id, embedding) "
                "SELECT e.id, e.embedding::vector FROM episodes e "
                "WHERE e.embedding IS NOT NULL AND array_length(e.embedding, 1) = %s "
                "  AND NOT EXISTS (SELECT 1 FROM episode_vectors v WHERE v.episode_id = e.id) "
                "ON CONFLICT (episode_id) DO NOTHING",
                (_VECTOR_DIM,),
            )
            n_ep = cur.rowcount
            # Indexes are created AFTER the bulk load on purpose: building HNSW
            # over an already-populated table is far faster than inserting
            # thousands of rows one by one into an existing graph.
            cur.execute(
                "CREATE INDEX IF NOT EXISTS memory_vectors_hnsw_idx "
                "ON memory_vectors USING hnsw (embedding vector_cosine_ops)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS episode_vectors_hnsw_idx "
                "ON episode_vectors USING hnsw (embedding vector_cosine_ops)"
            )
        conn.commit()
        st["ensured_at"] = now
        return {"memories": n_mem, "episodes": n_ep, "skipped": False}
    except Exception as exc:
        print(f"[orchestrator] warning: vector backfill failed: {exc}", file=sys.stderr)
        return {"memories": 0, "episodes": 0, "skipped": True, "error": str(exc)}
    finally:
        # The lock is SESSION-level. A plain connection's close() released it;
        # a pooled one is reused, so unlock explicitly (the pool's reset also
        # runs pg_advisory_unlock_all as a backstop).
        if locked:
            try:
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(727002)")
                conn.commit()
            except Exception:
                pass
        conn.close()


_backfill_running = threading.Event()


def _kick_backfill() -> None:
    """Run backfill_vectors in the background when it is due. It used to run
    inline from the first nearest-neighbour query and every 10 minutes after,
    which put ~1s of anti-join INSERT in front of the user's message. New rows
    already get their vector on insert (dual-write); the backfill only catches
    rows synced in without one, so a query never needs to wait for it."""
    import time as _time

    if _time.monotonic() - _vector_state["ensured_at"] < _VECTOR_CATCHUP_SECONDS:
        return
    if _backfill_running.is_set():
        return
    _backfill_running.set()

    def _run():
        try:
            backfill_vectors()
        finally:
            _backfill_running.clear()

    threading.Thread(target=_run, daemon=True, name="aanya-vector-backfill").start()


def _hnsw_session_settings(cur, ef_search: int) -> None:
    """Transaction-local HNSW tuning. SET LOCAL cannot take a bound parameter,
    so this goes through set_config(..., is_local=true). ef_search above the
    LIMIT plus iterative scanning (pgvector >= 0.8) keep a filtered query —
    superseded/archived rows removed by the WHERE clause — from returning
    fewer live rows than asked for."""
    cur.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(int(ef_search)),))
    try:
        cur.execute("SAVEPOINT aanya_hnsw")
        cur.execute("SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)")
        cur.execute("RELEASE SAVEPOINT aanya_hnsw")
    except Exception:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT aanya_hnsw")
        except Exception:
            pass  # pgvector < 0.8: plain scan is still correct, just less exhaustive


def nearest_memories(
    q_emb,
    limit: int = 150,
    include_superseded: bool = False,
    include_archived: bool = False,
) -> list[dict]:
    """The `limit` memories closest to `q_emb` by cosine, via the HNSW index,
    with the SAME visibility filters as all_memories() (user scope, superseded,
    expiry, archived). Each dict has the all_memories() shape plus 'cosine'.
    Empty when pgvector is unavailable — callers fall back to the full scan."""
    lit = _vec_literal(q_emb)
    if lit is None or not vector_available():
        return []
    _kick_backfill()
    conn = _connect()
    if conn is None:
        return []
    try:
        where, where_params = _memory_where(include_superseded, include_archived)
        cols = ", ".join("m." + c for c in _MEMORY_COLS_LIST)
        with conn.cursor() as cur:
            # Filtered ANN: ask the index for more than `limit` and let it keep
            # scanning when the WHERE clause removes candidates, so hidden
            # (superseded/archived) rows never shrink the live pool.
            _hnsw_session_settings(cur, max(100, min(1000, limit * 3)))
            cur.execute(
                f"SELECT {cols}, 1 - (v.embedding <=> %s::vector) AS cosine "
                f"FROM memory_vectors v JOIN memories m ON m.id = v.memory_id"
                f"{where} ORDER BY v.embedding <=> %s::vector LIMIT %s",
                (lit, *where_params, lit, int(limit)),
            )
            rows = cur.fetchall()
        conn.commit()
        out = []
        for r in rows:
            m = _row_to_memory(r[:-1])
            m["cosine"] = float(r[-1])
            out.append(m)
        return out
    except Exception as exc:
        print(f"[orchestrator] warning: vector memory search failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def nearest_episodes(q_emb, limit: int = 20) -> list[dict]:
    """Same as nearest_memories, for episodes (all_episodes() shape + 'cosine')."""
    lit = _vec_literal(q_emb)
    if lit is None or not vector_available():
        return []
    _kick_backfill()
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("e.user_id")
        with conn.cursor() as cur:
            _hnsw_session_settings(cur, max(100, limit * 3))
            cur.execute(
                "SELECT e.id, e.title, e.narrative, e.outcome, e.embedding, e.created_at, "
                "1 - (v.embedding <=> %s::vector) AS cosine "
                "FROM episode_vectors v JOIN episodes e ON e.id = v.episode_id "
                f"WHERE {scope_sql} ORDER BY v.embedding <=> %s::vector LIMIT %s",
                (lit, *scope_params, lit, int(limit)),
            )
            rows = cur.fetchall()
        conn.commit()
        return [
            {"id": r[0], "title": r[1], "narrative": r[2], "outcome": r[3],
             "embedding": r[4], "created_at": r[5], "cosine": float(r[6])}
            for r in rows
        ]
    except Exception as exc:
        print(f"[orchestrator] warning: vector episode search failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Full-scan semantic search WITHOUT pgvector, from one shared matrix per user
# ---------------------------------------------------------------------------
# Before this, the no-pgvector path (the EC2 server) read EVERY memory row —
# content, metadata and a 1536-float embedding as a Python list — on every
# turn, scored it in Python, and threw it away. One turn of the owner's
# 3.7k-row corpus is ~200 MB of Python objects. Thirty concurrent turns in a
# load test (2026-11-09) did that thirty times at once: the brain reached
# 14 GB resident, the box went into swap and stopped answering.
#
# Now each (user, visibility) pair has ONE L2-normalised float32 matrix
# (3.7k x 1536 x 4 B = 23 MB), built once, shared by every concurrent turn,
# streamed in from the database in batches so the build itself never holds
# the whole corpus as Python lists, rebuilt after `_SCAN_TTL_SECONDS` or when
# a memory/episode is written, and with at most `_SCAN_BUILD_SLOTS` builds in
# flight process-wide. A query is one matrix-vector product; only the top
# `limit` rows are then read from the table, so the result has exactly the
# shape nearest_memories()/nearest_episodes() return.
_SCAN_TTL_SECONDS = 120.0
_SCAN_MAX_ENTRIES = 16          # per process: users x visibility variants
_SCAN_BUILD_SLOTS = 2
_SCAN_BATCH = 500
_scan_cache: dict = {}
_scan_cache_lock = threading.Lock()
_scan_build_locks: dict = {}
_scan_build_slots = threading.BoundedSemaphore(_SCAN_BUILD_SLOTS)


def invalidate_scan_cache() -> None:
    """Drop every cached matrix (called after any memory/episode write)."""
    with _scan_cache_lock:
        _scan_cache.clear()


def _scan_key(table: str, include_superseded: bool, include_archived: bool) -> tuple:
    return (table, str(user_scope.effective_user_id()), bool(include_superseded), bool(include_archived))


def _scan_source_sql(table: str, include_superseded: bool, include_archived: bool) -> tuple[str, tuple]:
    if table == "memories":
        where, params = _memory_where(include_superseded, include_archived)
        return f"SELECT id, embedding FROM memories{where} AND embedding IS NOT NULL", params
    scope_sql, scope_params = user_scope.scope_clause("user_id")
    return f"SELECT id, embedding FROM episodes WHERE {scope_sql} AND embedding IS NOT NULL", scope_params


def _build_scan_matrix(table: str, include_superseded: bool, include_archived: bool):
    """ids (int64 array) and a row-normalised float32 matrix, or None."""
    import numpy as np

    conn = _connect()
    if conn is None:
        return None
    sql, params = _scan_source_sql(table, include_superseded, include_archived)
    ids: list[int] = []
    chunks: list = []
    try:
        # A server-side cursor streams the rows in batches, so the build holds
        # one batch of Python lists at a time, not the whole corpus.
        with conn.cursor(name=f"aanya_scan_{os.getpid()}_{threading.get_ident()}") as cur:
            cur.itersize = _SCAN_BATCH
            cur.execute(sql, params)
            batch_ids: list[int] = []
            batch_vecs: list = []
            for row in cur:
                emb = row[1]
                if not emb or len(emb) != _VECTOR_DIM:
                    continue  # another embeddings model's vector: incomparable
                batch_ids.append(int(row[0]))
                batch_vecs.append(emb)
                if len(batch_vecs) >= _SCAN_BATCH:
                    chunks.append(np.asarray(batch_vecs, dtype=np.float32))
                    ids.extend(batch_ids)
                    batch_ids, batch_vecs = [], []
            if batch_vecs:
                chunks.append(np.asarray(batch_vecs, dtype=np.float32))
                ids.extend(batch_ids)
        conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: could not build the {table} scan matrix: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()
    if not ids:
        return {"ids": np.zeros(0, dtype=np.int64), "mat": np.zeros((0, _VECTOR_DIM), dtype=np.float32)}
    mat = np.concatenate(chunks) if len(chunks) > 1 else chunks[0]
    norms = np.linalg.norm(mat, axis=1)
    keep = norms > 0
    mat = mat[keep] / norms[keep][:, None]
    return {"ids": np.asarray(ids, dtype=np.int64)[keep], "mat": mat}


def _scan_matrix(table: str, include_superseded: bool, include_archived: bool):
    import time as _time

    key = _scan_key(table, include_superseded, include_archived)
    now = _time.monotonic()
    with _scan_cache_lock:
        hit = _scan_cache.get(key)
        if hit is not None and now - hit["built_at"] < _SCAN_TTL_SECONDS:
            return hit
        lock = _scan_build_locks.setdefault(key, threading.Lock())
    with lock:  # concurrent turns for the same user wait for ONE build
        with _scan_cache_lock:
            hit = _scan_cache.get(key)
            if hit is not None and _time.monotonic() - hit["built_at"] < _SCAN_TTL_SECONDS:
                return hit
        with _scan_build_slots:  # and the process builds at most two at once
            built = _build_scan_matrix(table, include_superseded, include_archived)
        if built is None:
            return None
        built["built_at"] = _time.monotonic()
        with _scan_cache_lock:
            if len(_scan_cache) >= _SCAN_MAX_ENTRIES and key not in _scan_cache:
                oldest = min(_scan_cache, key=lambda k: _scan_cache[k]["built_at"])
                _scan_cache.pop(oldest, None)
            _scan_cache[key] = built
        return built


def _scan_top(entry, q_emb, limit: int) -> list[tuple[int, float]]:
    """(id, cosine) for the `limit` nearest rows of a cached matrix."""
    import numpy as np

    if entry is None or entry["ids"].size == 0:
        return []
    q = np.asarray(q_emb, dtype=np.float32)
    if q.ndim != 1 or q.shape[0] != entry["mat"].shape[1]:
        return []
    qn = float(np.linalg.norm(q))
    if qn == 0:
        return []
    sims = entry["mat"] @ (q / qn)
    k = min(int(limit), sims.shape[0])
    if k <= 0:
        return []
    idx = np.argpartition(-sims, k - 1)[:k]
    idx = idx[np.argsort(-sims[idx])]
    return [(int(entry["ids"][i]), float(sims[i])) for i in idx]


def scan_nearest_memories(
    q_emb,
    limit: int = 150,
    include_superseded: bool = False,
    include_archived: bool = False,
) -> list[dict]:
    """nearest_memories() for a database WITHOUT pgvector: same filters, same
    shape (all_memories() dicts plus 'cosine', nearest first), computed from
    the shared per-user matrix instead of a per-turn full read."""
    ranked = _scan_top(_scan_matrix("memories", include_superseded, include_archived), q_emb, limit)
    if not ranked:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        where, where_params = _memory_where(include_superseded, include_archived)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_MEMORY_COLS} FROM memories{where} AND id = ANY(%s)",
                (*where_params, [mid for mid, _ in ranked]),
            )
            rows = {r[0]: _row_to_memory(r) for r in cur.fetchall()}
        out = []
        for mid, cos in ranked:
            m = rows.get(mid)
            if m is None:
                continue  # written/hidden since the matrix was built
            m["cosine"] = cos
            out.append(m)
        return out
    except Exception as exc:
        print(f"[orchestrator] warning: scan memory search failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def scan_nearest_episodes(q_emb, limit: int = 20) -> list[dict]:
    """nearest_episodes() without pgvector (all_episodes() shape + 'cosine')."""
    ranked = _scan_top(_scan_matrix("episodes", False, False), q_emb, limit)
    if not ranked:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, title, narrative, outcome, embedding, created_at FROM episodes "
                f"WHERE {scope_sql} AND id = ANY(%s)",
                (*scope_params, [eid for eid, _ in ranked]),
            )
            rows = {
                r[0]: {"id": r[0], "title": r[1], "narrative": r[2], "outcome": r[3],
                       "embedding": r[4], "created_at": r[5]}
                for r in cur.fetchall()
            }
        out = []
        for eid, cos in ranked:
            ep = rows.get(eid)
            if ep is None:
                continue
            ep["cosine"] = cos
            out.append(ep)
        return out
    except Exception as exc:
        print(f"[orchestrator] warning: scan episode search failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()
