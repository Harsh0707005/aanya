"""Durable project registry — multi-project awareness.

Maps a human project name ("cadsynq", "fleet line") to its location on disk
(plus aliases, default branch, notes), so a request like "make this change in
cadsynq and push it to main" resolves to the right workspace for
cursor_agent/claude_code without the user ever speaking a filesystem path.

Resolution is done by the model, not here: `prompt_block()` injects the whole
name→path list into every run's context, and the model matches the (possibly
voice-garbled) project reference in the request against it and passes the right
path as `workspace` — the same way it already writes the `workspace` argument
for cursor_agent. Aliases exist precisely to give the model spoken-variant
anchors to match against. This module is just durable storage + the prompt view.

Locating a project on disk the first time is handled by `find_on_disk()` — a
deterministic fuzzy search, NOT the model hand-writing `ls`/`find`. It's
case-insensitive and tolerant of spelling drift (a spoken "cadsync" finds a
folder actually named "Cadsynq"), and resolves a rough hint dir case-
insensitively too ("desktop/work" → "Desktop/Work"), so the model never has to
guess an exact path.

Postgres-backed like the schedules store (projects must survive restarts) and
best-effort like the rest of the DB layer: a missing/unreachable DB degrades to
empty/no-op rather than crashing.
"""

import difflib
import os
import re
import sys
import threading

try:
    import psycopg
except ImportError:
    psycopg = None

from . import db
from . import user_scope

_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    aliases TEXT[] NOT NULL DEFAULT '{}',
    default_branch TEXT,
    notes TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS projects_name_key ON projects (lower(name));
"""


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
            from . import deployment

            # In production the global UNIQUE(lower(name)) is replaced by a
            # per-user one (two users may each have a project called "app");
            # re-running the global statement on every start would undo that.
            cur.execute(_SCHEMA if not deployment.is_production() else _SCHEMA.replace(
                "CREATE UNIQUE INDEX IF NOT EXISTS projects_name_key ON projects (lower(name));", ""))
            # Per-user scoping foundation — see user_scope.py. Purely
            # additive; every pre-existing row stays NULL (never migrated).
            user_scope.add_user_id_column(cur, "projects")
            if deployment.is_production():
                cur.execute("DROP INDEX IF EXISTS projects_name_key")
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS projects_uniq_user_idx ON projects "
                    "(lower(name), (COALESCE(user_id, '00000000-0000-0000-0000-000000000001'::uuid)))"
                )
        conn.commit()
        _schema_ready = True


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        _ensure_schema(conn)
        return conn
    except Exception as exc:
        print(f"[projects] warning: store unavailable: {exc}", file=sys.stderr)
        return None


def _row_to_project(r) -> dict:
    return {
        "id": r[0], "name": r[1], "path": r[2], "aliases": list(r[3] or []),
        "default_branch": r[4], "notes": r[5],
    }


_COLS = "id, name, path, aliases, default_branch, notes"


def all_projects() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLS} FROM projects WHERE {scope_sql} ORDER BY lower(name)",
                scope_params,
            )
            return [_row_to_project(r) for r in cur.fetchall()]
    except Exception as exc:
        print(f"[projects] warning: list failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def add(name: str, path: str, aliases: list[str] | None = None,
        default_branch: str | None = None, notes: str | None = None) -> tuple[int | None, str | None]:
    """Register a project. Returns (id, None) or (None, error). The path must
    exist and be a directory — a registry entry pointing nowhere is worse than
    none, since every later request would silently target a bogus workspace."""
    name = (name or "").strip()
    if not name:
        return None, "error: project name is required"
    expanded = os.path.expanduser(os.path.expandvars((path or "").strip()))
    if not expanded or not os.path.isdir(expanded):
        return None, f"error: no such directory: {path}"
    expanded = os.path.realpath(expanded)
    conn = _connect()
    if conn is None:
        return None, "error: project store unavailable (database not reachable)"
    try:
        alias_list = [a.strip() for a in (aliases or []) if a.strip()]
        branch = (default_branch or "").strip() or None
        note = (notes or "").strip() or None
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            # Per user. The old `ON CONFLICT (lower(name)) DO UPDATE` was a
            # global upsert: one user registering "app" OVERWROTE another
            # user's project path/aliases (and got that user's id back).
            cur.execute(
                "UPDATE projects SET path = %s, aliases = %s, default_branch = %s, "
                f"notes = COALESCE(%s, notes) WHERE lower(name) = lower(%s) AND {scope_sql} RETURNING id",
                (expanded, alias_list, branch, note, name, *scope_params),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO projects (name, path, aliases, default_branch, notes, user_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (name, expanded, alias_list, branch, note, user_scope.stamp_user_id()),
                )
                row = cur.fetchone()
            pid = row[0]
        conn.commit()
        return pid, None
    except Exception as exc:
        return None, f"error: failed to register project: {exc}"
    finally:
        conn.close()


def remove(name: str) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"DELETE FROM projects WHERE lower(name) = lower(%s) AND {scope_sql}",
                        ((name or "").strip(), *scope_params))
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        return False
    finally:
        conn.close()


def prompt_block() -> str:
    """Compact 'Known projects' block for the system prompt, '' if none — so
    the model resolves a project name to a workspace with zero tool calls."""
    projects = all_projects()
    if not projects:
        return ""
    lines = []
    for p in projects:
        extra = []
        if p["aliases"]:
            extra.append(f"aka: {', '.join(p['aliases'])}")
        if p["default_branch"]:
            extra.append(f"default branch: {p['default_branch']}")
        if p["notes"]:
            extra.append(p["notes"])
        suffix = f" ({'; '.join(extra)})" if extra else ""
        lines.append(f"- {p['name']} → {p['path']}{suffix}")
    return "\n".join(lines)


# ---------------- fuzzy on-disk locator ----------------

# Where projects usually live. Deliberately NOT bare "~" — walking the whole
# home dir is slow and noisy; these targeted roots (each expanded + kept only
# if it exists) cover the real cases and stay fast. If a project is somewhere
# unusual, the caller passes hint_dir.
_SEARCH_ROOTS = [
    "~/Desktop", "~/Documents", "~/Projects", "~/projects", "~/Work", "~/work",
    "~/code", "~/Code", "~/dev", "~/Developer", "~/src", "~/repos", "~/git",
]
# Dirs never worth descending into — heavy, and never a user's project root.
_SKIP_DIRS = {
    "node_modules", "Library", ".Trash", "venv", ".venv", "env", "__pycache__",
    "site-packages", ".cache", "dist", "build", ".next", "target", "vendor",
    "Pods", ".gradle", ".idea", "DerivedData", "Photos Library.photoslibrary",
}
_MAX_DEPTH = 4          # how deep under a root to look
_MAX_SCAN = 40000       # hard cap on dirs scanned, so a huge tree can't hang
_MATCH_THRESHOLD = 0.62  # min fuzzy score for a directory name to be a candidate


def _norm(text: str) -> str:
    """Fold case/spaces/punctuation so 'Fleet Line' == 'fleetline' and
    'Bio Synq' == 'cadsynq'."""
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _truecase(path: str) -> str:
    """Rewrite an existing absolute path with each segment's real on-disk
    casing (macOS's FS is case-insensitive but case-preserving, so an entry
    that resolves may still be stored mis-cased). Returns the input unchanged
    if a segment can't be listed."""
    parts = [s for s in path.split(os.sep) if s]
    cur = os.sep
    for seg in parts:
        try:
            entries = os.listdir(cur)
        except OSError:
            return path
        match = [e for e in entries if e == seg] or [e for e in entries if e.lower() == seg.lower()]
        if not match:
            return path
        cur = os.path.join(cur, match[0])
    return cur


def _resolve_ci(path: str) -> str | None:
    """Resolve a rough hint dir to a real, true-cased absolute path — so
    '~/Desktop/work' or a bare 'desktop/work' finds the real '~/Desktop/Work'.
    Returns None if no case-insensitive match exists at some segment."""
    raw = (path or "").strip()
    if not raw:
        return None
    p = os.path.expanduser(os.path.expandvars(raw))
    # A bare relative hint ("desktop/work", "Work") means "under home", not the
    # process's cwd — that's what the user intends when they gesture at a folder.
    if not os.path.isabs(p):
        p = os.path.join(os.path.expanduser("~"), p)
    # The macOS FS resolves it case-insensitively; return it true-cased.
    if os.path.isdir(p):
        return _truecase(p)
    # Otherwise resolve each segment case-insensitively (real case via listdir).
    parts = [s for s in p.split(os.sep) if s]
    cur = os.sep
    for seg in parts:
        try:
            entries = os.listdir(cur)
        except OSError:
            return None
        match = [e for e in entries if e == seg] or [e for e in entries if e.lower() == seg.lower()]
        if not match:
            return None
        cur = os.path.join(cur, match[0])
    return cur if os.path.isdir(cur) else None


def _score(q: str, cand: str) -> float:
    if not cand:
        return 0.0
    if q == cand:
        return 1.0
    ratio = difflib.SequenceMatcher(None, q, cand).ratio()
    # Boost only when the candidate CONTAINS the whole query and the query is
    # itself distinctive (>=4 chars) — e.g. query "cadsynq" inside a dir
    # "cadsynq-backend". The reverse (a short candidate that happens to sit
    # inside a longer query, e.g. "ios" within "cadsync") is NOT a real match
    # and must not be boosted, so it's deliberately excluded.
    if len(q) >= 4 and q in cand:
        ratio = max(ratio, 0.9)
    return ratio


def _dedupe_roots(roots: list[str]) -> list[str]:
    """Drop any root nested under another, so we never walk the same tree twice."""
    roots = sorted(set(roots), key=len)
    kept: list[str] = []
    for r in roots:
        if not any(r == k or r.startswith(k + os.sep) for k in kept):
            kept.append(r)
    return kept


def find_on_disk(name: str, hint_dir: str | None = None, limit: int = 8) -> list[dict]:
    """Locate directories on disk whose name fuzzy-matches `name` — the robust
    replacement for the model hand-writing ls/find. Case-insensitive and
    tolerant of spelling drift. If `hint_dir` is given (even roughly cased), the
    search is rooted there (case-insensitively resolved); otherwise it scans the
    usual project locations. Returns candidates [{path, score, name}] best-first."""
    q = _norm(name)
    if not q:
        return []

    roots: list[str] = []
    if hint_dir:
        r = _resolve_ci(hint_dir)
        if r:
            roots.append(r)
    if not roots:
        for r in _SEARCH_ROOTS:
            rp = os.path.expanduser(r)
            if os.path.isdir(rp):
                roots.append(os.path.realpath(rp))
    roots = _dedupe_roots(roots)

    best: dict[str, float] = {}
    scanned = 0
    for root in roots:
        for dirpath, dirnames, _files in os.walk(root):
            scanned += len(dirnames)
            if scanned > _MAX_SCAN:
                break
            depth = dirpath[len(root):].count(os.sep)
            # Prune heavy/hidden dirs and stop descending past the depth cap.
            dirnames[:] = [
                d for d in dirnames
                if d not in _SKIP_DIRS and not d.startswith(".")
            ]
            if depth >= _MAX_DEPTH:
                dirnames[:] = []
            for d in dirnames:
                score = _score(q, _norm(d))
                if score >= _MATCH_THRESHOLD:
                    rp = os.path.realpath(os.path.join(dirpath, d))
                    if rp not in best or score > best[rp]:
                        best[rp] = score
        if scanned > _MAX_SCAN:
            break

    ranked = sorted(best.items(), key=lambda kv: kv[1], reverse=True)
    return [
        {"path": p, "score": round(s, 3), "name": os.path.basename(p)}
        for p, s in ranked[:limit]
    ]
