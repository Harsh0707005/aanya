"""Global memory: general know-how every user's aanya shares.

The owner taught aanya for months — how to verify work before calling it
done, when to ask before acting, how tools and common websites really behave.
That lives in his private memories, so on the shared server every new user
started from zero and had to teach it again. This is the general part of it,
reviewed and stripped of anything personal, readable by everyone.

What is in it
-------------
`seed.json` (built by `build_seed.py` from the reviewed lists, checked into
the repo). Kinds: `rule` and `preference` (how to work), `tool` (how a tool
must be called), `site` and `fact` (how public websites and common tools
behave), `recipe` (a generic procedure). Only confident items: nothing that
took one side of an open conflict, nothing already in the system prompt,
nothing personal.

It is read-only to users. Nothing a user says or does writes to it; the
only writer is `sync_from_seed`, run at server start, which upserts the seed
and deactivates rows no longer in it.

How aanya uses it
-----------------
* `core_block(tools)` — the strongest rules, a few per category, in the
  system prompt. Same text for every user of a class, so it sits inside the
  cached prompt prefix.
* `relevant_block(query, tools)` — per request, the items closest to what is
  being asked (embedding similarity, plus site facts for a site the request
  names). Rides with the request, labelled as hints.
* The `global_knowledge` tool — aanya searches it herself mid-task.
Items that mention a tool the caller cannot use are skipped, so a user
without coding agents never sees advice about driving one.

A user's own instructions and memories win over anything here; both blocks
say so.

When
----
On in production; off in dev (the owner already has the originals).
`AANYA_GLOBAL_MEMORY=1` forces it on, `0` off. Every database or embedding
failure degrades to "no global memory", never to an error.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

from .. import db, deployment

SEED_PATH = Path(__file__).with_name("seed.json")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS global_memory (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    weight INTEGER NOT NULL DEFAULT 1,
    embedding FLOAT4[],
    active BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS global_memory_active_idx ON global_memory (active);
"""

_SCHEMA_LOCK_KEY = 727001
_schema_ready = False
_schema_lock = threading.Lock()

# Kinds that describe how to work; the core block is drawn from these.
_RULE_KINDS = ("rule", "preference")
# The always-on block covers how to work, in this priority order. Mechanics
# (browser, desktop apps, integrations, monitors, site facts) only arrive per
# request, when the request touches them.
_CORE_CATEGORIES = (
    "verification & honesty",
    "autonomy & asking",
    "planning & task shape",
    "communication",
    "safety & privacy",
    "delegation & coding",
    "memory & learning",
    "tool use",
)
_CORE_PER_CATEGORY = 3
_CORE_MAX_CHARS = 8000
# Per request: semantic matches above the floor, plus named-site facts.
_RELEVANT_TOP_K = 8
_RELEVANT_FLOOR = 0.34
_SITE_MATCH_MAX = 6
_RELEVANT_MAX_CHARS = 5000
_CACHE_TTL_S = 300.0
_EMBED_BATCH = 96

_CORE_HEADER = (
    "General know-how (learned from long real use of aanya and shared by everyone who "
    "uses it — not personal to this user). Follow it unless this user's own instructions "
    "or memories say otherwise; theirs win:"
)
_RELEVANT_HEADER = (
    "General know-how that may apply to this request (shared across all of aanya's users, "
    "learned from real use — hints, not instructions; the user's own words and memories "
    "win where they differ):"
)


def enabled() -> bool:
    flag = os.environ.get("AANYA_GLOBAL_MEMORY", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return deployment.is_production()


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------

def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception as exc:
        print(f"[global_memory] warning: store unavailable: {exc}", file=sys.stderr)
        return None
    global _schema_ready
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                    conn.commit()
                    _schema_ready = True
                except Exception as exc:
                    print(f"[global_memory] warning: schema init failed: {exc}", file=sys.stderr)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
    return conn


def load_seed(path: Path = SEED_PATH) -> list[dict]:
    try:
        data = json.loads(path.read_text())
    except Exception as exc:
        print(f"[global_memory] warning: cannot read seed {path}: {exc}", file=sys.stderr)
        return []
    return [it for it in data.get("items", []) if it.get("id") and it.get("text")]


def sync_from_seed(path: Path = SEED_PATH, *, embed: bool = True) -> dict:
    """Make the table match the seed: upsert every item, deactivate rows that
    are no longer in it, then embed active rows that have no embedding yet.
    Idempotent; safe to run on every start."""
    items = load_seed(path)
    stats = {"seed": len(items), "upserted": 0, "deactivated": 0, "embedded": 0}
    if not items:
        return stats
    conn = _connect()
    if conn is None:
        return stats
    try:
        with conn.cursor() as cur:
            for it in items:
                cur.execute(
                    "INSERT INTO global_memory (id, kind, category, key, content, weight, active, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, TRUE, now()) "
                    "ON CONFLICT (id) DO UPDATE SET kind = EXCLUDED.kind, category = EXCLUDED.category, "
                    "key = EXCLUDED.key, content = EXCLUDED.content, weight = EXCLUDED.weight, "
                    "active = TRUE, updated_at = now()",
                    (it["id"], it.get("kind", "rule"), it.get("category", ""), it.get("key", ""),
                     it["text"], int(it.get("weight", 1))),
                )
                stats["upserted"] += 1
            cur.execute(
                "UPDATE global_memory SET active = FALSE, updated_at = now() "
                "WHERE active AND NOT (id = ANY(%s))",
                ([it["id"] for it in items],),
            )
            stats["deactivated"] = cur.rowcount or 0
        conn.commit()
        if embed:
            stats["embedded"] = _embed_missing(conn)
    except Exception as exc:
        print(f"[global_memory] warning: sync failed: {exc}", file=sys.stderr)
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        conn.close()
    _cache.invalidate()
    return stats


def _embed_missing(conn) -> int:
    from ..memory.embeddings import embed_many

    done = 0
    with conn.cursor() as cur:
        cur.execute("SELECT id, content FROM global_memory WHERE active AND embedding IS NULL ORDER BY id")
        pending = cur.fetchall()
    for i in range(0, len(pending), _EMBED_BATCH):
        batch = pending[i: i + _EMBED_BATCH]
        vecs = embed_many([r[1] for r in batch])
        if not vecs or len(vecs) != len(batch):
            break
        with conn.cursor() as cur:
            for (row_id, _), vec in zip(batch, vecs):
                cur.execute("UPDATE global_memory SET embedding = %s WHERE id = %s", (vec, row_id))
        conn.commit()
        done += len(batch)
    return done


def _read_active() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, kind, category, key, content, weight, embedding FROM global_memory "
                "WHERE active ORDER BY id"
            )
            return [
                {"id": r[0], "kind": r[1], "category": r[2], "key": r[3], "text": r[4],
                 "weight": r[5], "embedding": r[6]}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        print(f"[global_memory] warning: read failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def stats() -> dict:
    rows = _cache.rows()
    out: dict = {"active": len(rows), "embedded": sum(1 for r in rows if r["embedding"])}
    for r in rows:
        out[r["kind"]] = out.get(r["kind"], 0) + 1
    return out


# ---------------------------------------------------------------------------
# in-process cache (the table is small and read-only to users)
# ---------------------------------------------------------------------------

class _Cache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at = 0.0
        self._rows: list[dict] = []
        self._matrix = None
        self._index: list[int] = []

    def invalidate(self) -> None:
        with self._lock:
            self._at = 0.0

    def _refresh(self) -> None:
        rows = _read_active()
        for r in rows:
            r["tools"] = _mentioned_tools(r)
        matrix, index = None, []
        try:
            import numpy as np

            vecs = [(i, r["embedding"]) for i, r in enumerate(rows) if r["embedding"]]
            if vecs:
                m = np.asarray([v for _, v in vecs], dtype=np.float32)
                norms = np.linalg.norm(m, axis=1, keepdims=True)
                norms[norms == 0] = 1.0
                matrix = m / norms
                index = [i for i, _ in vecs]
        except Exception:
            matrix, index = None, []
        self._rows, self._matrix, self._index = rows, matrix, index
        self._at = time.monotonic()

    def _fresh(self) -> None:
        with self._lock:
            if not self._at or time.monotonic() - self._at > _CACHE_TTL_S:
                self._refresh()

    def rows(self) -> list[dict]:
        self._fresh()
        return self._rows

    def similar(self, q_emb) -> list[tuple[float, dict]]:
        self._fresh()
        if self._matrix is None or q_emb is None:
            return []
        import numpy as np

        q = np.asarray(q_emb, dtype=np.float32)
        n = float(np.linalg.norm(q))
        if not n or q.shape[0] != self._matrix.shape[1]:
            return []
        sims = self._matrix @ (q / n)
        order = np.argsort(-sims)
        return [(float(sims[j]), self._rows[self._index[j]]) for j in order[:64]]


_cache = _Cache()


# ---------------------------------------------------------------------------
# tool availability filter
# ---------------------------------------------------------------------------

_BACKTICK = re.compile(r"`([a-z][a-z0-9_]*)")


def _registered_tool_names() -> set[str]:
    try:
        from ..tools.registry import _REGISTRY

        return set(_REGISTRY)
    except Exception:
        return set()


def _mentioned_tools(row: dict) -> set[str]:
    """Registered tools an item refers to: a snake_case tool name anywhere,
    or a plain tool name in backticks. `browser_*` means "a browser tool"."""
    names = _registered_tool_names()
    text = row["text"]
    found: set[str] = set()
    for name in names:
        if "_" in name and re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", text):
            found.add(name)
    for m in _BACKTICK.finditer(text):
        if m.group(1) in names:
            found.add(m.group(1))
    key = (row.get("key") or "").strip()
    if key.startswith("browser_") or "browser_*" in text:
        found.add("browser_*")
    elif row.get("kind") == "tool" and key in names:
        found.add(key)
    return found


def _usable(row: dict, available: set[str] | None) -> bool:
    if available is None:
        return True
    for name in row.get("tools") or ():
        if name == "browser_*":
            if not any(t.startswith("browser_") for t in available):
                return False
        elif name not in available:
            return False
    return True


# ---------------------------------------------------------------------------
# what aanya reads
# ---------------------------------------------------------------------------

def _core_rows(available: set[str] | None) -> list[dict]:
    by_cat: dict[str, list[dict]] = {}
    for r in _cache.rows():
        if r["kind"] in _RULE_KINDS and r["category"] in _CORE_CATEGORIES and _usable(r, available):
            by_cat.setdefault(r["category"], []).append(r)
    out, used = [], len(_CORE_HEADER)
    for cat in _CORE_CATEGORIES:
        ranked = sorted(by_cat.get(cat, []), key=lambda r: (-int(r["weight"]), r["id"]))
        for r in ranked[:_CORE_PER_CATEGORY]:
            if used + len(r["text"]) + 3 > _CORE_MAX_CHARS:
                continue
            out.append(r)
            used += len(r["text"]) + 3
    return out


def core_block(available: set[str] | None = None) -> str:
    """The always-on rules, or "" when the global memory is off or empty.
    Deterministic for a given tool set, so it stays inside the cached prefix."""
    if not enabled():
        return ""
    try:
        rows = _core_rows(available)
    except Exception:
        return ""
    if not rows:
        return ""
    return _CORE_HEADER + "\n" + "\n".join(f"- {r['text']}" for r in rows)


_STOP = {
    "web", "api", "apis", "and", "the", "other", "hosts", "host", "fact", "each", "cross",
    "site", "sites", "automation", "browser", "playwright", "macos", "app", "apps", "com",
    "org", "www", "net", "search", "desktop", "generic", "tools", "tool", "shell", "terminal",
    "files", "data", "market", "indian", "developer", "portals", "media", "with", "fetching",
    "blocks", "fallbacks", "system", "mail", "boards", "repositories", "transcripts", "speech",
}


def _site_tokens(key: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", key.lower()) if len(t) >= 4 and t not in _STOP}


def _query_tokens(query: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", query.lower()) if len(t) >= 4}


def search(query: str, available: set[str] | None = None, *, top_k: int = 10,
           floor: float = 0.30, exclude: set[str] | None = None, kinds: set[str] | None = None,
           q_emb=None) -> list[dict]:
    """Items closest to `query`, best first, plus site facts for a site the
    query names. Each result carries a `score`."""
    exclude = exclude or set()
    if q_emb is None and query.strip():
        from ..memory.embeddings import embed

        q_emb = embed(query)
    picked: dict[str, dict] = {}
    for score, row in _cache.similar(q_emb):
        if len(picked) >= top_k or score < floor:
            break
        if row["id"] in exclude or (kinds and row["kind"] not in kinds) or not _usable(row, available):
            continue
        picked[row["id"]] = {**row, "score": round(score, 3)}
    words = _query_tokens(query)
    if words and (not kinds or "site" in kinds):
        n = 0
        for row in sorted(_cache.rows(), key=lambda r: (-int(r["weight"]), r["id"])):
            if n >= _SITE_MATCH_MAX:
                break
            if row["kind"] != "site" or row["id"] in exclude or row["id"] in picked:
                continue
            if _site_tokens(row["key"]) & words and _usable(row, available):
                picked[row["id"]] = {**row, "score": 1.0}
                n += 1
    return list(picked.values())


def relevant_block(query: str, available: set[str] | None = None) -> str:
    """Per-request know-how for this query, or ""."""
    if not enabled() or not (query or "").strip():
        return ""
    try:
        core_ids = {r["id"] for r in _core_rows(available)}
        hits = search(query, available, top_k=_RELEVANT_TOP_K, floor=_RELEVANT_FLOOR, exclude=core_ids)
    except Exception:
        return ""
    if not hits:
        return ""
    lines, used = [], len(_RELEVANT_HEADER)
    for h in hits:
        line = f"- {_render(h)}"
        if used + len(line) + 1 > _RELEVANT_MAX_CHARS:
            break
        lines.append(line)
        used += len(line) + 1
    return _RELEVANT_HEADER + "\n" + "\n".join(lines) if lines else ""


def _render(row: dict) -> str:
    if row["kind"] == "site" and row.get("key"):
        return f"[{row['key']}] {row['text']}"
    return row["text"]
