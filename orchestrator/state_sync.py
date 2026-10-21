"""Bidirectional, incremental sync of aanya's long-term Postgres state.

Keeps the Mac (local) and aanya-server brains aligned on memories, conversations,
meetings, etc. when switching ``AANYA_MODE`` between ``local`` and ``server``.

Design (copy/merge only — NEVER deletes):
  - Incremental tables use a per-table watermark (max effective timestamp already
    received/applied from the other side).
  - Reconcile tables (tiny join/alias tables with no usable ts) send ALL rows.
  - Integer SERIAL ids collide across divergent DBs, so each side keeps an
    other→local id map plus a content fingerprint for same-id dedup.
  - Conflict resolution: last-write-wins by effective timestamp. On tie or
    older remote, the local row is kept (never destroyed).
  - ``memory_state`` is excluded (per-side pipeline bookkeeping).
  - ``schedules`` is excluded (syncing would double-fire reminders).
  - Override via ``AANYA_SYNC_TABLES`` (comma-separated) to include extras.

State file: ``~/.aanya/sync_state.json`` (or ``$AANYA_STATE_DIR/sync_state.json``).
Each side only tracks what IT has received — the protocol is stateless across
HTTP calls.

CLI: ``aanya-admin sync [--pull|--push|--full]``. Auto-sync hooks are best-effort
and never raise into the user flow (disable with ``AANYA_SYNC=0``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from . import db

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    psycopg = None
    dict_row = None

# ---------------------------------------------------------------------------
# Table config
# ---------------------------------------------------------------------------

# Timestamp column names excluded from content fingerprints (editing only a
# ts column does not change the fingerprint — intentional).
_TS_FINGERPRINT_EXCLUDE = frozenset(
    {"created_at", "updated_at", "last_seen_at", "last_used_at"}
)

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Cap rows per table per call so one huge table never blows the payload.
# Override with AANYA_SYNC_ROW_CAP — a smaller cap makes each round's
# server-side apply finish faster (handy for a large first-time push so each
# batch comfortably beats the HTTP read timeout and the watermark advances).
try:
    _ROW_CAP = max(1, int(os.environ.get("AANYA_SYNC_ROW_CAP", "5000")))
except ValueError:
    _ROW_CAP = 5000

# HTTP read timeout for a /sync round trip. The server commits the whole
# batch before responding, so a large batch needs headroom; override with
# AANYA_SYNC_TIMEOUT.
try:
    _SYNC_TIMEOUT = max(30, int(os.environ.get("AANYA_SYNC_TIMEOUT", "120")))
except ValueError:
    _SYNC_TIMEOUT = 120

# Default sync set. EXCLUDED by design (documented above):
#   memory_state — per-side consolidation / procedure-mining markers
#   schedules    — operational; syncing would double-fire on both sides
_DEFAULT_TABLES: dict[str, dict[str, Any]] = {
    "conversations": {
        "pk": ["id"],
        "ts": "updated_at",
        "mode": "incremental",
        "id_type": "text",
    },
    "entities": {
        "pk": ["id"],
        "ts": "updated_at",
        "mode": "incremental",
        "id_type": "int",
    },
    "actions": {
        "pk": ["id"],
        "ts": "created_at",
        "mode": "incremental",
        "id_type": "int",
    },
    "episodes": {
        "pk": ["id"],
        "ts": "created_at",
        "mode": "incremental",
        "id_type": "int",
    },
    "exchanges": {
        "pk": ["id"],
        "ts": "created_at",
        "mode": "incremental",
        "id_type": "int",
    },
    "lessons": {
        "pk": ["id"],
        "ts": "last_seen_at",
        "mode": "incremental",
        "id_type": "int",
    },
    "meetings": {
        "pk": ["id"],
        "ts": "created_at",
        "mode": "incremental",
        "id_type": "text",
    },
    "memories": {
        "pk": ["id"],
        "ts": "created_at",
        "mode": "incremental",
        "id_type": "int",
    },
    "procedures": {
        "pk": ["id"],
        "ts": "last_seen_at",
        "mode": "incremental",
        "id_type": "int",
    },
    "projects": {
        "pk": ["id"],
        "ts": "created_at",
        "mode": "incremental",
        "id_type": "int",
    },
    "relations": {
        "pk": ["id"],
        "ts": "created_at",
        "mode": "incremental",
        "id_type": "int",
    },
    "workflows": {
        "pk": ["id"],
        "ts": "created_at",
        "mode": "incremental",
        "id_type": "int",
    },
    # Reconcile: no usable watermark — always send all rows (tiny tables).
    "entity_aliases": {
        "pk": ["id"],
        "ts": None,
        "mode": "reconcile",
        "id_type": "int",
    },
    "episode_entities": {
        "pk": ["episode_id", "entity_id"],
        "ts": None,
        "mode": "reconcile",
        "id_type": "composite",
    },
    "memory_entities": {
        "pk": ["memory_id", "entity_id"],
        "ts": None,
        "mode": "reconcile",
        "id_type": "composite",
    },
}

_EXCLUDED_DEFAULT = frozenset({"memory_state", "schedules"})

_GLOBAL_USER = "00000000-0000-0000-0000-00000000a11c"  # replaced below from shared_knowledge when importable
try:  # keep one source of truth for the shared tier's identity
    from .shared_knowledge import GLOBAL_USER_ID as _GU

    _GLOBAL_USER = str(_GU)
except Exception:  # pragma: no cover - sync must work even if the module is absent
    pass

# Parent tables before children so FKs can resolve within a batch.
_APPLY_ORDER = [
    "conversations",
    "entities",
    "meetings",
    "projects",
    "procedures",
    "lessons",
    "exchanges",
    "episodes",
    "memories",
    "workflows",
    "actions",
    "relations",
    "entity_aliases",
    "memory_entities",
    "episode_entities",
]

# Reference columns rewritten after map deltas are known.
# (column, target_table) — leave as-is if the remote id has no mapping.
_REF_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "memories": [
        ("source_exchange_id", "exchanges"),
        ("superseded_by", "memories"),
    ],
    "exchanges": [("conversation_id", "conversations")],
    "actions": [("exchange_id", "exchanges")],
    "entity_aliases": [("entity_id", "entities")],
    "memory_entities": [
        ("memory_id", "memories"),
        ("entity_id", "entities"),
    ],
    "episode_entities": [
        ("episode_id", "episodes"),
        ("entity_id", "entities"),
    ],
    "relations": [
        ("from_entity_id", "entities"),
        ("to_entity_id", "entities"),
    ],
    "workflows": [("source_exchange_id", "exchanges")],
}


def _active_tables() -> dict[str, dict[str, Any]]:
    """Return the live table config, honouring AANYA_SYNC_TABLES extras."""
    tables = dict(_DEFAULT_TABLES)
    extra = os.environ.get("AANYA_SYNC_TABLES", "").strip()
    if extra:
        # Allow including normally-excluded tables by name. Unknown names ignored.
        for name in extra.split(","):
            name = name.strip()
            if not name or name in tables:
                continue
            if name == "schedules":
                tables[name] = {
                    "pk": ["id"],
                    "ts": "created_at",
                    "mode": "incremental",
                    "id_type": "int",
                }
            elif name == "memory_state":
                tables[name] = {
                    "pk": ["id"],
                    "ts": None,
                    "mode": "reconcile",
                    "id_type": "int",
                }
    # Restrict to a named subset (comma-separated). Lets a big one-shot push be
    # split by table group — e.g. the reconcile join tables (no watermark, so a
    # full round is the only way they ever complete) at a large row cap, and the
    # heavy embedding-bearing tables at a small cap over many rounds. Unknown
    # names are ignored; an all-unknown list leaves the full set (never empties).
    only = os.environ.get("AANYA_SYNC_ONLY", "").strip()
    if only:
        keep = {n.strip() for n in only.split(",") if n.strip()}
        subset = {k: v for k, v in tables.items() if k in keep}
        if subset:
            return subset
    return tables


# Public alias used by tests / sanity imports.
TABLES = _DEFAULT_TABLES


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------

_sync_lock = threading.Lock()
_first_ask_sync_done = False


def state_path() -> Path:
    override = os.environ.get("AANYA_STATE_DIR", "").strip()
    base = Path(override).expanduser() if override else Path.home() / ".aanya"
    return base / "sync_state.json"


def empty_state() -> dict:
    return {
        "watermarks": {"received": {}, "pushed": {}},
        "map": {},
        "last_sync": None,
    }


def load_state(path: Path | None = None) -> dict:
    p = path or state_path()
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError, TypeError):
        return empty_state()
    if not isinstance(raw, dict):
        return empty_state()
    wm = raw.get("watermarks")
    if not isinstance(wm, dict):
        wm = {}
    # Accept both nested {received,pushed} and a flat legacy shape.
    if "received" in wm or "pushed" in wm:
        received = wm.get("received") if isinstance(wm.get("received"), dict) else {}
        pushed = wm.get("pushed") if isinstance(wm.get("pushed"), dict) else {}
    else:
        received = dict(wm)
        pushed = {}
    m = raw.get("map") if isinstance(raw.get("map"), dict) else {}
    return {
        "watermarks": {"received": received, "pushed": pushed},
        "map": {t: dict(v) for t, v in m.items() if isinstance(v, dict)},
        "last_sync": raw.get("last_sync"),
    }


def save_state(state: dict, path: Path | None = None) -> None:
    p = path or state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "watermarks": {
            "received": dict(state.get("watermarks", {}).get("received") or {}),
            "pushed": dict(state.get("watermarks", {}).get("pushed") or {}),
        },
        "map": {
            t: {str(k): str(v) for k, v in (m or {}).items()}
            for t, m in (state.get("map") or {}).items()
        },
        "last_sync": state.get("last_sync")
        or datetime.now(timezone.utc).isoformat(),
    }
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    tmp.replace(p)


# ---------------------------------------------------------------------------
# Serialization / fingerprint / effective ts
# ---------------------------------------------------------------------------


def _parse_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    return None


def effective_ts(row: dict, table: str, tables: dict | None = None) -> datetime:
    """COALESCE(ts_col, created_at, epoch) — used for LWW and watermarks.

    Fallback chain (documented):
      1. configured watermark column (if set and non-null)
      2. created_at (if present and non-null)
      3. Unix epoch — so a never-timestamped row still participates in
         incremental sync exactly once after the watermark advances past it
    """
    cfg = (tables or _active_tables()).get(table) or {}
    ts_col = cfg.get("ts")
    if ts_col:
        dt = _parse_ts(row.get(ts_col))
        if dt is not None:
            return dt
    dt = _parse_ts(row.get("created_at"))
    if dt is not None:
        return dt
    return _EPOCH


def fingerprint(
    row: dict, table: str | None = None, *, include_pk: bool = False
) -> str:
    """Content hash excluding id / PK cols and timestamp columns.

    Editing only a timestamp column does not change the fingerprint
    (intended — those are watermark/LWW signals, not content).

    ``include_pk=True`` keeps PK columns in the hash — needed for composite
    join tables (episode_entities / memory_entities) whose only content IS
    the FK pair, so cross-id content-dedup can still match after remapping.
    """
    cfg = _active_tables().get(table or "", {})
    pk = set(cfg.get("pk") or ["id"])
    exclude = set(_TS_FINGERPRINT_EXCLUDE)
    if not include_pk:
        exclude = exclude | pk
    payload = {k: v for k, v in row.items() if k not in exclude}
    blob = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def row_to_jsonable(row: dict) -> dict:
    """Make a DB row JSON-safe. Id keys stay as strings in the protocol."""
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            out[k] = v.isoformat()
        elif isinstance(v, uuid.UUID):
            # Any UUID column (user_id, etc.) → its canonical string form, the
            # same shape the protocol already uses for PK fields. Without this
            # the stdlib JSON encoder requests.post uses raises
            # "Object of type UUID is not JSON serializable".
            out[k] = str(v)
        elif isinstance(v, memoryview):
            out[k] = list(v)
        elif isinstance(v, (list, tuple)):
            # embeddings / text arrays
            out[k] = [
                str(x) if isinstance(x, uuid.UUID)
                else (float(x) if isinstance(x, float) else x)
                for x in v
            ]
        elif hasattr(v, "tolist"):  # numpy-ish
            out[k] = v.tolist()
        else:
            out[k] = v
    # Protocol: JSON keys for ids are always strings — coerce PK fields.
    for pk in ("id", "exchange_id", "entity_id", "memory_id", "episode_id",
               "from_entity_id", "to_entity_id", "source_exchange_id",
               "superseded_by", "conversation_id"):
        if pk in out and out[pk] is not None and not isinstance(out[pk], (dict, list)):
            # Keep conversation_id / meeting id as str; numeric ids → str too.
            out[pk] = str(out[pk])
    return out


def _pk_key(table: str, row: dict, tables: dict | None = None) -> str:
    cfg = (tables or _active_tables())[table]
    pk = cfg["pk"]
    if len(pk) == 1:
        return str(row[pk[0]])
    return ":".join(str(row[c]) for c in pk)


def _coerce_pk_value(table: str, col: str, value: Any, tables: dict | None = None) -> Any:
    if value is None:
        return None
    cfg = (tables or _active_tables())[table]
    if cfg.get("id_type") == "text" and col == "id":
        return str(value)
    if cfg.get("id_type") == "composite" or col in {
        "conversation_id",
    }:
        # conversation_id is text; composite parts are ints
        if col == "conversation_id":
            return str(value) if value is not None else None
    # Most FK/PK ints
    if col.endswith("_id") or col in {"id"} or col.endswith("_entity_id"):
        if cfg.get("id_type") == "text" and col == "id":
            return str(value)
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    return value


def _normalize_row_types(table: str, row: dict, tables: dict | None = None) -> dict:
    """Coerce stringified ids back to DB types for writes."""
    cfg = (tables or _active_tables())[table]
    out = dict(row)
    for col in list(out.keys()):
        if col in cfg["pk"] or col in {
            "exchange_id",
            "entity_id",
            "memory_id",
            "episode_id",
            "from_entity_id",
            "to_entity_id",
            "source_exchange_id",
            "superseded_by",
        }:
            out[col] = _coerce_pk_value(table, col, out[col], tables)
        elif col == "conversation_id" and out[col] is not None:
            out[col] = str(out[col])
        elif col in _TS_FINGERPRINT_EXCLUDE | {
            "started_at",
            "ended_at",
            "valid_until",
            "last_accessed_at",
            "next_run_at",
            "last_run_at",
        }:
            dt = _parse_ts(out[col])
            if dt is not None:
                out[col] = dt
    return out


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


def _ensure_owning_schemas(conn) -> None:
    """Run every owning module's own self-migrating schema DDL against this
    connection before syncing.

    state_sync is often the FIRST thing to touch the database in a process —
    a standalone ``aanya sync`` CLI run, or a detached auto-sync hook — with
    no other code path having called e.g. ``conversations._connect()`` yet to
    apply its migrations. Real incident: a fresh column
    (``conversations.title_source``) existed in code and on the long-running
    server (whose schema stays current from ordinary request traffic) but not
    in a local DB that had only ever been touched by ``aanya sync`` — every
    conversations row failed to insert with "column ... does not exist" on
    every run, forever, since state_sync had no schema of its own to fall
    back on. Reusing each module's real ``_ensure_schema(conn)`` (not a
    second copy of the DDL here) means it can never drift from what that
    module actually defines, and each is already cheap/idempotent after the
    first call in a process (a `_schema_ready` flag + shared advisory lock —
    see conversations.py's own docstring for the full history).
    Deliberately excludes ``tools/meetings.py``: it lives in the tools/
    subsystem (state_sync is core infra tools depend on, not vice versa) and
    isn't implicated in any observed drift — its own `_connect()` re-applies
    its schema unconditionally on every call anyway.
    """
    from . import conversations as _conversations
    from .memory import store as _memory_store
    from .workflows import store as _workflows_store

    for mod in (_conversations, _memory_store, _workflows_store):
        try:
            mod._ensure_schema(conn)
        except Exception as exc:
            print(
                f"[state_sync] warning: schema ensure for {mod.__name__} failed: {exc}",
                file=sys.stderr,
            )


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception as exc:
        print(f"[state_sync] warning: DB unavailable: {exc}", file=sys.stderr)
        return None
    _ensure_owning_schemas(conn)
    return conn


def _fetch_row_by_pk(cur, table: str, pk_vals: dict, tables: dict | None = None) -> dict | None:
    cfg = (tables or _active_tables())[table]
    clauses = [f"{c} = %s" for c in cfg["pk"]]
    vals = [_coerce_pk_value(table, c, pk_vals[c], tables) for c in cfg["pk"]]
    cur.execute(
        f"SELECT * FROM {table} WHERE {' AND '.join(clauses)}",
        vals,
    )
    row = cur.fetchone()
    return dict(row) if row else None


def _setval_past_max(cur, table: str) -> None:
    """Advance the SERIAL sequence past MAX(id) so future inserts don't collide."""
    cfg = _active_tables().get(table) or {}
    if cfg.get("id_type") != "int" or cfg["pk"] != ["id"]:
        return
    cur.execute(
        f"""
        SELECT setval(
            pg_get_serial_sequence(%s, 'id'),
            GREATEST(COALESCE((SELECT MAX(id) FROM {table}), 1), 1),
            true
        )
        """,
        (table,),
    )


def _insert_row(cur, table: str, row: dict, tables: dict | None = None) -> None:
    row = _normalize_row_types(table, row, tables)
    cols = list(row.keys())
    placeholders = ", ".join(["%s"] * len(cols))
    col_sql = ", ".join(cols)
    cur.execute(
        f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})",
        [row[c] for c in cols],
    )
    _setval_past_max(cur, table)


def _update_row(cur, table: str, pk_vals: dict, content: dict, tables: dict | None = None) -> None:
    """UPDATE non-PK columns from content; keep local PK."""
    cfg = (tables or _active_tables())[table]
    pk = set(cfg["pk"])
    content = _normalize_row_types(table, content, tables)
    sets = []
    vals: list[Any] = []
    for k, v in content.items():
        if k in pk:
            continue
        sets.append(f"{k} = %s")
        vals.append(v)
    if not sets:
        return
    for c in cfg["pk"]:
        vals.append(_coerce_pk_value(table, c, pk_vals[c], tables))
    cur.execute(
        f"UPDATE {table} SET {', '.join(sets)} WHERE "
        + " AND ".join(f"{c} = %s" for c in cfg["pk"]),
        vals,
    )


def _row_pk_dict(table: str, row: dict, tables: dict | None = None) -> dict:
    cfg = (tables or _active_tables())[table]
    return {c: row[c] for c in cfg["pk"]}


def _lookup_map(state: dict, table: str, remote_id: str) -> str | None:
    m = (state.get("map") or {}).get(table) or {}
    return m.get(str(remote_id))


def _set_map(state: dict, table: str, remote_id: str, local_id: str) -> None:
    state.setdefault("map", {}).setdefault(table, {})[str(remote_id)] = str(local_id)


def _remap_refs(row: dict, table: str, combined_map: dict[str, dict[str, str]]) -> dict:
    """Rewrite reference columns through other→local map. Unmapped → leave as-is."""
    out = dict(row)
    for col, target in _REF_COLUMNS.get(table, []):
        if col not in out or out[col] is None:
            continue
        rid = str(out[col])
        mapped = (combined_map.get(target) or {}).get(rid)
        if mapped is not None:
            out[col] = mapped
    return out


def _combined_id_map(state: dict, deltas: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    combined: dict[str, dict[str, str]] = {}
    for table, m in (state.get("map") or {}).items():
        combined[table] = dict(m)
    for table, m in deltas.items():
        combined.setdefault(table, {}).update(m)
    return combined


def _is_unique_violation(exc: BaseException) -> bool:
    """True when ``exc`` is (or wraps) a Postgres unique-constraint failure."""
    if psycopg is None:
        return False
    UniqueViolation = psycopg.errors.UniqueViolation
    cur: BaseException | None = exc
    while cur is not None:
        if isinstance(cur, UniqueViolation):
            return True
        cur = cur.__cause__ or cur.__context__
    return "duplicate key value violates unique constraint" in str(exc).lower()


def _find_reconcile_duplicate(
    cur, table: str, row: dict, tables: dict
) -> dict | None:
    """Find an existing row that already has the same reconcile content.

    Reconcile tables send ALL rows every sync; divergent SERIAL ids mean the
    same logical alias/link can arrive under a different PK. Match by content
    fingerprint (PK included for composite join tables). For entity_aliases,
    also match ``lower(alias)`` — that unique index is case-insensitive while
    the fingerprint is not.
    """
    cfg = tables[table]
    if cfg.get("mode") != "reconcile":
        return None

    if table == "entity_aliases" and row.get("alias") is not None:
        cur.execute(
            "SELECT * FROM entity_aliases WHERE lower(alias) = lower(%s)",
            (row["alias"],),
        )
        existing = cur.fetchone()
        if existing:
            return dict(existing)

    include_pk = cfg.get("id_type") == "composite"
    target_fp = fingerprint(row, table, include_pk=include_pk)
    # Reconcile tables are tiny — full scan is fine and stays schema-agnostic.
    cur.execute(f"SELECT * FROM {table}")
    for existing in cur.fetchall():
        existing = dict(existing)
        if fingerprint(existing, table, include_pk=include_pk) == target_fp:
            return existing
    return None


# ---------------------------------------------------------------------------
# apply_rows — the heart
# ---------------------------------------------------------------------------


def apply_rows(
    conn,
    table: str,
    rows: list[dict],
    state: dict,
    *,
    tables: dict | None = None,
) -> dict:
    """Apply remote rows into the local DB using id-map + fingerprint + LWW.

    Mutates ``state["map"]`` with new remote→local mappings. NEVER deletes.
    Returns ``{"applied": N, "skipped": N, "failed": N, "map_deltas": {...}}``.
    "skipped" is a legitimate no-op (content already matched, a map entry was
    recorded); "failed" is a genuinely unrecovered row (e.g. an FK violation)
    with no map entry at all — the two must never be conflated, since a
    caller advancing a sync watermark needs to know a row truly landed
    somewhere, not just that the batch didn't raise.

    Each row runs inside its own savepoint (nested ``conn.transaction()``) so a
    single conflict — e.g. ``entity_aliases_lower_idx`` — rolls back ONLY that
    row and never aborts the outer sync transaction.

    Fallbacks (documented):
      - No map + same id + same fingerprint → record map, no write.
      - No map + same id + remote newer → UPDATE in place, record map.
      - No map + same id + local same-or-newer → keep local, record map
        (never destroys local data on tie/older).
      - Reconcile, no map, no same id, content already present under another
        id → map to that local id, skip insert.
      - Mapped local id missing → INSERT with the local id (preserve mapping).
      - Unmapped, no local id → INSERT with remote id (preserve cross-refs).
      - UniqueViolation (any non-PK unique index) → skip after savepoint
        rollback; projects unique(name) still maps to the existing row.
      - Unmapped reference → leave dangling (never guess).
    """
    tables = tables or _active_tables()
    if table not in tables:
        return {"applied": 0, "skipped": 0, "failed": 0, "map_deltas": {}}

    applied = 0
    skipped = 0
    failed = 0
    deltas: dict[str, str] = {}
    cfg = tables[table]
    _dedup_logged = False

    with conn.cursor(row_factory=dict_row) as cur:
        # First pass: establish map + write content (refs remapped with
        # state.map + deltas accumulated so far within this batch).
        for raw in rows:
            remote_key = _pk_key(table, raw, tables)
            try:
                with conn.transaction():
                    # Nested transaction → SAVEPOINT; failure rolls back only
                    # this row so later SELECTs/INSERTs keep working.
                    combined = _combined_id_map(state, {table: deltas})
                    row = _remap_refs(raw, table, combined)

                    mapped_local = _lookup_map(state, table, remote_key)
                    if mapped_local is None:
                        mapped_local = deltas.get(remote_key)

                    if mapped_local is not None:
                        # Step 2: known mapping → target local id L
                        if cfg["id_type"] == "composite":
                            parts = str(mapped_local).split(":")
                            pk_vals = {c: parts[i] for i, c in enumerate(cfg["pk"])}
                            # A composite pk column that is ALSO a reference
                            # column (e.g. memory_entities.entity_id ->
                            # entities) can go stale: this composite mapping
                            # may have been cached back when the referenced
                            # row (entity_id) was still self-mapped, and the
                            # referenced table can be remapped LATER (its row
                            # renamed/merged into an existing one — see the
                            # entities collision fallback above). Real
                            # incident: a memory_entities row cached as
                            # "1000949:948" kept re-inserting with the STALE
                            # raw entity_id 948 forever, even after 948 had
                            # since been correctly remapped to 920 — because
                            # this branch trusted the cached split over the
                            # CURRENT map. `row` was just remapped against
                            # `combined` (the current map) a moment ago, so
                            # its value for any such column is always
                            # up-to-date — prefer it over the cached part.
                            ref_cols = {c for c, _ in _REF_COLUMNS.get(table, [])}
                            for c in cfg["pk"]:
                                if c in ref_cols and c in row:
                                    pk_vals[c] = str(row[c])
                        else:
                            pk_vals = {cfg["pk"][0]: mapped_local}
                        local = _fetch_row_by_pk(cur, table, pk_vals, tables)
                        if local is None:
                            insert = dict(row)
                            for c in cfg["pk"]:
                                insert[c] = pk_vals[c]
                            _insert_row(cur, table, insert, tables)
                            applied += 1
                        else:
                            if effective_ts(row, table, tables) > effective_ts(
                                local, table, tables
                            ):
                                _update_row(cur, table, pk_vals, row, tables)
                                applied += 1
                            else:
                                skipped += 1
                        # Re-derive the cached composite key from the
                        # (possibly just-corrected) pk_vals, not the raw
                        # mapped_local string, so a corrected mapping
                        # self-heals in the persisted map instead of needing
                        # the same correction applied on every future retry.
                        if cfg["id_type"] == "composite":
                            deltas[remote_key] = ":".join(
                                str(pk_vals[c]) for c in cfg["pk"]
                            )
                        else:
                            deltas[remote_key] = str(mapped_local)
                        continue

                    # Step 3: no map entry
                    same_id_pk = _row_pk_dict(table, row, tables)
                    local = _fetch_row_by_pk(cur, table, same_id_pk, tables)
                    if local is not None:
                        if fingerprint(row, table) == fingerprint(local, table):
                            # Same logical row — record map only.
                            skipped += 1
                        elif effective_ts(row, table, tables) > effective_ts(
                            local, table, tables
                        ):
                            _update_row(cur, table, same_id_pk, row, tables)
                            applied += 1
                        else:
                            # Local same-or-newer — keep local content; still
                            # record map so future edits flow through the
                            # mapping. Never destroys.
                            skipped += 1
                        local_key = _pk_key(table, local, tables)
                        deltas[remote_key] = local_key
                        continue

                    # Reconcile: content already present under a different id.
                    if cfg.get("mode") == "reconcile":
                        dup = _find_reconcile_duplicate(cur, table, row, tables)
                        if dup is not None:
                            local_key = _pk_key(table, dup, tables)
                            deltas[remote_key] = local_key
                            skipped += 1
                            if not _dedup_logged:
                                print(
                                    f"[state_sync] reconcile dedup {table}: "
                                    f"remote id={remote_key} → local id={local_key}",
                                    file=sys.stderr,
                                )
                                _dedup_logged = True
                            continue

                    # No local row with that id → INSERT preserving remote id.
                    _insert_row(cur, table, row, tables)
                    applied += 1
                    deltas[remote_key] = remote_key
            except Exception as exc:
                # Savepoint already rolled back; transaction is usable again.
                # projects unique(lower(name)) — map to existing by name.
                if table == "projects" and "name" in (raw if isinstance(raw, dict) else {}):
                    try:
                        with conn.transaction():
                            combined = _combined_id_map(state, {table: deltas})
                            row = _remap_refs(raw, table, combined)
                            cur.execute(
                                "SELECT * FROM projects WHERE lower(name) = lower(%s)",
                                (row["name"],),
                            )
                            existing = cur.fetchone()
                            if existing:
                                existing = dict(existing)
                                local_key = str(existing["id"])
                                if effective_ts(row, table, tables) > effective_ts(
                                    existing, table, tables
                                ):
                                    _update_row(
                                        cur, table, {"id": existing["id"]}, row, tables
                                    )
                                    applied += 1
                                else:
                                    skipped += 1
                                deltas[remote_key] = local_key
                                continue
                    except Exception as proj_exc:
                        print(
                            f"[state_sync] projects name-fallback failed: {proj_exc}",
                            file=sys.stderr,
                        )

                # procedures UNIQUE(steps) collision — two sides can independently
                # mine the identical step sequence as separate ids (mined data,
                # not a synced fact — see memory/consolidate.py's mine_procedures).
                # Map to the existing row rather than leaving it permanently
                # failed on every future sync (this was observed live: 21 real
                # collisions stalled the procedures watermark forever, since
                # nothing else recovers a plain UNIQUE violation on this table).
                if (
                    table == "procedures"
                    and _is_unique_violation(exc)
                    and isinstance(raw, dict)
                    and raw.get("steps") is not None
                ):
                    try:
                        with conn.transaction():
                            combined = _combined_id_map(state, {table: deltas})
                            row = _remap_refs(raw, table, combined)
                            cur.execute(
                                "SELECT * FROM procedures WHERE steps = %s",
                                (row["steps"],),
                            )
                            existing = cur.fetchone()
                            if existing:
                                existing = dict(existing)
                                local_key = _pk_key(table, existing, tables)
                                deltas[remote_key] = local_key
                                skipped += 1
                                print(
                                    f"[state_sync] unique skip {table} id={remote_key} "
                                    f"→ existing id={local_key}: {exc}",
                                    file=sys.stderr,
                                )
                                continue
                    except Exception as proc_exc:
                        print(
                            f"[state_sync] procedures steps-fallback failed: {proc_exc}",
                            file=sys.stderr,
                        )

                # entity_aliases lower(alias) collision — map to the existing row.
                if (
                    table == "entity_aliases"
                    and _is_unique_violation(exc)
                    and isinstance(raw, dict)
                    and raw.get("alias") is not None
                ):
                    try:
                        with conn.transaction():
                            combined = _combined_id_map(state, {table: deltas})
                            row = _remap_refs(raw, table, combined)
                            cur.execute(
                                "SELECT * FROM entity_aliases WHERE lower(alias) = lower(%s)",
                                (row["alias"],),
                            )
                            existing = cur.fetchone()
                            if existing:
                                existing = dict(existing)
                                local_key = _pk_key(table, existing, tables)
                                deltas[remote_key] = local_key
                                skipped += 1
                                print(
                                    f"[state_sync] unique skip {table} id={remote_key} "
                                    f"→ existing id={local_key}: {exc}",
                                    file=sys.stderr,
                                )
                                continue
                    except Exception as alias_exc:
                        print(
                            f"[state_sync] entity_aliases alias-fallback failed: {alias_exc}",
                            file=sys.stderr,
                        )

                # entities_name_lower_idx collision — both sides can
                # independently create an entity with the same name (e.g.
                # "hud") under different ids. Without a map entry here the
                # remote id is left dangling forever, and every dependent row
                # elsewhere in this same batch (memory_entities,
                # episode_entities, relations) that references it then fails
                # its own FK check — this was observed live: a single
                # unmapped "hud" collision permanently stalled the
                # memory_entities/episode_entities watermarks on every sync
                # run. Map to the existing row, same as entity_aliases above.
                if (
                    table == "entities"
                    and _is_unique_violation(exc)
                    and isinstance(raw, dict)
                    and raw.get("name") is not None
                ):
                    try:
                        with conn.transaction():
                            combined = _combined_id_map(state, {table: deltas})
                            row = _remap_refs(raw, table, combined)
                            cur.execute(
                                "SELECT * FROM entities WHERE lower(name) = lower(%s)",
                                (row["name"],),
                            )
                            existing = cur.fetchone()
                            if existing:
                                existing = dict(existing)
                                local_key = _pk_key(table, existing, tables)
                                deltas[remote_key] = local_key
                                skipped += 1
                                print(
                                    f"[state_sync] unique skip {table} id={remote_key} "
                                    f"→ existing id={local_key}: {exc}",
                                    file=sys.stderr,
                                )
                                continue
                    except Exception as entity_exc:
                        print(
                            f"[state_sync] entities name-fallback failed: {entity_exc}",
                            file=sys.stderr,
                        )

                # Genuinely unrecovered: unlike every other skipped += 1 above,
                # nothing here records a deltas[remote_key] map entry — this
                # row's content never landed anywhere. Counted separately from
                # "skipped" so a caller (run_sync's watermark gate) can tell a
                # real failure apart from a legitimate no-op and never treat
                # the row as processed.
                if _is_unique_violation(exc):
                    print(
                        f"[state_sync] unique skip {table} id={remote_key}: {exc}",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"[state_sync] insert {table} id={remote_key} failed: {exc}",
                        file=sys.stderr,
                    )
                failed += 1

        # Commit map deltas into state before second-pass ref rewrite.
        for rid, lid in deltas.items():
            _set_map(state, table, rid, lid)

        # Second pass: rewrite reference columns on rows we just touched /
        # that exist under mapped local ids, now that the full batch map is known.
        combined = _combined_id_map(state, {})
        if table in _REF_COLUMNS and deltas:
            for rid, lid in deltas.items():
                # Find the remote payload that produced this mapping (best effort).
                remote_row = next(
                    (r for r in rows if _pk_key(table, r, tables) == rid), None
                )
                if remote_row is None:
                    continue
                try:
                    with conn.transaction():
                        remapped = _remap_refs(remote_row, table, combined)
                        if cfg["id_type"] == "composite":
                            parts = str(lid).split(":")
                            pk_vals = {c: parts[i] for i, c in enumerate(cfg["pk"])}
                            # Also remap the PK itself for join tables.
                            for c in cfg["pk"]:
                                for col, target in _REF_COLUMNS.get(table, []):
                                    if col == c:
                                        mapped = (combined.get(target) or {}).get(
                                            str(remote_row[c])
                                        )
                                        if mapped is not None:
                                            pk_vals[c] = mapped
                        else:
                            pk_vals = {cfg["pk"][0]: lid}
                        # Only rewrite ref columns.
                        ref_only = {
                            col: remapped[col]
                            for col, _ in _REF_COLUMNS[table]
                            if col in remapped
                        }
                        if ref_only:
                            _update_row(
                                cur, table, pk_vals, {**pk_vals, **ref_only}, tables
                            )
                except Exception as exc:
                    print(
                        f"[state_sync] ref-rewrite {table} id={rid} failed: {exc}",
                        file=sys.stderr,
                    )

    return {"applied": applied, "skipped": skipped, "failed": failed, "map_deltas": deltas}


def apply_push(
    conn,
    push: dict[str, list[dict]],
    state: dict,
    *,
    tables: dict | None = None,
) -> dict[str, int]:
    """Apply a multi-table push in dependency order, one transaction.

    Uses ``conn.transaction()`` so any unexpected exception rolls the whole
    push back cleanly. Per-row savepoints inside ``apply_rows`` keep a single
    conflicting row from aborting that outer transaction.

    apply_push commits the applied rows; callers must not assume an outer
    transaction is preserved. An explicit ``conn.commit()`` after the
    transaction block is required: if a SELECT already opened an implicit
    transaction on ``conn``, ``conn.transaction()`` is only a SAVEPOINT and
    releasing it does not persist — closing without commit would roll back
    every applied row (silent data loss on the client pull path).

    Returns ``{table: {"applied": N, "skipped": N, "failed": N}}`` — the
    first two counts matter to a caller deciding whether to advance a sync
    watermark: "applied" is a real write, "skipped" is a legitimate no-op
    (content already present, matched by id/fingerprint, map recorded) — NOT
    a failure. "failed" (from apply_rows — see its own docstring) is the
    only real failure count; a row here recorded no map entry at all.
    Collapsing "skipped" and "failed" together (an earlier version of this
    function did, by folding both into apply_rows' old two-counter shape)
    made a genuinely failed row look processed and let the watermark gate
    in ``run_sync`` refuse to ever advance, causing every sync to
    full-resend forever.
    """
    tables = tables or _active_tables()
    counts: dict[str, dict[str, int]] = {}
    order = [t for t in _APPLY_ORDER if t in tables] + [
        t for t in tables if t not in _APPLY_ORDER
    ]
    try:
        with conn.transaction():
            for table in order:
                rows = push.get(table) or []
                if not rows:
                    continue
                result = apply_rows(conn, table, rows, state, tables=tables)
                counts[table] = {
                    "applied": result["applied"],
                    "skipped": result["skipped"],
                    "failed": result.get("failed", 0),
                }
        # Persist even when the with-block was a savepoint over an already-open
        # implicit transaction (harmless no-op if it was a real transaction).
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return counts


# ---------------------------------------------------------------------------
# Fetch changed rows (push / pull selection)
# ---------------------------------------------------------------------------


def _effective_ts_sql(table: str, tables: dict | None = None) -> str:
    cfg = (tables or _active_tables())[table]
    ts_col = cfg.get("ts")
    # COALESCE(ts_col, created_at, epoch) — created_at may not exist (procedures).
    parts = []
    if ts_col:
        parts.append(ts_col)
    # Check whether created_at is a real column for this table via config knowledge.
    if table != "procedures" and table not in {
        "entity_aliases",
        "episode_entities",
        "memory_entities",
        "memory_state",
    }:
        if ts_col != "created_at":
            parts.append("created_at")
    elif table in {"entity_aliases", "episode_entities", "memory_entities"}:
        pass
    expr = "COALESCE(" + ", ".join(parts + ["'epoch'::timestamptz"]) + ")"
    return expr


def fetch_changed_rows(
    conn,
    table: str,
    since: str | None,
    *,
    tables: dict | None = None,
    limit: int = _ROW_CAP,
) -> list[dict]:
    """Rows for one table: incremental since watermark, or ALL for reconcile."""
    tables = tables or _active_tables()
    if table not in tables:
        return []
    cfg = tables[table]
    with conn.cursor(row_factory=dict_row) as cur:
        if cfg["mode"] == "reconcile" or not cfg.get("ts"):
            cur.execute(f"SELECT * FROM {table} LIMIT %s", (limit,))
        else:
            eff = _effective_ts_sql(table, tables)
            if since:
                cur.execute(
                    f"SELECT * FROM {table} WHERE {eff} > %s::timestamptz "
                    f"ORDER BY {eff} ASC LIMIT %s",
                    (since, limit),
                )
            else:
                cur.execute(
                    f"SELECT * FROM {table} ORDER BY {eff} ASC LIMIT %s",
                    (limit,),
                )
        rows = [dict(r) for r in cur.fetchall()]
        if table == "lessons":
            # The shared-knowledge tier (global rows contributed by many
            # users on a production server) is not any one person's data and
            # must never be copied into an owner's local database by sync.
            rows = [r for r in rows if str(r.get("user_id") or "") != _GLOBAL_USER
                    and (r.get("scope") or "user") == "user"]
        if len(rows) >= limit:
            print(
                f"[state_sync] {table}: hit row cap ({limit}); remaining sync on next call",
                file=sys.stderr,
            )
    return [row_to_jsonable(r) for r in rows]


def table_max_ts(conn, table: str, tables: dict | None = None) -> str | None:
    tables = tables or _active_tables()
    if table not in tables:
        return None
    cfg = tables[table]
    if cfg["mode"] == "reconcile" or not cfg.get("ts"):
        return datetime.now(timezone.utc).isoformat()
    eff = _effective_ts_sql(table, tables)
    with conn.cursor() as cur:
        cur.execute(f"SELECT MAX({eff}) FROM {table}")
        val = cur.fetchone()[0]
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            val = val.replace(tzinfo=timezone.utc)
        return val.isoformat()
    return str(val)


def collect_push_payload(
    conn,
    state: dict,
    *,
    tables: dict | None = None,
) -> tuple[dict[str, list[dict]], dict[str, str | None]]:
    """Build push dict + per-table max effective_ts among rows sent."""
    tables = tables or _active_tables()
    pushed_wm = (state.get("watermarks") or {}).get("pushed") or {}
    payload: dict[str, list[dict]] = {}
    sent_max: dict[str, str | None] = {}
    for table in tables:
        since = pushed_wm.get(table)
        rows = fetch_changed_rows(conn, table, since, tables=tables)
        payload[table] = rows
        if rows:
            mx = max(effective_ts(r, table, tables) for r in rows)
            sent_max[table] = mx.isoformat()
        else:
            sent_max[table] = since
    return payload, sent_max


def collect_pull_payload(
    conn,
    received_watermarks: dict,
    *,
    tables: dict | None = None,
) -> tuple[dict[str, list[dict]], dict[str, str | None]]:
    tables = tables or _active_tables()
    pull: dict[str, list[dict]] = {}
    server_max: dict[str, str | None] = {}
    for table in tables:
        since = (received_watermarks or {}).get(table)
        pull[table] = fetch_changed_rows(conn, table, since, tables=tables)
        server_max[table] = table_max_ts(conn, table, tables=tables)
    return pull, server_max


# ---------------------------------------------------------------------------
# Server-side handler (stateless across calls; uses server's own state file)
# ---------------------------------------------------------------------------


def handle_sync_request(
    body: dict,
    *,
    is_idle: bool,
    state_file: Path | None = None,
    conn=None,
) -> tuple[int, dict]:
    """Process one POST /sync body. Returns (http_status, response_dict).

    Idle gate must already be decided by the caller (``deploy_queue.is_idle()``);
    pass the result as ``is_idle``. Returns 409 when busy.
    """
    if not is_idle:
        return 409, {"error": "busy"}

    tables = _active_tables()
    client_state = body.get("state") or {}
    client_received = client_state.get("received") or {}
    push = body.get("push") or {}

    own_conn = conn is None
    if own_conn:
        conn = _connect()
    if conn is None:
        return 503, {"error": "database unavailable"}

    try:
        server_state = load_state(state_file)
        applied = apply_push(conn, push, server_state, tables=tables)
        save_state(server_state, state_file)

        pull, server_max_ts = collect_pull_payload(
            conn, client_received, tables=tables
        )
        # Refresh map after apply for the response.
        server_state = load_state(state_file)
        return 200, {
            "ok": True,
            "applied": applied,
            "pull": pull,
            "server_max_ts": server_max_ts,
            "server_state": {"map": server_state.get("map") or {}},
            "excluded": sorted(_EXCLUDED_DEFAULT - set(tables)),
        }
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[state_sync] handle_sync_request failed: {exc}", file=sys.stderr)
        return 500, {"error": str(exc)}
    finally:
        if own_conn:
            try:
                conn.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Client runner
# ---------------------------------------------------------------------------


class SyncBusy(RuntimeError):
    """Server returned 409 — sync deferred."""


def _sync_enabled() -> bool:
    return os.environ.get("AANYA_SYNC", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _can_reach_server() -> bool:
    return bool(
        os.environ.get("AANYA_SERVER_URL", "").strip()
        and os.environ.get("AANYA_API_TOKEN", "").strip()
    )


def run_sync(
    direction: str = "full",
    *,
    state_file: Path | None = None,
    conn=None,
) -> dict:
    """Push and/or pull via one POST /sync.

    ``direction``: ``full`` | ``pull`` | ``push``.
    Uses a process-wide lock — returns early (no-op) if another sync is mid-flight.
    """
    if not _sync_lock.acquire(blocking=False):
        return {"ok": False, "deferred": True, "reason": "sync already in progress"}

    try:
        from .remote_client import (
            RemoteAskError,
            _auth_headers,
            _server_url,
            _tls_verify,
        )
        import requests

        direction = (direction or "full").strip().lower()
        if direction not in {"full", "pull", "push"}:
            raise ValueError(f"unknown sync direction: {direction}")

        tables = _active_tables()
        state = load_state(state_file)
        own_conn = conn is None
        if own_conn:
            conn = _connect()
        if conn is None:
            raise RuntimeError("database unavailable (DATABASE_URL)")

        try:
            if direction in {"full", "push"}:
                push, sent_max = collect_push_payload(conn, state, tables=tables)
            else:
                push, sent_max = {}, {}

            body = {
                "state": {
                    "received": (state.get("watermarks") or {}).get("received") or {},
                    "map": state.get("map") or {},
                },
                "push": push if direction in {"full", "push"} else {},
            }

            url = f"{_server_url()}/sync"
            try:
                resp = requests.post(
                    url,
                    json=body,
                    headers=_auth_headers(),
                    timeout=_SYNC_TIMEOUT,
                    verify=_tls_verify(),
                )
            except requests.RequestException as exc:
                raise RemoteAskError(f"sync request failed: {exc}") from exc

            if resp.status_code == 409:
                raise SyncBusy("server busy; sync deferred")
            if resp.status_code >= 400:
                detail = ""
                try:
                    detail = str(resp.json())
                except Exception:
                    detail = (resp.text or "")[:300]
                raise RemoteAskError(f"sync failed ({resp.status_code}): {detail}")

            data = resp.json()
            if not isinstance(data, dict) or not data.get("ok"):
                raise RemoteAskError(f"sync response not ok: {data!r}")

            # Advance pushed watermarks after a successful round trip — but only
            # for a table where the server actually PROCESSED every row we
            # sent (applied as a real write, OR legitimately skipped because
            # the content already matched — see apply_push's docstring for
            # why "skipped" must count too). A 200/ok response only means the
            # HTTP round trip succeeded; apply_push swallows per-row failures
            # (FK violations, a stale server schema missing a column, etc.)
            # via per-row savepoints and still returns 200. Advancing on "ok"
            # alone would push the watermark past rows that never actually
            # landed, permanently skipping them on every future sync (this
            # caused a real incident: a stale server schema missing
            # exchanges.trace made every exchange insert fail, and the
            # watermark still advanced past all of them).
            if direction in {"full", "push"}:
                applied_counts = data.get("applied") or {}
                pushed = state.setdefault("watermarks", {}).setdefault("pushed", {})
                for table, mx in sent_max.items():
                    if not mx:
                        continue
                    sent_count = len(push.get(table) or [])
                    counts = applied_counts.get(table) or {}
                    processed = counts.get("applied", 0) + counts.get("skipped", 0)
                    if sent_count and processed < sent_count:
                        print(
                            f"[state_sync] {table}: server processed {processed}/"
                            f"{sent_count} rows — not advancing watermark, will retry",
                            file=sys.stderr,
                        )
                        continue
                    pushed[table] = mx

            applied_pull: dict[str, int] = {}
            if direction in {"full", "pull"}:
                # Bootstrap: merge server's map (mac_id→server_id inverted to
                # server_id→local for rows we're about to apply). The server's
                # map is other(Mac)→server; our map is other(server)→local.
                # For a Mac client applying server rows, remote ids ARE the
                # server ids. Include server map so a fresh client bootstraps:
                # if server says mac_id→server_id and we are that mac, we already
                # know our local ids; invert where the mac_id matches a local id.
                server_map = (data.get("server_state") or {}).get("map") or {}
                for table, m in server_map.items():
                    if not isinstance(m, dict):
                        continue
                    # Invert: server_id → mac_id, then if mac_id is our local
                    # id (common after a prior push), record server→local.
                    for mac_id, server_id in m.items():
                        _set_map(state, table, str(server_id), str(mac_id))

                pull = data.get("pull") or {}
                applied_pull = apply_push(conn, pull, state, tables=tables)

                # Mirror of the push-side gate above: only advance a table's
                # received watermark once every pulled row was genuinely
                # applied or legitimately skipped locally — never just
                # because the HTTP round trip succeeded.
                received = state.setdefault("watermarks", {}).setdefault("received", {})
                for table, mx in (data.get("server_max_ts") or {}).items():
                    if not mx:
                        continue
                    pulled_count = len(pull.get(table) or [])
                    counts = applied_pull.get(table) or {}
                    processed = counts.get("applied", 0) + counts.get("skipped", 0)
                    if pulled_count and processed < pulled_count:
                        print(
                            f"[state_sync] {table}: locally processed {processed}/"
                            f"{pulled_count} pulled rows — not advancing watermark, will retry",
                            file=sys.stderr,
                        )
                        continue
                    received[table] = mx

            state["last_sync"] = datetime.now(timezone.utc).isoformat()
            save_state(state, state_file)

            summary = {
                "ok": True,
                "direction": direction,
                "pushed": {t: len(push.get(t) or []) for t in push},
                "server_applied": data.get("applied") or {},
                "pulled": applied_pull,
            }
            return summary
        except Exception:
            # Never leave an aborted transaction on a reused/pooled connection.
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            if own_conn:
                try:
                    conn.close()
                except Exception:
                    pass
    finally:
        _sync_lock.release()


def maybe_sync(direction: str = "full") -> None:
    """Best-effort sync for auto hooks — NEVER raises into the caller."""
    if not _sync_enabled() or not _can_reach_server():
        return
    try:
        summary = run_sync(direction)
        if summary.get("deferred"):
            return
        pushed = sum(summary.get("pushed", {}).values())
        pulled = sum(summary.get("pulled", {}).values())
        print(
            f"[state_sync] {direction}: pushed={pushed} pulled_applied={pulled}",
            file=sys.stderr,
        )
    except SyncBusy:
        print("[state_sync] server busy; sync deferred", file=sys.stderr)
    except Exception as exc:
        print(f"[state_sync] {direction} failed: {exc}", file=sys.stderr)


def maybe_sync_background(direction: str = "push") -> None:
    """Fire-and-forget daemon sync (post-ask push)."""
    if not _sync_enabled() or not _can_reach_server():
        return

    def _run() -> None:
        maybe_sync(direction)

    threading.Thread(target=_run, name="aanya-state-sync", daemon=True).start()


def note_first_ask_pull() -> None:
    """Once per process: best-effort pull before the first remote ask."""
    global _first_ask_sync_done
    if _first_ask_sync_done:
        return
    _first_ask_sync_done = True
    maybe_sync("pull")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="aanya-admin sync",
        description="Bidirectional incremental sync of long-term Postgres state "
        "with aanya-server (never deletes).",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--full",
        action="store_const",
        dest="direction",
        const="full",
        help="push local changes then pull remote (default)",
    )
    group.add_argument(
        "--pull",
        action="store_const",
        dest="direction",
        const="pull",
        help="pull remote → local only",
    )
    group.add_argument(
        "--push",
        action="store_const",
        dest="direction",
        const="push",
        help="push local → remote only",
    )
    parser.set_defaults(direction="full")
    args = parser.parse_args(argv)

    try:
        summary = run_sync(args.direction)
    except SyncBusy:
        print("server busy; sync deferred", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)

    if summary.get("deferred"):
        print("sync already in progress; skipped")
        return

    print(f"sync {summary.get('direction')} ok")
    for table, counts in sorted((summary.get("server_applied") or {}).items()):
        applied = (counts or {}).get("applied", 0)
        skipped = (counts or {}).get("skipped", 0)
        if applied or skipped:
            suffix = f" (+{skipped} already in sync)" if skipped else ""
            print(f"  server applied {table}: {applied}{suffix}")
    for table, counts in sorted((summary.get("pulled") or {}).items()):
        applied = (counts or {}).get("applied", 0)
        skipped = (counts or {}).get("skipped", 0)
        if applied or skipped:
            suffix = f" (+{skipped} already in sync)" if skipped else ""
            print(f"  local applied {table}: {applied}{suffix}")
    pushed = summary.get("pushed") or {}
    for table, n in sorted(pushed.items()):
        if n:
            print(f"  sent {table}: {n}")


if __name__ == "__main__":
    main()
