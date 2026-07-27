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

Postgres-backed like the schedules store (projects must survive restarts) and
best-effort like the rest of the DB layer: a missing/unreachable DB degrades to
empty/no-op rather than crashing.
"""

import os
import sys

try:
    import psycopg
except ImportError:
    psycopg = None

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


def _connect():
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
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_COLS} FROM projects ORDER BY lower(name)")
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
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO projects (name, path, aliases, default_branch, notes) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (lower(name)) DO UPDATE SET path = EXCLUDED.path, "
                "aliases = EXCLUDED.aliases, default_branch = EXCLUDED.default_branch, "
                "notes = COALESCE(EXCLUDED.notes, projects.notes) "
                "RETURNING id",
                (name, expanded, [a.strip() for a in (aliases or []) if a.strip()],
                 (default_branch or "").strip() or None, (notes or "").strip() or None),
            )
            pid = cur.fetchone()[0]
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
            cur.execute("DELETE FROM projects WHERE lower(name) = lower(%s)", ((name or "").strip(),))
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
