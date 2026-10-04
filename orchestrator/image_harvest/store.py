"""Postgres store for the dedicated ``image_harvest`` schema.

Self-migrating, degrade-gracefully — same pattern as ``tasks/store.py`` /
``memory/store.py``. Creates ONLY the ``image_harvest`` schema and its
tables; never touches any existing aanya table.

Connects with ``search_path=image_harvest,public`` so unqualified names in
the SQL below resolve inside the new schema.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Optional
from .. import db

try:
    import psycopg
    from psycopg.types.json import Jsonb
except ImportError:  # pragma: no cover
    psycopg = None
    Jsonb = None  # type: ignore

# §8 SQL from the approved design doc. The occurrences uniqueness key uses
# an expression unique INDEX rather than a table UNIQUE constraint because
# Postgres does not allow COALESCE(...) inside a table-level UNIQUE (...).
# Simpler option vs inventing a generated column — noted here per brief.
_SCHEMA = """
CREATE SCHEMA IF NOT EXISTS image_harvest;

CREATE TABLE IF NOT EXISTS image_harvest.runs (
    id              BIGSERIAL PRIMARY KEY,
    label           TEXT,
    status          TEXT NOT NULL DEFAULT 'running',
    seeds           TEXT[] NOT NULL,
    scope           TEXT NOT NULL DEFAULT 'page',
    include_pattern TEXT,
    config          JSONB NOT NULL DEFAULT '{}',
    stats           JSONB NOT NULL DEFAULT '{}',
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    last_heartbeat  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS runs_status_idx ON image_harvest.runs (status, started_at DESC);

CREATE TABLE IF NOT EXISTS image_harvest.hosts (
    host             TEXT PRIMARY KEY,
    robots_txt       TEXT,
    robots_fetched_at TIMESTAMPTZ,
    robots_allowed   BOOLEAN,
    crawl_delay_ms   INTEGER,
    render_policy    TEXT NOT NULL DEFAULT 'auto',
    render_static_n  INTEGER,
    render_rendered_n INTEGER,
    notes            TEXT,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS image_harvest.pages (
    id              BIGSERIAL PRIMARY KEY,
    url             TEXT NOT NULL UNIQUE,
    host            TEXT NOT NULL,
    title           TEXT,
    last_status     INTEGER,
    last_error      TEXT,
    last_render_mode TEXT,
    html_sha256     TEXT,
    js_heavy        BOOLEAN NOT NULL DEFAULT false,
    last_crawled_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS pages_host_idx ON image_harvest.pages (host);

CREATE TABLE IF NOT EXISTS image_harvest.urls (
    id              BIGSERIAL PRIMARY KEY,
    run_id          BIGINT NOT NULL REFERENCES image_harvest.runs(id) ON DELETE CASCADE,
    url             TEXT NOT NULL,
    host            TEXT NOT NULL,
    depth           INTEGER NOT NULL DEFAULT 0,
    referer_page_id BIGINT REFERENCES image_harvest.pages(id),
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    http_status     INTEGER,
    error           TEXT,
    discovered_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_attempt_at TIMESTAMPTZ,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_until     TIMESTAMPTZ,
    UNIQUE (run_id, url)
);
CREATE INDEX IF NOT EXISTS urls_claim_idx ON image_harvest.urls (run_id, status, next_attempt_at);
CREATE INDEX IF NOT EXISTS urls_host_idx  ON image_harvest.urls (run_id, host, status);

CREATE TABLE IF NOT EXISTS image_harvest.visits (
    id              BIGSERIAL PRIMARY KEY,
    run_id          BIGINT NOT NULL REFERENCES image_harvest.runs(id) ON DELETE CASCADE,
    page_id         BIGINT NOT NULL REFERENCES image_harvest.pages(id) ON DELETE CASCADE,
    render_mode     TEXT NOT NULL DEFAULT 'http',
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    http_status     INTEGER,
    error           TEXT,
    html_sha256     TEXT,
    bytes_read      BIGINT,
    candidates_found INTEGER NOT NULL DEFAULT 0,
    UNIQUE (run_id, page_id)
);

CREATE TABLE IF NOT EXISTS image_harvest.images (
    sha256          CHAR(64) PRIMARY KEY,
    mime            TEXT NOT NULL,
    bytes           BIGINT NOT NULL,
    width           INTEGER,
    height          INTEGER,
    dhash           BIGINT,
    s3_bucket       TEXT NOT NULL,
    s3_key          TEXT NOT NULL UNIQUE,
    canonical_sha256 CHAR(64) REFERENCES image_harvest.images(sha256),
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS images_dhash_idx ON image_harvest.images (dhash) WHERE dhash IS NOT NULL;
CREATE INDEX IF NOT EXISTS images_seen_idx  ON image_harvest.images (last_seen_at DESC);

CREATE TABLE IF NOT EXISTS image_harvest.occurrences (
    id              BIGSERIAL PRIMARY KEY,
    image_sha256    CHAR(64) NOT NULL REFERENCES image_harvest.images(sha256) ON DELETE CASCADE,
    page_id         BIGINT NOT NULL REFERENCES image_harvest.pages(id) ON DELETE CASCADE,
    run_id          BIGINT NOT NULL REFERENCES image_harvest.runs(id) ON DELETE CASCADE,
    source_kind     TEXT NOT NULL,
    position        INTEGER,
    image_url       TEXT NOT NULL,
    final_image_url TEXT,
    filename        TEXT,
    srcset_descriptor TEXT,
    alt             TEXT,
    title           TEXT,
    aria_label      TEXT,
    figcaption      TEXT,
    caption         TEXT,
    nearby_text     TEXT,
    width_attr      INTEGER,
    height_attr     INTEGER,
    is_rendered     BOOLEAN NOT NULL DEFAULT false,
    http_status     INTEGER,
    error           TEXT,
    summary         TEXT,
    summary_model   TEXT,
    captured_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Expression unique index stands in for the doc's UNIQUE (... COALESCE(position,-1)).
-- image_url is hashed (md5) so long URLs stay under the btree ~2704-byte row limit.
CREATE UNIQUE INDEX IF NOT EXISTS occ_upsert_idx ON image_harvest.occurrences
    (run_id, page_id, source_kind, (md5(image_url)), (COALESCE(position, -1)));
CREATE INDEX IF NOT EXISTS occ_image_idx ON image_harvest.occurrences (image_sha256);
CREATE INDEX IF NOT EXISTS occ_page_idx  ON image_harvest.occurrences (page_id);
CREATE INDEX IF NOT EXISTS occ_run_idx   ON image_harvest.occurrences (run_id, captured_at DESC);
CREATE INDEX IF NOT EXISTS occ_kind_idx  ON image_harvest.occurrences (source_kind);
CREATE INDEX IF NOT EXISTS occ_fts_idx   ON image_harvest.occurrences
    USING gin (to_tsvector('english',
        coalesce(alt,'')||' '||coalesce(title,'')||' '||coalesce(figcaption,'')||' '||
        coalesce(caption,'')||' '||coalesce(nearby_text,'')||' '||coalesce(filename,'')));

-- Phase 3 table created now (additive, unused in Phase 1).
CREATE TABLE IF NOT EXISTS image_harvest.similar (
    sha_a           CHAR(64) NOT NULL REFERENCES image_harvest.images(sha256) ON DELETE CASCADE,
    sha_b           CHAR(64) NOT NULL REFERENCES image_harvest.images(sha256) ON DELETE CASCADE,
    method          TEXT NOT NULL DEFAULT 'dhash',
    distance        SMALLINT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (sha_a, sha_b, method),
    CHECK (sha_a < sha_b)
);
CREATE INDEX IF NOT EXISTS similar_dist_idx ON image_harvest.similar (method, distance);

-- Name-seed queue for the continuous Indian-name → image discovery loop.
CREATE TABLE IF NOT EXISTS image_harvest.name_seeds (
    id              BIGSERIAL PRIMARY KEY,
    name            TEXT NOT NULL,
    name_key        TEXT NOT NULL UNIQUE,
    gender          TEXT,
    region          TEXT,
    occupation      TEXT,
    source          TEXT NOT NULL DEFAULT 'llm',
    qid             TEXT,
    status          TEXT NOT NULL DEFAULT 'queued',
    priority        INTEGER NOT NULL DEFAULT 0,
    attempts        INTEGER NOT NULL DEFAULT 0,
    hits            INTEGER NOT NULL DEFAULT 0,
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS name_seeds_claim_idx
    ON image_harvest.name_seeds (status, priority DESC, id);
CREATE INDEX IF NOT EXISTS name_seeds_source_idx ON image_harvest.name_seeds (source);
CREATE INDEX IF NOT EXISTS name_seeds_qid_idx
    ON image_harvest.name_seeds (qid) WHERE qid IS NOT NULL;

-- Category/place/occupation seed queue — the broad, no-name discovery leg.
-- Mirrors name_seeds so the same claim/rotate machinery applies to Commons
-- categories, place names, occupation/activity queries, and open-source
-- (Met/Europeana/PICRYL/...) search terms.
CREATE TABLE IF NOT EXISTS image_harvest.category_seeds (
    id              BIGSERIAL PRIMARY KEY,
    category        TEXT NOT NULL,
    category_key    TEXT NOT NULL UNIQUE,
    kind            TEXT NOT NULL DEFAULT 'commons_category',
    region          TEXT,
    source          TEXT NOT NULL DEFAULT 'builtin',
    status          TEXT NOT NULL DEFAULT 'queued',
    priority        INTEGER NOT NULL DEFAULT 0,
    attempts        INTEGER NOT NULL DEFAULT 0,
    hits            INTEGER NOT NULL DEFAULT 0,
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS category_seeds_claim_idx
    ON image_harvest.category_seeds (status, priority DESC, id);
CREATE INDEX IF NOT EXISTS category_seeds_kind_idx ON image_harvest.category_seeds (kind);

-- Opaque key/value state for the continuous harvest loop (offsets, cursors).
CREATE TABLE IF NOT EXISTS image_harvest.loop_state (
    key             TEXT PRIMARY KEY,
    value           JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# Split bootstrap DDL so one bad statement cannot abort the whole batch.
# Comments and blank lines are dropped; each statement is one execute.
def _split_sql_statements(blob: str) -> list[str]:
    parts: list[str] = []
    for raw in blob.split(";"):
        lines = []
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("--"):
                continue
            lines.append(line)
        stmt = "\n".join(lines).strip()
        if stmt:
            parts.append(stmt)
    return parts


_SCHEMA_STATEMENTS = _split_sql_statements(_SCHEMA)

# IMMUTABLE wrapper: bare array_to_string is STABLE and cannot appear in an
# index expression ("functions in index expression must be marked IMMUTABLE").
_ARR_TO_TEXT_FN_SQL = """
CREATE OR REPLACE FUNCTION image_harvest.arr_to_text(p text[])
RETURNS text
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
AS $$ SELECT COALESCE(array_to_string(p, ' '), '') $$
""".strip()

# FTS vector after identity columns exist. Uses arr_to_text (IMMUTABLE) —
# never bare array_to_string. Explicit regconfig keeps to_tsvector IMMUTABLE.
_OCC_FTS_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS occ_fts_idx ON image_harvest.occurrences
USING gin (to_tsvector('english',
    coalesce(alt,'')||' '||coalesce(title,'')||' '||coalesce(figcaption,'')||' '||
    coalesce(caption,'')||' '||coalesce(nearby_text,'')||' '||coalesce(filename,'')||' '||
    coalesce(context,'')||' '||image_harvest.arr_to_text(person_names)))
""".strip()

_last_failure: str | None = None
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001
# Last schema-ensure failures (statement previews); cleared on a clean run.
_schema_failures: list[str] = []


def _json_default(obj: Any) -> Any:
    """``json.dumps`` default= hook — never raise for numerically representable values."""
    item = getattr(obj, "item", None)
    if callable(item):
        try:
            return item()
        except Exception:
            pass
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", "replace")
    try:
        if hasattr(obj, "__int__") and not isinstance(obj, (bool, str)):
            # Prefer int for integral floats / numpy integers.
            as_float = float(obj)
            if as_float == int(as_float) and abs(as_float) < 2**53:
                return int(as_float)
            return as_float
    except Exception:
        pass
    return str(obj)


def _jsonable(obj: Any) -> Any:
    """Recursively convert numpy scalars / containers to plain JSON types.

    OpenCV returns ``np.int32`` box coords and ``np.float32`` ratios; psycopg's
    Jsonb dumper cannot serialise those. Always run payloads through this
    before wrapping in Jsonb.
    """
    if obj is None or isinstance(obj, (str, bool)):
        return obj
    if isinstance(obj, int) and not isinstance(obj, bool):
        return int(obj)
    if isinstance(obj, float):
        return float(obj)
    item = getattr(obj, "item", None)
    if callable(item) and not isinstance(obj, (list, tuple, dict)):
        try:
            return _jsonable(item())
        except Exception:
            pass
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", "replace")
    # Numpy arrays, sets, etc.
    tolist = getattr(obj, "tolist", None)
    if callable(tolist):
        try:
            return _jsonable(tolist())
        except Exception:
            pass
    try:
        as_float = float(obj)
        if as_float == int(as_float) and abs(as_float) < 2**53:
            return int(as_float)
        return as_float
    except Exception:
        return str(obj)


def _dumps_jsonable(obj: Any) -> str:
    return json.dumps(_jsonable(obj), default=_json_default)


def _as_jsonb(obj: Any):
    """Wrap a value for a JSONB column after sanitising numpy scalars."""
    if obj is None or Jsonb is None:
        return None
    return Jsonb(_jsonable(obj), dumps=_dumps_jsonable)


def _is_connection_error(exc: Exception) -> bool:
    """True only for genuine DB connectivity failures — not bad row params."""
    if psycopg is not None:
        # OperationalError / InterfaceError = connection; DataError etc. = row.
        for name in ("OperationalError", "InterfaceError"):
            cls = getattr(psycopg, name, None)
            if cls is not None and isinstance(exc, cls):
                return True
    msg = str(exc).lower()
    if "json" in msg and "serializ" in msg:
        return False
    if "not json serializable" in msg or "is not json serializable" in msg:
        return False
    # Connection-ish phrases.
    needles = (
        "could not connect",
        "connection refused",
        "connection reset",
        "server closed the connection",
        "timeout expired",
        "could not translate host",
        "connection timed out",
        "ssl connection",
        "database system is starting",
        "too many connections",
    )
    return any(n in msg for n in needles)


def _note_failure(exc: Exception) -> None:
    global _last_failure
    summary = (str(exc).strip().splitlines() or [str(exc)])[0]
    if summary == _last_failure:
        return
    _last_failure = summary
    print(f"[image_harvest.store] warning: store unavailable: {summary}", file=sys.stderr)


_row_error_counts: dict[tuple[str, str], int] = {}
_row_error_lock = threading.Lock()


def _row_error_repeat_count(key: tuple[str, str]) -> int:
    """Bump and return the running count for a distinct (exc type, message).

    Keyed on the exception's TYPE + summary TEXT, not ``context`` — context
    usually carries a per-row identifier (a sha256 prefix, an occurrence id),
    which would make every row look like a "new" error type and defeat the
    dedup entirely.
    """
    with _row_error_lock:
        n = _row_error_counts.get(key, 0) + 1
        _row_error_counts[key] = n
        return n


def _note_row_error(exc: Exception, *, context: str = "") -> None:
    """Log a per-row/query failure without flipping global store availability.

    Printed in full for the first few occurrences of a distinct error, then
    only at doubling intervals thereafter (4, 8, 16, ...) — a tight loop
    hitting the same row error can't flood the log, but a failure that keeps
    happening still resurfaces periodically instead of going silent, and the
    running count makes it clear this is one recurring issue, not noise.
    """
    summary = (str(exc).strip().splitlines() or [str(exc)])[0]
    n = _row_error_repeat_count((type(exc).__name__, summary))
    if n > 3 and (n & (n - 1)) != 0:
        return
    suffix = f" {context}" if context else ""
    repeat_note = f" (seen {n}x this run)" if n > 1 else ""
    print(
        f"[image_harvest.store] warning: row error{suffix}: {summary}{repeat_note}",
        file=sys.stderr,
    )


def _note_store_exc(exc: Exception, *, context: str = "") -> None:
    if _is_connection_error(exc):
        _note_failure(exc)
    else:
        _note_row_error(exc, context=context)


def _note_success() -> None:
    global _last_failure
    if _last_failure is not None:
        _last_failure = None
        print("[image_harvest.store] store is reachable again.", file=sys.stderr)


def _stmt_preview(stmt: str, limit: int = 140) -> str:
    return " ".join(stmt.split())[:limit]


def _run_ddl_statements(cur, statements: list[str], *, label: str) -> list[str]:
    """Execute each DDL under a savepoint so one failure cannot roll back others.

    Returns human-readable failure lines (empty on full success). ALTERs that
    already succeeded stay in the open transaction for the final commit.
    """
    failures: list[str] = []
    for stmt in statements:
        preview = _stmt_preview(stmt)
        try:
            cur.execute("SAVEPOINT image_harvest_ddl")
            cur.execute(stmt)
            cur.execute("RELEASE SAVEPOINT image_harvest_ddl")
        except Exception as exc:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT image_harvest_ddl")
            except Exception:
                pass
            summary = (str(exc).strip().splitlines() or [str(exc)])[0]
            msg = f"{label}: {preview} — {summary}"
            failures.append(msg)
            print(
                f"[image_harvest.store] warning: DDL failed — {msg}",
                file=sys.stderr,
            )
    return failures


# Additive focus/human analysis columns — nullable so a live crawler keeps
# working across the migration. CREATE TABLE IF NOT EXISTS will NOT add these
# to an existing table, so this runs every schema-ensure.
# Indexes are plain column btree/partial — no non-IMMUTABLE expressions.
_FOCUS_ALTER_STATEMENTS = [
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS analyzed_at TIMESTAMPTZ",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS focus TEXT",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS focus_score REAL",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS focus_hit BOOLEAN",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS face_count INTEGER",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS face_boxes JSONB",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS largest_face_ratio REAL",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS is_human BOOLEAN DEFAULT false",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS people_score REAL",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS detector TEXT",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS visual_error TEXT",
    "ALTER TABLE image_harvest.urls ADD COLUMN IF NOT EXISTS seed TEXT",
    "ALTER TABLE image_harvest.urls ADD COLUMN IF NOT EXISTS discovery_source TEXT",
]

_FOCUS_INDEX_STATEMENTS = [
    "CREATE INDEX IF NOT EXISTS images_is_human_idx ON image_harvest.images (is_human) WHERE is_human IS TRUE",
    "CREATE INDEX IF NOT EXISTS images_focus_hit_idx ON image_harvest.images (focus, focus_hit) WHERE focus_hit IS TRUE",
    "CREATE INDEX IF NOT EXISTS images_people_score_idx ON image_harvest.images (people_score DESC NULLS LAST)",
    "CREATE INDEX IF NOT EXISTS images_unanalyzed_idx ON image_harvest.images (analyzed_at NULLS FIRST)",
    "CREATE INDEX IF NOT EXISTS urls_discovery_idx ON image_harvest.urls (discovery_source) WHERE discovery_source IS NOT NULL",
]


def _migrate_focus_columns(cur) -> list[str]:
    """Idempotent ADD COLUMN / CREATE INDEX for focus analysis + discovery.

    ALTERs always run before indexes. Returns per-statement failure messages.
    """
    failures = _run_ddl_statements(cur, _FOCUS_ALTER_STATEMENTS, label="focus.alter")
    failures.extend(
        _run_ddl_statements(cur, _FOCUS_INDEX_STATEMENTS, label="focus.index")
    )
    return failures


# Person names / context / source identity / seed / provenance on occurrences
# (+ roll-up on images). Nullable/defaulted so the live crawler and legacy
# rows keep working. Safe to re-run on a DB with ~thousands of image rows.
_IDENTITY_ALTER_STATEMENTS = [
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS person_names TEXT[]",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS person_roles TEXT[]",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS context TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS names_source TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS page_title TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS site_name TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS section TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS page_topic TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS seed TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS seed_category TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS discovery_source TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS license TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS attribution TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS creator TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS credit TEXT",
    "ALTER TABLE image_harvest.occurrences ADD COLUMN IF NOT EXISTS summary_json JSONB",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS person_names TEXT[]",
    "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS has_named_person BOOLEAN NOT NULL DEFAULT false",
    "ALTER TABLE image_harvest.urls ADD COLUMN IF NOT EXISTS seed_category TEXT",
    "ALTER TABLE image_harvest.urls ADD COLUMN IF NOT EXISTS license TEXT",
    "ALTER TABLE image_harvest.urls ADD COLUMN IF NOT EXISTS attribution TEXT",
    "ALTER TABLE image_harvest.urls ADD COLUMN IF NOT EXISTS creator TEXT",
    "ALTER TABLE image_harvest.urls ADD COLUMN IF NOT EXISTS credit TEXT",
]

_IDENTITY_INDEX_STATEMENTS = [
    "CREATE INDEX IF NOT EXISTS occ_person_names_gin ON image_harvest.occurrences USING gin (person_names)",
    "CREATE INDEX IF NOT EXISTS images_person_names_gin ON image_harvest.images USING gin (person_names)",
    "CREATE INDEX IF NOT EXISTS occ_seed_idx ON image_harvest.occurrences (seed)",
    "CREATE INDEX IF NOT EXISTS occ_seed_category_idx ON image_harvest.occurrences (seed_category)",
    "CREATE INDEX IF NOT EXISTS occ_discovery_source_idx ON image_harvest.occurrences (discovery_source)",
    "CREATE INDEX IF NOT EXISTS images_has_named_person_idx ON image_harvest.images (has_named_person)",
    "CREATE INDEX IF NOT EXISTS urls_seed_category_idx ON image_harvest.urls (seed_category) WHERE seed_category IS NOT NULL",
]


def _migrate_identity_columns(cur) -> list[str]:
    """Idempotent ADD COLUMN / CREATE INDEX for person/context/provenance.

    Order is deliberate: ALTERs first (must succeed even if indexes fail),
    then the IMMUTABLE arr_to_text helper, then plain GIN/btree indexes, then
    DROP+CREATE of the FTS expression index. Returns failure messages.
    """
    failures = _run_ddl_statements(
        cur, _IDENTITY_ALTER_STATEMENTS, label="identity.alter"
    )
    failures.extend(
        _run_ddl_statements(cur, [_ARR_TO_TEXT_FN_SQL], label="identity.fn")
    )
    failures.extend(
        _run_ddl_statements(cur, _IDENTITY_INDEX_STATEMENTS, label="identity.index")
    )
    # Recreate FTS to include person_names + context (expression indexes
    # aren't altered in place; DROP + CREATE IF NOT EXISTS is idempotent).
    failures.extend(
        _run_ddl_statements(
            cur,
            [
                "DROP INDEX IF EXISTS image_harvest.occ_fts_idx",
                _OCC_FTS_INDEX_SQL,
            ],
            label="identity.fts",
        )
    )
    return failures


# Kept for tests / docs that grep the migration surface.
_FOCUS_COLUMNS_SQL = "\n".join(
    s + ("" if s.rstrip().endswith(";") else ";")
    for s in (_FOCUS_ALTER_STATEMENTS + _FOCUS_INDEX_STATEMENTS)
)

_IDENTITY_COLUMNS_SQL = "\n".join(
    s + ("" if s.rstrip().endswith(";") else ";")
    for s in (
        _IDENTITY_ALTER_STATEMENTS
        + [_ARR_TO_TEXT_FN_SQL, _OCC_FTS_INDEX_SQL]
        + _IDENTITY_INDEX_STATEMENTS
    )
)


def _migrate_occ_upsert_idx(cur) -> list[str]:
    """Replace a pre-md5 ``occ_upsert_idx`` if the live DB still has one.

    ``CREATE ... IF NOT EXISTS`` will not rewrite an existing index, and the
    old definition indexed raw ``image_url`` — long URLs exceed the btree
    row-size limit and silently drop occurrences. Idempotent: no-op when the
    index is absent or already uses ``md5``. md5()/COALESCE are IMMUTABLE.
    """
    failures: list[str] = []
    try:
        cur.execute("SAVEPOINT image_harvest_ddl")
        cur.execute(
            """
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'image_harvest' AND indexname = 'occ_upsert_idx'
            """
        )
        row = cur.fetchone()
        cur.execute("RELEASE SAVEPOINT image_harvest_ddl")
    except Exception as exc:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT image_harvest_ddl")
        except Exception:
            pass
        summary = (str(exc).strip().splitlines() or [str(exc)])[0]
        msg = f"occ_upsert.select — {summary}"
        failures.append(msg)
        print(
            f"[image_harvest.store] warning: DDL failed — {msg}",
            file=sys.stderr,
        )
        return failures
    if not row:
        return failures
    indexdef = row[0] or ""
    if "md5" in indexdef.lower():
        return failures
    return _run_ddl_statements(
        cur,
        [
            "DROP INDEX IF EXISTS image_harvest.occ_upsert_idx",
            """
            CREATE UNIQUE INDEX IF NOT EXISTS occ_upsert_idx ON image_harvest.occurrences
                (run_id, page_id, source_kind, (md5(image_url)), (COALESCE(position, -1)))
            """.strip(),
        ],
        label="occ_upsert",
    )


# Name-seed queue + loop_state — additive so a live DB whose bootstrap ran
# before these tables existed still picks them up on the next ensure.
_NAME_LOOP_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS image_harvest.name_seeds (
        id              BIGSERIAL PRIMARY KEY,
        name            TEXT NOT NULL,
        name_key        TEXT NOT NULL UNIQUE,
        gender          TEXT,
        region          TEXT,
        occupation      TEXT,
        source          TEXT NOT NULL DEFAULT 'llm',
        qid             TEXT,
        status          TEXT NOT NULL DEFAULT 'queued',
        priority        INTEGER NOT NULL DEFAULT 0,
        attempts        INTEGER NOT NULL DEFAULT 0,
        hits            INTEGER NOT NULL DEFAULT 0,
        notes           TEXT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_used_at    TIMESTAMPTZ
    )
    """.strip(),
    """
    CREATE INDEX IF NOT EXISTS name_seeds_claim_idx
        ON image_harvest.name_seeds (status, priority DESC, id)
    """.strip(),
    """
    CREATE INDEX IF NOT EXISTS name_seeds_source_idx
        ON image_harvest.name_seeds (source)
    """.strip(),
    """
    CREATE INDEX IF NOT EXISTS name_seeds_qid_idx
        ON image_harvest.name_seeds (qid) WHERE qid IS NOT NULL
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS image_harvest.loop_state (
        key             TEXT PRIMARY KEY,
        value           JSONB NOT NULL DEFAULT '{}'::jsonb,
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """.strip(),
]


def _migrate_name_loop(cur) -> list[str]:
    """Idempotent CREATE for name_seeds + loop_state (continuous name loop)."""
    return _run_ddl_statements(cur, _NAME_LOOP_STATEMENTS, label="name_loop")


def _ensure_schema(conn) -> None:
    """Apply bootstrap + additive migrations with per-statement isolation.

    Successful ALTERs are always committed even if a later CREATE INDEX fails.
    On any statement failure ``_schema_ready`` stays False so the next
    ``_connect()`` retries (a live crawler is never permanently poisoned).
    Does not raise for individual DDL failures — the connection remains usable.
    """
    global _schema_ready, _schema_failures
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        failures: list[str] = []
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            failures.extend(
                _run_ddl_statements(cur, _SCHEMA_STATEMENTS, label="bootstrap")
            )
            failures.extend(_migrate_occ_upsert_idx(cur))
            failures.extend(_migrate_focus_columns(cur))
            failures.extend(_migrate_identity_columns(cur))
            failures.extend(_migrate_name_loop(cur))
        conn.commit()
        _schema_failures = list(failures)
        if failures:
            print(
                f"[image_harvest.store] warning: schema ensure incomplete "
                f"({len(failures)} statement(s) failed); will retry on next connect",
                file=sys.stderr,
            )
            # Leave _schema_ready False so the next _connect() re-runs ensure.
            return
        _schema_ready = True


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(
            dsn,
            connect_timeout=5,
            options="-c search_path=image_harvest,public",
        )
        _ensure_schema(conn)
        _note_success()
        return conn
    except Exception as exc:
        _note_failure(exc)
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── runs ─────────────────────────────────────────────────────────────


def create_run(
    *,
    seeds: list[str],
    scope: str = "page",
    label: str | None = None,
    include_pattern: str | None = None,
    config: dict | None = None,
) -> Optional[int]:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO runs (label, seeds, scope, include_pattern, config) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (
                    label,
                    list(seeds),
                    scope,
                    include_pattern,
                    _as_jsonb(config or {}),
                ),
            )
            rid = cur.fetchone()[0]
        conn.commit()
        return int(rid)
    except Exception as exc:
        _note_store_exc(exc, context="create_run")
        return None
    finally:
        conn.close()


def update_run_stats(run_id: int, stats: dict, *, status: str | None = None) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            if status:
                cur.execute(
                    "UPDATE runs SET stats=%s, status=%s, last_heartbeat=now(), "
                    "finished_at=CASE WHEN %s IN ('completed','failed','cancelled') "
                    "THEN now() ELSE finished_at END WHERE id=%s",
                    (_as_jsonb(stats), status, status, run_id),
                )
            else:
                cur.execute(
                    "UPDATE runs SET stats=%s, last_heartbeat=now() WHERE id=%s",
                    (_as_jsonb(stats), run_id),
                )
        conn.commit()
        return True
    except Exception as exc:
        _note_store_exc(exc, context=f"update_run_stats #{run_id}")
        return False
    finally:
        conn.close()


def heartbeat(run_id: int) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE runs SET last_heartbeat=now() WHERE id=%s", (run_id,))
        conn.commit()
    except Exception as exc:
        _note_failure(exc)
    finally:
        conn.close()


def get_run(run_id: int) -> Optional[dict]:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, label, status, seeds, scope, include_pattern, config, stats, "
                "started_at, finished_at, last_heartbeat FROM runs WHERE id=%s",
                (run_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        keys = (
            "id",
            "label",
            "status",
            "seeds",
            "scope",
            "include_pattern",
            "config",
            "stats",
            "started_at",
            "finished_at",
            "last_heartbeat",
        )
        return dict(zip(keys, row))
    except Exception as exc:
        _note_failure(exc)
        return None
    finally:
        conn.close()


def list_runs(limit: int = 20, status: str | None = None) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            if status:
                cur.execute(
                    "SELECT id, label, status, seeds, scope, stats, started_at, finished_at "
                    "FROM runs WHERE status=%s ORDER BY started_at DESC LIMIT %s",
                    (status, limit),
                )
            else:
                cur.execute(
                    "SELECT id, label, status, seeds, scope, stats, started_at, finished_at "
                    "FROM runs ORDER BY started_at DESC LIMIT %s",
                    (limit,),
                )
            rows = cur.fetchall()
        keys = ("id", "label", "status", "seeds", "scope", "stats", "started_at", "finished_at")
        return [dict(zip(keys, r)) for r in rows]
    except Exception as exc:
        _note_failure(exc)
        return []
    finally:
        conn.close()


def set_run_status(run_id: int, status: str) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE runs SET status=%s, "
                "finished_at=CASE WHEN %s IN ('completed','failed','cancelled') "
                "THEN now() ELSE finished_at END WHERE id=%s",
                (status, status, run_id),
            )
        conn.commit()
        return True
    except Exception as exc:
        _note_failure(exc)
        return False
    finally:
        conn.close()


# ── frontier ─────────────────────────────────────────────────────────


def enqueue_urls(
    run_id: int,
    urls: list[tuple[str, int]],  # (url, depth)
    *,
    referer_page_id: int | None = None,
    seed: str | None = None,
    seed_category: str | None = None,
    discovery_source: str | None = None,
    license: str | None = None,
    attribution: str | None = None,
    creator: str | None = None,
    credit: str | None = None,
) -> int:
    """Insert pending frontier rows in ONE batched statement. Returns count newly inserted.

    Previously looped one INSERT per URL (a full round trip per row) — at
    thousands of URLs/cycle that dominated wall-clock time for no reason,
    since every row in one call shares the same seed/license/etc. fields.
    Now built as a single ``INSERT ... SELECT ... FROM UNNEST(...)`` so N
    URLs cost one round trip regardless of N.
    """
    url_list: list[str] = []
    depth_list: list[int] = []
    host_list: list[str] = []
    from urllib.parse import urlparse

    for url, depth in urls:
        if not url:
            continue
        url_list.append(url)
        depth_list.append(int(depth or 0))
        host_list.append((urlparse(url).hostname or "").lower())
    if not url_list:
        return 0
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO urls (run_id, url, host, depth, referer_page_id, seed,
                    seed_category, discovery_source, license, attribution, creator, credit)
                SELECT %s, u, h, d, %s, %s, %s, %s, %s, %s, %s, %s
                FROM UNNEST(%s::text[], %s::text[], %s::int[]) AS t(u, h, d)
                ON CONFLICT (run_id, url) DO NOTHING
                """,
                (
                    run_id,
                    referer_page_id,
                    seed,
                    seed_category,
                    discovery_source,
                    license,
                    attribution,
                    creator,
                    credit,
                    url_list,
                    host_list,
                    depth_list,
                ),
            )
            inserted = int(cur.rowcount or 0)
        conn.commit()
        return inserted
    except Exception as exc:
        _note_failure(exc)
        return 0
    finally:
        conn.close()


def sweep_expired_leases(run_id: int | None = None) -> int:
    """Reset fetching rows whose lease expired back to pending (no attempt bump).

    Prefer ``reclaim_stale_leases`` for live runs — it increments attempts and
    permanently errors rows that have exhausted their retry budget.
    """
    return reclaim_stale_leases(run_id, max_attempts=None, bump_attempts=False)


def reclaim_stale_leases(
    run_id: int | None = None,
    *,
    max_attempts: int | None = 3,
    bump_attempts: bool = True,
) -> int:
    """Reset expired ``fetching`` leases so a resumed/stalled run can continue.

    Rows whose ``lease_until < now()`` go back to ``pending`` (attempts bumped
    when ``bump_attempts``) so they can be reclaimed. Once ``attempts`` has
    reached ``max_attempts``, they are marked ``error`` instead of looping
    forever. Also pauses runs whose heartbeat went silent.
    """
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            if bump_attempts and max_attempts is not None:
                n = 0
                # Exhausted retries → permanent error.
                if run_id is None:
                    cur.execute(
                        "UPDATE urls SET status='error', lease_until=NULL, "
                        "error=COALESCE(NULLIF(error, ''), 'stale lease — max attempts') "
                        "WHERE status='fetching' AND lease_until < now() "
                        "AND attempts >= %s",
                        (max_attempts,),
                    )
                else:
                    cur.execute(
                        "UPDATE urls SET status='error', lease_until=NULL, "
                        "error=COALESCE(NULLIF(error, ''), 'stale lease — max attempts') "
                        "WHERE run_id=%s AND status='fetching' AND lease_until < now() "
                        "AND attempts >= %s",
                        (run_id, max_attempts),
                    )
                n += int(cur.rowcount or 0)
                # Still-retryable → pending with attempts bump.
                if run_id is None:
                    cur.execute(
                        "UPDATE urls SET status='pending', lease_until=NULL, "
                        "attempts=attempts+1, "
                        "error=COALESCE(NULLIF(error, ''), 'stale lease reclaimed') "
                        "WHERE status='fetching' AND lease_until < now() "
                        "AND attempts < %s",
                        (max_attempts,),
                    )
                else:
                    cur.execute(
                        "UPDATE urls SET status='pending', lease_until=NULL, "
                        "attempts=attempts+1, "
                        "error=COALESCE(NULLIF(error, ''), 'stale lease reclaimed') "
                        "WHERE run_id=%s AND status='fetching' AND lease_until < now() "
                        "AND attempts < %s",
                        (run_id, max_attempts),
                    )
                n += int(cur.rowcount or 0)
            else:
                if run_id is None:
                    cur.execute(
                        "UPDATE urls SET status='pending', lease_until=NULL "
                        "WHERE status='fetching' AND lease_until < now()"
                    )
                else:
                    cur.execute(
                        "UPDATE urls SET status='pending', lease_until=NULL "
                        "WHERE run_id=%s AND status='fetching' AND lease_until < now()",
                        (run_id,),
                    )
                n = cur.rowcount
            # Stale running runs without a heartbeat → paused.
            cur.execute(
                "UPDATE runs SET status='paused' WHERE status='running' "
                "AND last_heartbeat < now() - interval '10 min'"
            )
        conn.commit()
        return int(n or 0)
    except Exception as exc:
        _note_failure(exc)
        return 0
    finally:
        conn.close()


def claim_url(run_id: int, *, max_attempts: int = 3, lease_minutes: int = 5) -> Optional[dict]:
    """Claim one pending/error URL with FOR UPDATE SKIP LOCKED — GLOBALLY,
    across every run, not just ``run_id``.

    ``urls.run_id`` is PROVENANCE (which run first discovered/enqueued a
    URL), never a claim scope. A run that ends (page-cap reached, cycle
    moves on, crawler restarts) must not strand its still-pending backlog —
    the frontier is one shared, long-lived pool, and whichever run is
    currently active drains it. ``run_id`` is accepted here (and passed
    straight through to ``_process_url`` by the caller) purely so results
    get attributed to the run doing the CURRENT work — it plays no part in
    deciding which rows are claimable. See the incident this fixed: 8,942
    already-discovered URLs sat permanently unreachable under old/finished
    run_ids while the "current" run's own frontier was empty.

    HOST-DIVERSE ordering: among claimable rows, prefer a host that has NO
    currently-``fetching`` row ANYWHERE yet (ties broken by depth, id).
    Plain ``ORDER BY depth, id`` claimed strictly in insertion order, so when
    the frontier is dominated by a handful of hosts (e.g. thousands of
    low-id Wikimedia rows), every worker in a batch claimed from the SAME
    host and then serialized behind that host's
    ``IMAGE_HARVEST_HOST_CONCURRENCY`` semaphore — measured in production as
    the crawler effectively working only ~2 hosts at a time even with many
    worker threads and an idle box.

    Implemented as two statements rather than one JOIN because Postgres
    rejects ``FOR UPDATE`` combined with ``GROUP BY`` anywhere in the query
    (confirmed live: "FOR UPDATE is not allowed with GROUP BY clause") —
    even when the aggregate is in a joined subquery. The active-host read is
    a plain, unlocked, index-backed query; it only informs a PREFERENCE
    ordering, so a little staleness between the two statements (another
    worker claiming concurrently) is harmless — worst case one round claims
    a host that just became active a moment ago, no different from before.
    """
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT host FROM urls WHERE status='fetching'")
            active_hosts = [r[0] for r in cur.fetchall() if r and r[0]]
            cur.execute(
                """
                UPDATE urls SET status='fetching', attempts=attempts+1,
                       last_attempt_at=now(),
                       lease_until=now() + (%s || ' minutes')::interval
                WHERE id = (
                    SELECT id FROM urls
                    WHERE status IN ('pending','error')
                      AND attempts < %s AND next_attempt_at <= now()
                    ORDER BY (host = ANY(%s)) ASC, depth, id
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id, url, host, depth, attempts, seed, seed_category,
                          discovery_source, license, attribution, creator, credit
                """,
                (str(lease_minutes), max_attempts, active_hosts),
            )
            row = cur.fetchone()
        conn.commit()
        if not row:
            return None
        return {
            "id": row[0],
            "url": row[1],
            "host": row[2],
            "depth": row[3],
            "attempts": row[4],
            "seed": row[5],
            "seed_category": row[6],
            "discovery_source": row[7],
            "license": row[8],
            "attribution": row[9],
            "creator": row[10],
            "credit": row[11],
        }
    except Exception as exc:
        _note_failure(exc)
        return None
    finally:
        conn.close()


def adopt_orphaned_urls(target_run_id: int, *, source_run_id: int | None = None) -> int:
    """Reassign provenance (``urls.run_id``) of still-claimable rows onto
    ``target_run_id`` — an OPTIONAL admin/reporting helper, NOT required for
    the crawler itself. ``claim_url``/``frontier_counts`` already treat every
    ``pending``/``error`` row as claimable and countable regardless of which
    run originally discovered it, so orphaned rows are picked up automatically
    with no reassignment needed. Use this only if you want a run's own
    per-run stats/reporting to reflect rows adopted from elsewhere.

    Exists because a hand-written ``UPDATE urls SET run_id=...`` hits
    ``duplicate key value violates unique constraint "urls_run_id_url_key"``
    the moment the same URL text already exists under the target run — this
    handles that case by construction: rows that would collide are dropped
    as redundant duplicates (never errors) BEFORE the reassignment, so the
    UPDATE that follows is always conflict-free.

    ``source_run_id=None`` (default) adopts from EVERY other run; pass a
    specific run id to adopt only that run's leftovers. Returns the number
    of rows actually reassigned.
    """
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            if source_run_id is None:
                cur.execute(
                    """
                    DELETE FROM urls o
                    WHERE o.run_id <> %s AND o.status IN ('pending', 'error')
                      AND EXISTS (
                          SELECT 1 FROM urls t
                          WHERE t.run_id = %s AND t.url = o.url
                      )
                    """,
                    (target_run_id, target_run_id),
                )
                cur.execute(
                    "UPDATE urls SET run_id = %s "
                    "WHERE run_id <> %s AND status IN ('pending', 'error')",
                    (target_run_id, target_run_id),
                )
            else:
                cur.execute(
                    """
                    DELETE FROM urls o
                    WHERE o.run_id = %s AND o.status IN ('pending', 'error')
                      AND EXISTS (
                          SELECT 1 FROM urls t
                          WHERE t.run_id = %s AND t.url = o.url
                      )
                    """,
                    (source_run_id, target_run_id),
                )
                cur.execute(
                    "UPDATE urls SET run_id = %s "
                    "WHERE run_id = %s AND status IN ('pending', 'error')",
                    (target_run_id, source_run_id),
                )
            n = int(cur.rowcount or 0)
        conn.commit()
        return n
    except Exception as exc:
        _note_failure(exc)
        return 0
    finally:
        conn.close()


def finish_url(
    url_id: int,
    *,
    status: str,
    http_status: int | None = None,
    error: str | None = None,
    retry_after_seconds: float | None = None,
    exhaust_retries: bool = False,
) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            if exhaust_retries:
                cur.execute(
                    "UPDATE urls SET status=%s, http_status=%s, error=%s, lease_until=NULL, "
                    "attempts=GREATEST(attempts, 999) WHERE id=%s",
                    (status, http_status, error, url_id),
                )
            elif status == "error" and retry_after_seconds is not None:
                cur.execute(
                    "UPDATE urls SET status=%s, http_status=%s, error=%s, lease_until=NULL, "
                    "next_attempt_at=now() + (%s || ' seconds')::interval WHERE id=%s",
                    (status, http_status, error, str(retry_after_seconds), url_id),
                )
            else:
                cur.execute(
                    "UPDATE urls SET status=%s, http_status=%s, error=%s, lease_until=NULL WHERE id=%s",
                    (status, http_status, error, url_id),
                )
        conn.commit()
    except Exception as exc:
        _note_failure(exc)
    finally:
        conn.close()


def frontier_counts(run_id: int | None = None) -> dict[str, int]:
    """Status -> count. ``run_id=None`` (default) counts GLOBALLY across every
    run — the frontier is a single shared pool (see ``claim_url``), so that is
    what actually decides whether the crawler has work left. Pass an explicit
    ``run_id`` for per-run reporting (status tools, cycle leftover logging).
    """
    conn = _connect()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            if run_id is None:
                cur.execute("SELECT status, COUNT(*) FROM urls GROUP BY status")
            else:
                cur.execute(
                    "SELECT status, COUNT(*) FROM urls WHERE run_id=%s GROUP BY status",
                    (run_id,),
                )
            return {r[0]: int(r[1]) for r in cur.fetchall()}
    except Exception as exc:
        _note_failure(exc)
        return {}
    finally:
        conn.close()


# ── hosts / robots ───────────────────────────────────────────────────


def get_host(host: str) -> Optional[dict]:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT host, robots_txt, robots_fetched_at, robots_allowed, crawl_delay_ms, "
                "render_policy FROM hosts WHERE host=%s",
                (host,),
            )
            row = cur.fetchone()
        if not row:
            return None
        keys = (
            "host",
            "robots_txt",
            "robots_fetched_at",
            "robots_allowed",
            "crawl_delay_ms",
            "render_policy",
        )
        return dict(zip(keys, row))
    except Exception as exc:
        _note_failure(exc)
        return None
    finally:
        conn.close()


def upsert_host_robots(
    host: str,
    *,
    robots_txt: str | None,
    robots_allowed: bool | None,
    crawl_delay_ms: int | None,
) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO hosts (host, robots_txt, robots_fetched_at, robots_allowed, crawl_delay_ms)
                VALUES (%s, %s, now(), %s, %s)
                ON CONFLICT (host) DO UPDATE SET
                    robots_txt=EXCLUDED.robots_txt,
                    robots_fetched_at=EXCLUDED.robots_fetched_at,
                    robots_allowed=EXCLUDED.robots_allowed,
                    crawl_delay_ms=EXCLUDED.crawl_delay_ms,
                    updated_at=now()
                """,
                (host, robots_txt, robots_allowed, crawl_delay_ms),
            )
        conn.commit()
    except Exception as exc:
        _note_failure(exc)
    finally:
        conn.close()


# ── pages / visits / images / occurrences ────────────────────────────


def upsert_page(
    url: str,
    *,
    title: str | None = None,
    last_status: int | None = None,
    last_error: str | None = None,
    html_sha256: str | None = None,
    render_mode: str | None = None,
    js_heavy: bool = False,
) -> Optional[int]:
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").lower()
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pages (url, host, title, last_status, last_error, html_sha256,
                                   last_render_mode, js_heavy, last_crawled_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (url) DO UPDATE SET
                    title=COALESCE(EXCLUDED.title, pages.title),
                    last_status=COALESCE(EXCLUDED.last_status, pages.last_status),
                    last_error=EXCLUDED.last_error,
                    html_sha256=COALESCE(EXCLUDED.html_sha256, pages.html_sha256),
                    last_render_mode=COALESCE(EXCLUDED.last_render_mode, pages.last_render_mode),
                    js_heavy=EXCLUDED.js_heavy,
                    last_crawled_at=now()
                RETURNING id
                """,
                (url, host, title, last_status, last_error, html_sha256, render_mode, js_heavy),
            )
            pid = cur.fetchone()[0]
        conn.commit()
        return int(pid)
    except Exception as exc:
        _note_failure(exc)
        return None
    finally:
        conn.close()


def upsert_visit(
    run_id: int,
    page_id: int,
    *,
    render_mode: str = "http",
    http_status: int | None = None,
    error: str | None = None,
    html_sha256: str | None = None,
    bytes_read: int | None = None,
    candidates_found: int = 0,
) -> Optional[int]:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO visits (run_id, page_id, render_mode, finished_at, http_status,
                                    error, html_sha256, bytes_read, candidates_found)
                VALUES (%s, %s, %s, now(), %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, page_id) DO UPDATE SET
                    render_mode=EXCLUDED.render_mode,
                    finished_at=now(),
                    http_status=EXCLUDED.http_status,
                    error=EXCLUDED.error,
                    html_sha256=EXCLUDED.html_sha256,
                    bytes_read=EXCLUDED.bytes_read,
                    candidates_found=EXCLUDED.candidates_found
                RETURNING id
                """,
                (
                    run_id,
                    page_id,
                    render_mode,
                    http_status,
                    error,
                    html_sha256,
                    bytes_read,
                    candidates_found,
                ),
            )
            vid = cur.fetchone()[0]
        conn.commit()
        return int(vid)
    except Exception as exc:
        _note_failure(exc)
        return None
    finally:
        conn.close()


# ── dhash <-> bigint round-trip ──────────────────────────────────────
#
# ``images.dhash`` is a signed 64-bit ``bigint`` column, but
# ``hashing.compute_dhash`` produces an UNSIGNED 64-bit value (any of the 2**64
# possible bit patterns). Any hash with the high bit set (>= 2**63) exceeds
# postgres's signed bigint range and previously made the whole image INSERT
# fail with "bigint out of range" — which then failed the occurrence's
# foreign key and silently dropped the image. Fixed with a bijective
# unsigned<->signed mapping applied at the store boundary (every write and
# every read), so the column type/index are unchanged and every one of the
# 2**64 possible hash values round-trips losslessly.
_UINT64_MASK = (1 << 64) - 1
_INT64_SIGN_BIT = 1 << 63
_UINT64_MODULUS = 1 << 64


def dhash_to_signed(value: int | None) -> int | None:
    """Map an unsigned 64-bit dhash onto the signed 64-bit range a bigint column stores.

    Values >= 2**63 wrap to negative, exactly like a two's-complement
    reinterpretation of the same 64 bits. Masks to 64 bits first so any
    caller-side over/under-flow can't produce an out-of-range bigint either.
    """
    if value is None:
        return None
    v = int(value) & _UINT64_MASK
    if v >= _INT64_SIGN_BIT:
        v -= _UINT64_MODULUS
    return v


def dhash_from_signed(value: int | None) -> int | None:
    """Inverse of ``dhash_to_signed`` — recovers the original unsigned 64-bit dhash."""
    if value is None:
        return None
    v = int(value)
    if v < 0:
        v += _UINT64_MODULUS
    return v


def image_exists(sha256: str) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM images WHERE sha256=%s", (sha256.lower(),))
            return cur.fetchone() is not None
    except Exception as exc:
        _note_failure(exc)
        return False
    finally:
        conn.close()


def upsert_image(
    *,
    sha256: str,
    mime: str,
    bytes_len: int,
    width: int | None,
    height: int | None,
    dhash: int | None,
    s3_bucket: str,
    s3_key: str,
) -> bool:
    """Insert image row; on conflict just bump last_seen_at. Never writes similar rows.

    ``dhash`` is an unsigned 64-bit value; converted to the signed range the
    bigint column stores via ``dhash_to_signed`` so a hash with the high bit
    set can never overflow the column (see the comment above that helper).
    A row-level failure (bad param, overflow, etc.) is reported per-row via
    ``_note_store_exc`` — it must never flip the whole store to "unavailable"
    the way ``_note_failure`` does, or a single bad image silently masks the
    fact that its dependent occurrence write will also fail (FK violation).
    """
    conn = _connect()
    if conn is None:
        return False
    try:
        signed_dhash = dhash_to_signed(int(dhash) if dhash is not None else None)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO images (sha256, mime, bytes, width, height, dhash, s3_bucket, s3_key)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (sha256) DO UPDATE SET last_seen_at=now()
                """,
                (sha256.lower(), mime, bytes_len, width, height, signed_dhash, s3_bucket, s3_key),
            )
        conn.commit()
        return True
    except Exception as exc:
        _note_store_exc(exc, context=f"upsert_image {sha256[:12]}")
        return False
    finally:
        conn.close()


def update_image_analysis(
    sha256: str,
    *,
    focus: str | None = None,
    focus_score: float | None = None,
    focus_hit: bool | None = None,
    face_count: int | None = None,
    face_boxes: list | dict | None = None,
    largest_face_ratio: float | None = None,
    is_human: bool | None = None,
    people_score: float | None = None,
    detector: str | None = None,
    visual_error: str | None = None,
) -> bool:
    """Short-transaction UPDATE of focus/human analysis fields on one image."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE images SET
                    analyzed_at = now(),
                    focus = %s,
                    focus_score = %s,
                    focus_hit = %s,
                    face_count = %s,
                    face_boxes = %s,
                    largest_face_ratio = %s,
                    is_human = COALESCE(%s, false),
                    people_score = %s,
                    detector = %s,
                    visual_error = %s
                WHERE sha256 = %s
                """,
                (
                    focus,
                    float(focus_score) if focus_score is not None else None,
                    bool(focus_hit) if focus_hit is not None else None,
                    int(face_count) if face_count is not None else None,
                    _as_jsonb(face_boxes) if face_boxes is not None else None,
                    float(largest_face_ratio) if largest_face_ratio is not None else None,
                    bool(is_human) if is_human is not None else None,
                    float(people_score) if people_score is not None else None,
                    detector,
                    visual_error,
                    sha256.lower(),
                ),
            )
        conn.commit()
        return True
    except Exception as exc:
        # Param/serialisation errors must NOT flip the store to "unavailable"
        # — leave analyzed_at NULL so the next only_unanalyzed backfill retries.
        _note_store_exc(exc, context=f"update_image_analysis {sha256[:12]}")
        return False
    finally:
        conn.close()


def list_unanalyzed_images(
    *,
    run_id: int | None = None,
    limit: int = 50,
    only_unanalyzed: bool = True,
) -> list[dict]:
    """Rows needing (or eligible for) focus backfill. Short read; caller analyzes."""
    conn = _connect()
    if conn is None:
        return []
    clauses = ["TRUE"]
    args: list[Any] = []
    if only_unanalyzed:
        clauses.append("i.analyzed_at IS NULL")
    if run_id is not None:
        clauses.append(
            "EXISTS (SELECT 1 FROM occurrences o WHERE o.image_sha256=i.sha256 AND o.run_id=%s)"
        )
        args.append(run_id)
    where = " AND ".join(clauses)
    args.append(limit)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT i.sha256, i.mime, i.bytes, i.width, i.height, i.s3_bucket, i.s3_key,
                       i.analyzed_at
                FROM images i
                WHERE {where}
                ORDER BY i.first_seen_at ASC
                LIMIT %s
                """,
                args,
            )
            keys = (
                "sha256",
                "mime",
                "bytes",
                "width",
                "height",
                "s3_bucket",
                "s3_key",
                "analyzed_at",
            )
            return [dict(zip(keys, r)) for r in cur.fetchall()]
    except Exception as exc:
        _note_failure(exc)
        return []
    finally:
        conn.close()


def occurrence_text_for_image(sha256: str) -> dict:
    """Best-effort text metadata from the newest occurrence of an image."""
    conn = _connect()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT alt, title, figcaption, caption, nearby_text, filename
                FROM occurrences WHERE image_sha256=%s
                ORDER BY captured_at DESC LIMIT 1
                """,
                (sha256.lower(),),
            )
            row = cur.fetchone()
            if not row:
                return {}
            keys = ("alt", "title", "figcaption", "caption", "nearby_text", "filename")
            return {k: (v or "") for k, v in zip(keys, row)}
    except Exception as exc:
        _note_failure(exc)
        return {}
    finally:
        conn.close()


def upsert_occurrence(
    *,
    image_sha256: str,
    page_id: int,
    run_id: int,
    source_kind: str,
    image_url: str,
    position: int | None = None,
    final_image_url: str | None = None,
    filename: str | None = None,
    srcset_descriptor: str | None = None,
    alt: str | None = None,
    title: str | None = None,
    aria_label: str | None = None,
    figcaption: str | None = None,
    caption: str | None = None,
    nearby_text: str | None = None,
    width_attr: int | None = None,
    height_attr: int | None = None,
    is_rendered: bool = False,
    http_status: int | None = None,
    error: str | None = None,
    summary: str | None = None,
    summary_model: str | None = None,
    person_names: list[str] | None = None,
    person_roles: list[str] | None = None,
    context: str | None = None,
    names_source: str | None = None,
    page_title: str | None = None,
    site_name: str | None = None,
    section: str | None = None,
    page_topic: str | None = None,
    seed: str | None = None,
    seed_category: str | None = None,
    discovery_source: str | None = None,
    license: str | None = None,
    attribution: str | None = None,
    creator: str | None = None,
    credit: str | None = None,
    summary_json: dict | None = None,
) -> Optional[int]:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO occurrences (
                    image_sha256, page_id, run_id, source_kind, position, image_url,
                    final_image_url, filename, srcset_descriptor, alt, title, aria_label,
                    figcaption, caption, nearby_text, width_attr, height_attr,
                    is_rendered, http_status, error, summary, summary_model,
                    person_names, person_roles, context, names_source,
                    page_title, site_name, section, page_topic,
                    seed, seed_category, discovery_source,
                    license, attribution, creator, credit, summary_json
                ) VALUES (
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                )
                ON CONFLICT (run_id, page_id, source_kind, (md5(image_url)), (COALESCE(position, -1)))
                DO UPDATE SET
                    alt = COALESCE(EXCLUDED.alt, occurrences.alt),
                    title = COALESCE(EXCLUDED.title, occurrences.title),
                    aria_label = COALESCE(EXCLUDED.aria_label, occurrences.aria_label),
                    figcaption = COALESCE(EXCLUDED.figcaption, occurrences.figcaption),
                    caption = COALESCE(EXCLUDED.caption, occurrences.caption),
                    nearby_text = COALESCE(EXCLUDED.nearby_text, occurrences.nearby_text),
                    final_image_url = COALESCE(EXCLUDED.final_image_url, occurrences.final_image_url),
                    summary = COALESCE(EXCLUDED.summary, occurrences.summary),
                    summary_model = COALESCE(EXCLUDED.summary_model, occurrences.summary_model),
                    person_names = COALESCE(EXCLUDED.person_names, occurrences.person_names),
                    person_roles = COALESCE(EXCLUDED.person_roles, occurrences.person_roles),
                    context = COALESCE(EXCLUDED.context, occurrences.context),
                    names_source = COALESCE(EXCLUDED.names_source, occurrences.names_source),
                    page_title = COALESCE(EXCLUDED.page_title, occurrences.page_title),
                    site_name = COALESCE(EXCLUDED.site_name, occurrences.site_name),
                    section = COALESCE(EXCLUDED.section, occurrences.section),
                    page_topic = COALESCE(EXCLUDED.page_topic, occurrences.page_topic),
                    seed = COALESCE(EXCLUDED.seed, occurrences.seed),
                    seed_category = COALESCE(EXCLUDED.seed_category, occurrences.seed_category),
                    discovery_source = COALESCE(EXCLUDED.discovery_source, occurrences.discovery_source),
                    license = COALESCE(EXCLUDED.license, occurrences.license),
                    attribution = COALESCE(EXCLUDED.attribution, occurrences.attribution),
                    creator = COALESCE(EXCLUDED.creator, occurrences.creator),
                    credit = COALESCE(EXCLUDED.credit, occurrences.credit),
                    summary_json = COALESCE(EXCLUDED.summary_json, occurrences.summary_json),
                    http_status = COALESCE(EXCLUDED.http_status, occurrences.http_status),
                    error = EXCLUDED.error,
                    captured_at = now()
                RETURNING id
                """,
                (
                    image_sha256.lower(),
                    page_id,
                    run_id,
                    source_kind,
                    position,
                    image_url,
                    final_image_url,
                    filename,
                    srcset_descriptor,
                    alt,
                    title,
                    aria_label,
                    figcaption,
                    caption,
                    nearby_text,
                    width_attr,
                    height_attr,
                    is_rendered,
                    http_status,
                    error,
                    summary,
                    summary_model,
                    list(person_names) if person_names else None,
                    list(person_roles) if person_roles else None,
                    context,
                    names_source,
                    page_title,
                    site_name,
                    section,
                    page_topic,
                    seed,
                    seed_category,
                    discovery_source,
                    license,
                    attribution,
                    creator,
                    credit,
                    _as_jsonb(summary_json) if summary_json is not None else None,
                ),
            )
            oid = cur.fetchone()[0]
            if person_names:
                _rollup_image_person_names(cur, image_sha256.lower())
        conn.commit()
        return int(oid)
    except Exception as exc:
        _note_store_exc(exc, context="upsert_occurrence")
        return None
    finally:
        conn.close()


def _rollup_image_person_names(cur, sha256: str) -> None:
    """Union occurrence person_names onto the images row; set has_named_person."""
    cur.execute(
        """
        UPDATE images SET
            person_names = sub.names,
            has_named_person = (cardinality(sub.names) > 0)
        FROM (
            SELECT COALESCE(
                array_agg(DISTINCT n ORDER BY n),
                ARRAY[]::text[]
            ) AS names
            FROM (
                SELECT unnest(person_names) AS n
                FROM occurrences
                WHERE image_sha256=%s AND person_names IS NOT NULL
            ) x
            WHERE n IS NOT NULL AND length(trim(n)) > 0
        ) sub
        WHERE images.sha256=%s
        """,
        (sha256, sha256),
    )


def update_occurrence_summary(
    occurrence_id: int,
    summary: str,
    model: str,
    *,
    person_names: list[str] | None = None,
    person_roles: list[str] | None = None,
    context: str | None = None,
    names_source: str | None = None,
    summary_json: dict | None = None,
) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE occurrences SET
                    summary=%s,
                    summary_model=%s,
                    person_names=COALESCE(%s, person_names),
                    person_roles=COALESCE(%s, person_roles),
                    context=COALESCE(%s, context),
                    names_source=COALESCE(%s, names_source),
                    summary_json=COALESCE(%s, summary_json)
                WHERE id=%s
                RETURNING image_sha256
                """,
                (
                    summary,
                    model,
                    list(person_names) if person_names else None,
                    list(person_roles) if person_roles else None,
                    context,
                    names_source,
                    _as_jsonb(summary_json) if summary_json is not None else None,
                    occurrence_id,
                ),
            )
            row = cur.fetchone()
            if row and person_names:
                _rollup_image_person_names(cur, row[0])
        conn.commit()
        return True
    except Exception as exc:
        _note_store_exc(exc, context=f"update_occurrence_summary #{occurrence_id}")
        return False
    finally:
        conn.close()


def get_image(sha256: str) -> Optional[dict]:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT sha256, mime, bytes, width, height, dhash, s3_bucket, s3_key, "
                "first_seen_at, last_seen_at, person_names, has_named_person, "
                "is_human, people_score, face_count, focus "
                "FROM images WHERE sha256=%s",
                (sha256.lower(),),
            )
            row = cur.fetchone()
            if not row:
                return None
            keys = (
                "sha256",
                "mime",
                "bytes",
                "width",
                "height",
                "dhash",
                "s3_bucket",
                "s3_key",
                "first_seen_at",
                "last_seen_at",
                "person_names",
                "has_named_person",
                "is_human",
                "people_score",
                "face_count",
                "focus",
            )
            img = dict(zip(keys, row))
            img["dhash"] = dhash_from_signed(img["dhash"])
            cur.execute(
                "SELECT o.id, o.run_id, o.source_kind, o.position, o.image_url, o.final_image_url, "
                "o.alt, o.title, o.aria_label, o.figcaption, o.nearby_text, o.summary, "
                "o.person_names, o.person_roles, o.context, o.names_source, "
                "o.page_title, o.site_name, o.section, o.page_topic, "
                "o.seed, o.seed_category, o.discovery_source, "
                "o.license, o.attribution, o.creator, o.credit, "
                "p.url AS page_url "
                "FROM occurrences o JOIN pages p ON p.id=o.page_id "
                "WHERE o.image_sha256=%s ORDER BY o.captured_at DESC",
                (sha256.lower(),),
            )
            ok = (
                "id",
                "run_id",
                "source_kind",
                "position",
                "image_url",
                "final_image_url",
                "alt",
                "title",
                "aria_label",
                "figcaption",
                "nearby_text",
                "summary",
                "person_names",
                "person_roles",
                "context",
                "names_source",
                "page_title",
                "site_name",
                "section",
                "page_topic",
                "seed",
                "seed_category",
                "discovery_source",
                "license",
                "attribution",
                "creator",
                "credit",
                "page_url",
            )
            img["occurrences"] = [dict(zip(ok, r)) for r in cur.fetchall()]
        return img
    except Exception as exc:
        _note_failure(exc)
        return None
    finally:
        conn.close()


def list_images(
    *,
    run_id: int | None = None,
    page_url: str | None = None,
    host: str | None = None,
    source_kind: str | None = None,
    min_width: int | None = None,
    min_bytes: int | None = None,
    is_human: bool | None = None,
    focus: str | None = None,
    min_people_score: float | None = None,
    min_face_count: int | None = None,
    has_faces: bool | None = None,
    person_name: str | None = None,
    has_named_person: bool | None = None,
    seed: str | None = None,
    seed_category: str | None = None,
    discovery_source: str | None = None,
    page_topic: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    clauses = ["TRUE"]
    args: list[Any] = []
    if run_id is not None:
        clauses.append("o.run_id=%s")
        args.append(run_id)
    if page_url:
        clauses.append("p.url=%s")
        args.append(page_url)
    if host:
        clauses.append("p.host=%s")
        args.append(host.lower())
    if source_kind:
        clauses.append("o.source_kind=%s")
        args.append(source_kind)
    if min_width is not None:
        clauses.append("i.width >= %s")
        args.append(min_width)
    if min_bytes is not None:
        clauses.append("i.bytes >= %s")
        args.append(min_bytes)
    if is_human is True:
        clauses.append("i.is_human IS TRUE")
    elif is_human is False:
        clauses.append("(i.is_human IS NOT TRUE)")
    if focus:
        clauses.append("i.focus=%s")
        args.append(focus)
    if min_people_score is not None:
        clauses.append("COALESCE(i.people_score, 0) >= %s")
        args.append(min_people_score)
    if min_face_count is not None:
        clauses.append("COALESCE(i.face_count, 0) >= %s")
        args.append(min_face_count)
    if has_faces is True:
        clauses.append("COALESCE(i.face_count, 0) > 0")
    elif has_faces is False:
        clauses.append("COALESCE(i.face_count, 0) = 0")
    if person_name:
        clauses.append(
            "EXISTS (SELECT 1 FROM unnest(COALESCE(i.person_names, o.person_names, ARRAY[]::text[])) n "
            "WHERE n ILIKE %s)"
        )
        args.append(f"%{person_name}%")
    if has_named_person is True:
        clauses.append("i.has_named_person IS TRUE")
    elif has_named_person is False:
        clauses.append("(i.has_named_person IS NOT TRUE)")
    if seed:
        clauses.append("o.seed ILIKE %s")
        args.append(seed)
    if seed_category:
        clauses.append("o.seed_category ILIKE %s")
        args.append(seed_category)
    if discovery_source:
        clauses.append("o.discovery_source=%s")
        args.append(discovery_source)
    if page_topic:
        clauses.append("o.page_topic ILIKE %s")
        args.append(f"%{page_topic}%")
    where = " AND ".join(clauses)
    args.extend([limit, offset])
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT DISTINCT i.sha256, i.mime, i.bytes, i.width, i.height,
                       LEFT(COALESCE(o.alt,''), 80) AS alt_snippet,
                       p.url AS first_page,
                       i.is_human, i.people_score, i.face_count, i.focus, i.focus_hit,
                       i.person_names, i.has_named_person,
                       o.context, o.page_title, o.seed, o.license, o.credit
                FROM images i
                JOIN occurrences o ON o.image_sha256=i.sha256
                JOIN pages p ON p.id=o.page_id
                WHERE {where}
                ORDER BY i.sha256
                LIMIT %s OFFSET %s
                """,
                args,
            )
            keys = (
                "sha256",
                "mime",
                "bytes",
                "width",
                "height",
                "alt_snippet",
                "first_page",
                "is_human",
                "people_score",
                "face_count",
                "focus",
                "focus_hit",
                "person_names",
                "has_named_person",
                "context",
                "page_title",
                "seed",
                "license",
                "credit",
            )
            return [dict(zip(keys, r)) for r in cur.fetchall()]
    except Exception as exc:
        _note_failure(exc)
        return []
    finally:
        conn.close()


def search_metadata(
    query: str = "",
    *,
    host: str | None = None,
    source_kind: str | None = None,
    has_alt: bool | None = None,
    min_dimension: int | None = None,
    is_human: bool | None = None,
    focus: str | None = None,
    min_people_score: float | None = None,
    min_face_count: int | None = None,
    has_faces: bool | None = None,
    person_name: str | None = None,
    has_named_person: bool | None = None,
    seed: str | None = None,
    seed_category: str | None = None,
    discovery_source: str | None = None,
    page_topic: str | None = None,
    limit: int = 30,
) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    clauses: list[str] = []
    args: list[Any] = []
    q = (query or "").strip()
    if q:
        clauses.append(
            "to_tsvector('english', coalesce(o.alt,'')||' '||coalesce(o.title,'')||' '||"
            "coalesce(o.figcaption,'')||' '||coalesce(o.caption,'')||' '||"
            "coalesce(o.nearby_text,'')||' '||coalesce(o.filename,'')||' '||"
            "coalesce(o.context,'')||' '||coalesce(array_to_string(o.person_names, ' '),'')) "
            "@@ plainto_tsquery('english', %s)"
        )
        args.append(q)
    else:
        clauses.append("TRUE")
    if host:
        clauses.append("p.host=%s")
        args.append(host.lower())
    if source_kind:
        clauses.append("o.source_kind=%s")
        args.append(source_kind)
    if has_alt is True:
        clauses.append("o.alt IS NOT NULL AND length(trim(o.alt)) > 0")
    elif has_alt is False:
        clauses.append("(o.alt IS NULL OR length(trim(o.alt)) = 0)")
    if min_dimension is not None:
        clauses.append("GREATEST(COALESCE(i.width,0), COALESCE(i.height,0)) >= %s")
        args.append(min_dimension)
    if is_human is True:
        clauses.append("i.is_human IS TRUE")
    elif is_human is False:
        clauses.append("(i.is_human IS NOT TRUE)")
    if focus:
        clauses.append("i.focus=%s")
        args.append(focus)
    if min_people_score is not None:
        clauses.append("COALESCE(i.people_score, 0) >= %s")
        args.append(min_people_score)
    if min_face_count is not None:
        clauses.append("COALESCE(i.face_count, 0) >= %s")
        args.append(min_face_count)
    if has_faces is True:
        clauses.append("COALESCE(i.face_count, 0) > 0")
    elif has_faces is False:
        clauses.append("COALESCE(i.face_count, 0) = 0")
    if person_name:
        clauses.append(
            "EXISTS (SELECT 1 FROM unnest(COALESCE(o.person_names, ARRAY[]::text[])) n "
            "WHERE n ILIKE %s)"
        )
        args.append(f"%{person_name}%")
    if has_named_person is True:
        clauses.append(
            "(i.has_named_person IS TRUE OR "
            "(o.person_names IS NOT NULL AND cardinality(o.person_names) > 0))"
        )
    elif has_named_person is False:
        clauses.append(
            "(i.has_named_person IS NOT TRUE AND "
            "(o.person_names IS NULL OR cardinality(o.person_names) = 0))"
        )
    if seed:
        clauses.append("o.seed ILIKE %s")
        args.append(seed)
    if seed_category:
        clauses.append("o.seed_category ILIKE %s")
        args.append(seed_category)
    if discovery_source:
        clauses.append("o.discovery_source=%s")
        args.append(discovery_source)
    if page_topic:
        clauses.append("o.page_topic ILIKE %s")
        args.append(f"%{page_topic}%")
    where = " AND ".join(clauses)
    args.append(limit)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT o.id, o.image_sha256, o.source_kind, o.alt, o.title, o.figcaption,
                       o.nearby_text, o.person_names, o.person_roles, o.context,
                       o.page_title, o.seed, o.seed_category, o.discovery_source,
                       o.page_topic, o.license, o.credit, o.creator,
                       p.url AS page_url, i.width, i.height,
                       i.is_human, i.people_score, i.face_count, i.has_named_person
                FROM occurrences o
                JOIN pages p ON p.id=o.page_id
                JOIN images i ON i.sha256=o.image_sha256
                WHERE {where}
                LIMIT %s
                """,
                args,
            )
            keys = (
                "id",
                "image_sha256",
                "source_kind",
                "alt",
                "title",
                "figcaption",
                "nearby_text",
                "person_names",
                "person_roles",
                "context",
                "page_title",
                "seed",
                "seed_category",
                "discovery_source",
                "page_topic",
                "license",
                "credit",
                "creator",
                "page_url",
                "width",
                "height",
                "is_human",
                "people_score",
                "face_count",
                "has_named_person",
            )
            return [dict(zip(keys, r)) for r in cur.fetchall()]
    except Exception as exc:
        _note_failure(exc)
        return []
    finally:
        conn.close()


def stats(run_id: int | None = None, host: str | None = None) -> dict:
    conn = _connect()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            args: list[Any] = []
            where_o = ["TRUE"]
            if run_id is not None:
                where_o.append("o.run_id=%s")
                args.append(run_id)
            if host:
                where_o.append("p.host=%s")
                args.append(host.lower())
            w = " AND ".join(where_o)
            cur.execute(
                f"""
                SELECT COUNT(DISTINCT i.sha256), COALESCE(SUM(DISTINCT i.bytes),0),
                       COUNT(o.id)
                FROM occurrences o
                JOIN images i ON i.sha256=o.image_sha256
                JOIN pages p ON p.id=o.page_id
                WHERE {w}
                """,
                args,
            )
            n_img, total_bytes, n_occ = cur.fetchone()
            cur.execute(
                f"""
                SELECT i.mime, COUNT(DISTINCT i.sha256)
                FROM occurrences o
                JOIN images i ON i.sha256=o.image_sha256
                JOIN pages p ON p.id=o.page_id
                WHERE {w}
                GROUP BY i.mime ORDER BY 2 DESC
                """,
                args,
            )
            by_mime = {r[0]: int(r[1]) for r in cur.fetchall()}
            cur.execute(
                f"""
                SELECT o.source_kind, COUNT(*)
                FROM occurrences o
                JOIN pages p ON p.id=o.page_id
                WHERE {w}
                GROUP BY o.source_kind ORDER BY 2 DESC
                """,
                args,
            )
            by_kind = {r[0]: int(r[1]) for r in cur.fetchall()}
            # Focus / human breakdown (columns may be null on legacy rows).
            cur.execute(
                f"""
                SELECT
                    COUNT(DISTINCT i.sha256) FILTER (WHERE i.is_human IS TRUE),
                    COUNT(DISTINCT i.sha256) FILTER (WHERE COALESCE(i.face_count,0) > 0),
                    COUNT(DISTINCT i.sha256) FILTER (WHERE i.analyzed_at IS NOT NULL),
                    COUNT(DISTINCT i.sha256) FILTER (WHERE i.analyzed_at IS NULL)
                FROM occurrences o
                JOIN images i ON i.sha256=o.image_sha256
                JOIN pages p ON p.id=o.page_id
                WHERE {w}
                """,
                args,
            )
            n_human, n_faces, n_analyzed, n_unanalyzed = cur.fetchone()
            cur.execute(
                f"""
                SELECT
                    CASE
                        WHEN i.people_score IS NULL THEN 'unknown'
                        WHEN i.people_score < 0.25 THEN '0-0.25'
                        WHEN i.people_score < 0.5 THEN '0.25-0.5'
                        WHEN i.people_score < 0.75 THEN '0.5-0.75'
                        ELSE '0.75-1'
                    END AS bucket,
                    COUNT(DISTINCT i.sha256)
                FROM occurrences o
                JOIN images i ON i.sha256=o.image_sha256
                JOIN pages p ON p.id=o.page_id
                WHERE {w}
                GROUP BY 1 ORDER BY 1
                """,
                args,
            )
            people_buckets = {r[0]: int(r[1]) for r in cur.fetchall()}
            cur.execute(
                f"""
                SELECT p.host, COUNT(DISTINCT i.sha256)
                FROM occurrences o
                JOIN images i ON i.sha256=o.image_sha256
                JOIN pages p ON p.id=o.page_id
                WHERE {w}
                GROUP BY p.host ORDER BY 2 DESC LIMIT 15
                """,
                args,
            )
            top_hosts = {r[0]: int(r[1]) for r in cur.fetchall()}
            # Named-person stats.
            cur.execute(
                f"""
                SELECT
                    COUNT(*) FILTER (
                        WHERE o.person_names IS NOT NULL AND cardinality(o.person_names) > 0
                    ),
                    COUNT(*)
                FROM occurrences o
                JOIN pages p ON p.id=o.page_id
                WHERE {w}
                """,
                args,
            )
            n_named_occ, n_occ_all = cur.fetchone()
            cur.execute(
                f"""
                SELECT n, COUNT(*) AS c
                FROM occurrences o
                JOIN pages p ON p.id=o.page_id
                CROSS JOIN LATERAL unnest(o.person_names) AS n
                WHERE {w} AND o.person_names IS NOT NULL
                GROUP BY n
                ORDER BY c DESC, n ASC
                LIMIT 20
                """,
                args,
            )
            top_person_names = {r[0]: int(r[1]) for r in cur.fetchall()}
            named_share = (
                round(float(n_named_occ or 0) / float(n_occ_all), 3)
                if n_occ_all
                else 0.0
            )
        return {
            "images": int(n_img or 0),
            "occurrences": int(n_occ or 0),
            "bytes": int(total_bytes or 0),
            "by_mime": by_mime,
            "by_source_kind": by_kind,
            "human_images": int(n_human or 0),
            "images_with_faces": int(n_faces or 0),
            "analyzed": int(n_analyzed or 0),
            "unanalyzed": int(n_unanalyzed or 0),
            "people_score_buckets": people_buckets,
            "top_hosts": top_hosts,
            "named_person_occurrences": int(n_named_occ or 0),
            "named_person_share": named_share,
            "top_person_names": top_person_names,
            "dedupe_ratio": (
                round(1 - (n_img / n_occ), 3) if n_occ and n_img is not None else 0.0
            ),
        }
    except Exception as exc:
        _note_failure(exc)
        return {}
    finally:
        conn.close()


def export_occurrences(run_id: int) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT o.id, o.image_sha256, o.source_kind, o.position, o.image_url,
                       o.final_image_url, o.filename, o.alt, o.title, o.aria_label,
                       o.figcaption, o.nearby_text, o.summary, o.http_status,
                       o.person_names, o.person_roles, o.context, o.names_source,
                       o.page_title, o.site_name, o.section, o.page_topic,
                       o.seed, o.seed_category, o.discovery_source,
                       o.license, o.attribution, o.creator, o.credit,
                       i.mime, i.bytes, i.width, i.height, i.s3_key, p.url AS page_url
                FROM occurrences o
                JOIN images i ON i.sha256=o.image_sha256
                JOIN pages p ON p.id=o.page_id
                WHERE o.run_id=%s
                ORDER BY o.id
                """,
                (run_id,),
            )
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as exc:
        _note_failure(exc)
        return []
    finally:
        conn.close()


def occurrences_needing_summary(run_id: int, limit: int = 50) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT o.id, o.alt, o.title, o.aria_label, o.figcaption, o.nearby_text,
                       o.caption, o.filename, o.image_url,
                       o.person_names, o.person_roles, o.context, o.names_source,
                       COALESCE(o.page_title, p.title) AS page_title,
                       o.site_name, o.section, o.page_topic,
                       p.url AS page_url
                FROM occurrences o
                JOIN pages p ON p.id=o.page_id
                WHERE o.run_id=%s AND (o.summary IS NULL OR o.summary='')
                ORDER BY o.id LIMIT %s
                """,
                (run_id, limit),
            )
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as exc:
        _note_failure(exc)
        return []
    finally:
        conn.close()


# ── name_seeds / loop_state (continuous Indian-name discovery loop) ───


def _name_key(name: str) -> str:
    return " ".join((name or "").strip().split()).casefold()


def add_name_seeds(rows: list[dict]) -> dict:
    """Insert name seeds. Returns ``{inserted, dup, skipped}``.

    ``ON CONFLICT (name_key) DO NOTHING`` — duplicates count as ``dup``.
    Rows lacking a usable name are ``skipped``.
    """
    out = {"inserted": 0, "dup": 0, "skipped": 0}
    if not rows:
        return out
    conn = _connect()
    if conn is None:
        out["skipped"] = len(rows)
        return out
    try:
        with conn.cursor() as cur:
            for row in rows:
                name = " ".join(str(row.get("name") or "").split()).strip()
                if not name:
                    out["skipped"] += 1
                    continue
                key = _name_key(name)
                cur.execute(
                    """
                    INSERT INTO image_harvest.name_seeds
                        (name, name_key, gender, region, occupation, source, qid,
                         status, priority, notes)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (name_key) DO NOTHING
                    RETURNING id
                    """,
                    (
                        name,
                        key,
                        (row.get("gender") or None),
                        (row.get("region") or None),
                        (row.get("occupation") or None),
                        (row.get("source") or "llm"),
                        (row.get("qid") or None),
                        (row.get("status") or "queued"),
                        int(row.get("priority") or 0),
                        (row.get("notes") or None),
                    ),
                )
                if cur.fetchone():
                    out["inserted"] += 1
                else:
                    out["dup"] += 1
        conn.commit()
        return out
    except Exception as exc:
        _note_store_exc(exc, context="add_name_seeds")
        out["skipped"] = max(out["skipped"], len(rows) - out["inserted"] - out["dup"])
        return out
    finally:
        conn.close()


def claim_name_seeds(
    n: int,
    *,
    statuses: tuple[str, ...] = ("queued",),
    mark: str = "claimed",
) -> list[dict]:
    """Atomically claim up to ``n`` name seeds (FOR UPDATE SKIP LOCKED)."""
    n = max(0, int(n))
    if n <= 0:
        return []
    conn = _connect()
    if conn is None:
        return []
    status_list = tuple(s for s in statuses if s) or ("queued",)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE image_harvest.name_seeds AS ns
                SET status = %s,
                    attempts = attempts + 1,
                    last_used_at = now()
                WHERE ns.id IN (
                    SELECT id FROM image_harvest.name_seeds
                    WHERE status = ANY(%s)
                    ORDER BY priority DESC, id
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id, name, name_key, gender, region, occupation, source,
                          qid, status, priority, attempts, hits, notes,
                          created_at, last_used_at
                """,
                (mark, list(status_list), n),
            )
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        conn.commit()
        return rows
    except Exception as exc:
        _note_store_exc(exc, context="claim_name_seeds")
        return []
    finally:
        conn.close()


def finish_name_seed(
    name_or_id: str | int,
    *,
    status: str,
    hits: int,
    notes: str | None = None,
) -> bool:
    """Mark a claimed/used seed finished (``used`` / ``rejected`` / …)."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            if isinstance(name_or_id, int) or (
                isinstance(name_or_id, str) and name_or_id.isdigit()
            ):
                cur.execute(
                    """
                    UPDATE image_harvest.name_seeds
                    SET status = %s, hits = %s, notes = COALESCE(%s, notes),
                        last_used_at = now()
                    WHERE id = %s
                    """,
                    (status, int(hits), notes, int(name_or_id)),
                )
            else:
                key = _name_key(str(name_or_id))
                cur.execute(
                    """
                    UPDATE image_harvest.name_seeds
                    SET status = %s, hits = %s, notes = COALESCE(%s, notes),
                        last_used_at = now()
                    WHERE name_key = %s
                    """,
                    (status, int(hits), notes, key),
                )
            ok = (cur.rowcount or 0) > 0
        conn.commit()
        return ok
    except Exception as exc:
        _note_store_exc(exc, context="finish_name_seed")
        return False
    finally:
        conn.close()


# ── category/place/occupation seed queue (broad, no-name discovery) ───


def _category_key(category: str, kind: str = "") -> str:
    return f"{(kind or '').strip().lower()}::{' '.join((category or '').split()).strip().lower()}"


def add_category_seeds(rows: list[dict]) -> dict:
    """Insert category/place/occupation seeds. Returns ``{inserted, dup, skipped}``.

    Same shape as ``add_name_seeds`` — ``ON CONFLICT (category_key) DO NOTHING``.
    """
    out = {"inserted": 0, "dup": 0, "skipped": 0}
    if not rows:
        return out
    conn = _connect()
    if conn is None:
        out["skipped"] = len(rows)
        return out
    try:
        with conn.cursor() as cur:
            for row in rows:
                category = " ".join(str(row.get("category") or "").split()).strip()
                if not category:
                    out["skipped"] += 1
                    continue
                kind = (row.get("kind") or "commons_category").strip()
                key = _category_key(category, kind)
                cur.execute(
                    """
                    INSERT INTO image_harvest.category_seeds
                        (category, category_key, kind, region, source, status, priority, notes)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (category_key) DO NOTHING
                    RETURNING id
                    """,
                    (
                        category,
                        key,
                        kind,
                        (row.get("region") or None),
                        (row.get("source") or "builtin"),
                        (row.get("status") or "queued"),
                        int(row.get("priority") or 0),
                        (row.get("notes") or None),
                    ),
                )
                if cur.fetchone():
                    out["inserted"] += 1
                else:
                    out["dup"] += 1
        conn.commit()
        return out
    except Exception as exc:
        _note_store_exc(exc, context="add_category_seeds")
        out["skipped"] = max(out["skipped"], len(rows) - out["inserted"] - out["dup"])
        return out
    finally:
        conn.close()


def claim_category_seeds(
    n: int,
    *,
    statuses: tuple[str, ...] = ("queued",),
    mark: str = "claimed",
) -> list[dict]:
    """Atomically claim up to ``n`` category seeds (FOR UPDATE SKIP LOCKED).

    Rotates through the whole pool: a claimed-and-finished seed goes back to
    ``queued`` (see ``finish_category_seed``) rather than being consumed
    once, since a Commons category keeps yielding new/updated files over
    time and there is no LLM-driven refill leg for this queue the way there
    is for names.
    """
    n = max(0, int(n))
    if n <= 0:
        return []
    conn = _connect()
    if conn is None:
        return []
    status_list = tuple(s for s in statuses if s) or ("queued",)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE image_harvest.category_seeds AS cs
                SET status = %s,
                    attempts = attempts + 1,
                    last_used_at = now()
                WHERE cs.id IN (
                    SELECT id FROM image_harvest.category_seeds
                    WHERE status = ANY(%s)
                    ORDER BY priority DESC, last_used_at NULLS FIRST, id
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id, category, category_key, kind, region, source,
                          status, priority, attempts, hits, notes,
                          created_at, last_used_at
                """,
                (mark, list(status_list), n),
            )
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        conn.commit()
        return rows
    except Exception as exc:
        _note_store_exc(exc, context="claim_category_seeds")
        return []
    finally:
        conn.close()


def finish_category_seed(
    seed_id: int,
    *,
    hits: int,
    notes: str | None = None,
    requeue: bool = True,
) -> bool:
    """Mark a claimed category seed finished; by default rotates back to
    ``queued`` (rather than a terminal ``used``) so the pool cycles forever."""
    conn = _connect()
    if conn is None:
        return False
    status = "queued" if requeue else "used"
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE image_harvest.category_seeds
                SET status = %s, hits = hits + %s, notes = COALESCE(%s, notes)
                WHERE id = %s
                """,
                (status, int(hits), notes, int(seed_id)),
            )
            ok = (cur.rowcount or 0) > 0
        conn.commit()
        return ok
    except Exception as exc:
        _note_store_exc(exc, context="finish_category_seed")
        return False
    finally:
        conn.close()


def category_seed_keys() -> set[str]:
    """All ``category_key`` values currently in ``image_harvest.category_seeds``."""
    conn = _connect()
    if conn is None:
        return set()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT category_key FROM image_harvest.category_seeds")
            return {str(r[0]) for r in cur.fetchall() if r and r[0]}
    except Exception as exc:
        _note_store_exc(exc, context="category_seed_keys")
        return set()
    finally:
        conn.close()


def category_seed_stats() -> dict:
    """Counts by status/kind for the category_seeds queue (mirrors name_seed_stats)."""
    empty = {"by_status": {}, "by_kind": {}, "total_hits": 0, "total": 0}
    conn = _connect()
    if conn is None:
        return empty
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, COUNT(*) FROM image_harvest.category_seeds GROUP BY status"
            )
            by_status = {r[0]: int(r[1]) for r in cur.fetchall()}
            cur.execute(
                "SELECT kind, COUNT(*) FROM image_harvest.category_seeds GROUP BY kind"
            )
            by_kind = {r[0]: int(r[1]) for r in cur.fetchall()}
            cur.execute(
                "SELECT COALESCE(SUM(hits),0), COUNT(*) FROM image_harvest.category_seeds"
            )
            row = cur.fetchone() or (0, 0)
        return {
            "by_status": by_status,
            "by_kind": by_kind,
            "total_hits": int(row[0] or 0),
            "total": int(row[1] or 0),
        }
    except Exception as exc:
        _note_store_exc(exc, context="category_seed_stats")
        return empty
    finally:
        conn.close()


def category_seed_count() -> int:
    """Total rows in ``category_seeds`` (used to decide whether to seed it)."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM image_harvest.category_seeds")
            row = cur.fetchone()
            return int(row[0]) if row else 0
    except Exception as exc:
        _note_store_exc(exc, context="category_seed_count")
        return 0
    finally:
        conn.close()


def name_seed_stats() -> dict:
    """Counts by status/source, top regions/occupations, total hits."""
    empty = {
        "by_status": {},
        "by_source": {},
        "top_regions": [],
        "top_occupations": [],
        "total_hits": 0,
        "total": 0,
    }
    conn = _connect()
    if conn is None:
        return empty
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, COUNT(*) FROM image_harvest.name_seeds GROUP BY status"
            )
            by_status = {r[0]: int(r[1]) for r in cur.fetchall()}
            cur.execute(
                "SELECT source, COUNT(*) FROM image_harvest.name_seeds GROUP BY source"
            )
            by_source = {r[0]: int(r[1]) for r in cur.fetchall()}
            cur.execute(
                """
                SELECT region, COUNT(*) AS c FROM image_harvest.name_seeds
                WHERE region IS NOT NULL AND region <> ''
                GROUP BY region ORDER BY c DESC LIMIT 10
                """
            )
            top_regions = [{"region": r[0], "count": int(r[1])} for r in cur.fetchall()]
            cur.execute(
                """
                SELECT occupation, COUNT(*) AS c FROM image_harvest.name_seeds
                WHERE occupation IS NOT NULL AND occupation <> ''
                GROUP BY occupation ORDER BY c DESC LIMIT 10
                """
            )
            top_occupations = [
                {"occupation": r[0], "count": int(r[1])} for r in cur.fetchall()
            ]
            cur.execute(
                "SELECT COALESCE(SUM(hits),0), COUNT(*) FROM image_harvest.name_seeds"
            )
            row = cur.fetchone() or (0, 0)
        return {
            "by_status": by_status,
            "by_source": by_source,
            "top_regions": top_regions,
            "top_occupations": top_occupations,
            "total_hits": int(row[0] or 0),
            "total": int(row[1] or 0),
        }
    except Exception as exc:
        _note_store_exc(exc, context="name_seed_stats")
        return empty
    finally:
        conn.close()


def loop_state_get(key: str) -> dict:
    """Return the JSON object stored under ``key`` (empty dict if missing)."""
    conn = _connect()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT value FROM image_harvest.loop_state WHERE key = %s",
                (key,),
            )
            row = cur.fetchone()
        if not row or row[0] is None:
            return {}
        val = row[0]
        if isinstance(val, dict):
            return dict(val)
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return {}
    except Exception as exc:
        _note_store_exc(exc, context="loop_state_get")
        return {}
    finally:
        conn.close()


def loop_state_set(key: str, value: dict, *, merge: bool = True) -> bool:
    """Upsert loop_state. When ``merge``, shallow-merge onto the existing value."""
    if not key:
        return False
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            payload = dict(value or {})
            if merge:
                cur.execute(
                    "SELECT value FROM image_harvest.loop_state WHERE key = %s",
                    (key,),
                )
                row = cur.fetchone()
                existing = row[0] if row else {}
                if isinstance(existing, str):
                    try:
                        existing = json.loads(existing)
                    except Exception:
                        existing = {}
                if not isinstance(existing, dict):
                    existing = {}
                merged = dict(existing)
                merged.update(payload)
                payload = merged
            cur.execute(
                """
                INSERT INTO image_harvest.loop_state (key, value, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (key) DO UPDATE
                    SET value = EXCLUDED.value, updated_at = now()
                """,
                (key, _as_jsonb(payload)),
            )
        conn.commit()
        return True
    except Exception as exc:
        _note_store_exc(exc, context="loop_state_set")
        return False
    finally:
        conn.close()


def person_names_for_run(run_id: int, *, limit: int = 40) -> list[str]:
    """Distinct non-empty person_names from occurrences of ``run_id`` (≤limit)."""
    if run_id is None:
        return []
    limit = max(1, min(int(limit), 200))
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT n
                FROM image_harvest.occurrences o
                CROSS JOIN LATERAL unnest(o.person_names) AS n
                WHERE o.run_id = %s
                  AND o.person_names IS NOT NULL
                  AND n IS NOT NULL AND btrim(n) <> ''
                ORDER BY n
                LIMIT %s
                """,
                (int(run_id), limit),
            )
            return [str(r[0]).strip() for r in cur.fetchall() if r and r[0]]
    except Exception as exc:
        _note_store_exc(exc, context="person_names_for_run")
        return []
    finally:
        conn.close()


def name_seed_keys() -> set[str]:
    """All ``name_key`` values currently in ``image_harvest.name_seeds``."""
    conn = _connect()
    if conn is None:
        return set()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT name_key FROM image_harvest.name_seeds")
            return {str(r[0]) for r in cur.fetchall() if r and r[0]}
    except Exception as exc:
        _note_store_exc(exc, context="name_seed_keys")
        return set()
    finally:
        conn.close()


def corpus_window_stats(
    *,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """Read-only corpus counts in an optional ``first_seen_at`` / ``captured_at`` window.

    Returns totals for images / is_human / human+named / human+face+named,
    plus occurrence/page/host counts, per-discovery_source human-image
    breakdown, and top seeds/sources by occurrence count — all from
    ``image_harvest`` only.
    """
    empty = {
        "images": 0,
        "is_human": 0,
        "human_named": 0,
        "human_face_named": 0,
        "occurrences": 0,
        "pages": 0,
        "hosts": 0,
        "by_discovery_source": {},
        "top_seeds": [],
        "top_discovery_sources": [],
        "since": since,
        "until": until,
        "hours": 0.0,
        "human_per_hour": 0.0,
    }
    conn = _connect()
    if conn is None:
        return empty
    img_clauses = ["TRUE"]
    occ_clauses = ["TRUE"]
    args_img: list[Any] = []
    args_occ: list[Any] = []
    if since:
        img_clauses.append("i.first_seen_at >= %s::timestamptz")
        occ_clauses.append("o.captured_at >= %s::timestamptz")
        args_img.append(since)
        args_occ.append(since)
    if until:
        img_clauses.append("i.first_seen_at < %s::timestamptz")
        occ_clauses.append("o.captured_at < %s::timestamptz")
        args_img.append(until)
        args_occ.append(until)
    w_img = " AND ".join(img_clauses)
    w_occ = " AND ".join(occ_clauses)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    COUNT(*),
                    COUNT(*) FILTER (WHERE i.is_human IS TRUE),
                    COUNT(*) FILTER (
                        WHERE i.is_human IS TRUE AND i.has_named_person IS TRUE
                    ),
                    COUNT(*) FILTER (
                        WHERE i.is_human IS TRUE
                          AND COALESCE(i.face_count, 0) >= 1
                          AND i.has_named_person IS TRUE
                    )
                FROM image_harvest.images i
                WHERE {w_img}
                """,
                args_img,
            )
            n_img, n_human, n_named, n_face_named = cur.fetchone() or (0, 0, 0, 0)
            cur.execute(
                f"""
                SELECT COUNT(*), COUNT(DISTINCT o.page_id), COUNT(DISTINCT p.host)
                FROM image_harvest.occurrences o
                JOIN image_harvest.pages p ON p.id = o.page_id
                WHERE {w_occ}
                """,
                args_occ,
            )
            n_occ, n_pages, n_hosts = cur.fetchone() or (0, 0, 0)
            # Human images in window, grouped by occurrence discovery_source.
            cur.execute(
                f"""
                SELECT COALESCE(NULLIF(o.discovery_source, ''), '(none)') AS src,
                       COUNT(DISTINCT i.sha256)
                FROM image_harvest.occurrences o
                JOIN image_harvest.images i ON i.sha256 = o.image_sha256
                WHERE {w_occ} AND i.is_human IS TRUE
                GROUP BY 1 ORDER BY 2 DESC
                """,
                args_occ,
            )
            by_src = {str(r[0]): int(r[1]) for r in cur.fetchall()}
            cur.execute(
                f"""
                SELECT COALESCE(NULLIF(o.seed, ''), '(none)') AS seed, COUNT(*)
                FROM image_harvest.occurrences o
                WHERE {w_occ}
                GROUP BY 1 ORDER BY 2 DESC LIMIT 15
                """,
                args_occ,
            )
            top_seeds = [
                {"seed": str(r[0]), "count": int(r[1])} for r in cur.fetchall()
            ]
            cur.execute(
                f"""
                SELECT COALESCE(NULLIF(o.discovery_source, ''), '(none)') AS src,
                       COUNT(*)
                FROM image_harvest.occurrences o
                WHERE {w_occ}
                GROUP BY 1 ORDER BY 2 DESC LIMIT 15
                """,
                args_occ,
            )
            top_sources = [
                {"discovery_source": str(r[0]), "count": int(r[1])}
                for r in cur.fetchall()
            ]
            # Hours spanned by the window (for rate).
            hours = 0.0
            if since and until:
                cur.execute(
                    "SELECT EXTRACT(EPOCH FROM (%s::timestamptz - %s::timestamptz)) / 3600.0",
                    (until, since),
                )
                hours = float((cur.fetchone() or (0,))[0] or 0)
            elif since:
                cur.execute(
                    "SELECT EXTRACT(EPOCH FROM (now() - %s::timestamptz)) / 3600.0",
                    (since,),
                )
                hours = float((cur.fetchone() or (0,))[0] or 0)
            elif until:
                cur.execute(
                    """
                    SELECT EXTRACT(EPOCH FROM (
                        %s::timestamptz - COALESCE(MIN(first_seen_at), %s::timestamptz)
                    )) / 3600.0
                    FROM image_harvest.images
                    """,
                    (until, until),
                )
                hours = float((cur.fetchone() or (0,))[0] or 0)
            else:
                cur.execute(
                    """
                    SELECT EXTRACT(EPOCH FROM (
                        now() - COALESCE(MIN(first_seen_at), now())
                    )) / 3600.0
                    FROM image_harvest.images
                    """
                )
                hours = float((cur.fetchone() or (0,))[0] or 0)
            hours = max(0.0, hours)
            human_per_hour = (float(n_human) / hours) if hours > 0 else 0.0
        return {
            "images": int(n_img or 0),
            "is_human": int(n_human or 0),
            "human_named": int(n_named or 0),
            "human_face_named": int(n_face_named or 0),
            "occurrences": int(n_occ or 0),
            "pages": int(n_pages or 0),
            "hosts": int(n_hosts or 0),
            "by_discovery_source": by_src,
            "top_seeds": top_seeds,
            "top_discovery_sources": top_sources,
            "since": since,
            "until": until,
            "hours": round(hours, 3),
            "human_per_hour": round(human_per_hour, 3),
        }
    except Exception as exc:
        _note_store_exc(exc, context="corpus_window_stats")
        return empty
    finally:
        conn.close()
