"""memory_imports: one row per import, and memory_origins: which memory came
from which import (so the Memory screen can say "Imported from ChatGPT" and an
import can be undone).

Self-migrating and best-effort like every other store here: no database means
empty reads and no-op writes, never an exception. Rows are user-scoped.
The uploaded file lives on disk under import_dir(id) until the job succeeds.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import threading
from pathlib import Path

try:
    import psycopg
except Exception:  # pragma: no cover
    psycopg = None

from .. import db, user_scope

SOURCES = {"chatgpt": "ChatGPT", "claude": "Claude", "other": "another assistant"}
ACTIVE = ("waiting", "processing")
INTERRUPTED = "Interrupted. Try again."

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_imports (
    id SERIAL PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'other',
    label TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'file',
    filename TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'processing',
    stage TEXT NOT NULL DEFAULT '',
    parts_done INTEGER NOT NULL DEFAULT 0,
    parts_total INTEGER NOT NULL DEFAULT 0,
    conversations INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    found INTEGER NOT NULL DEFAULT 0,
    saved INTEGER NOT NULL DEFAULT 0,
    recent TEXT,
    error TEXT,
    task_id TEXT,
    worker_pid INTEGER,
    worker_host TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS memory_origins (
    memory_id INTEGER PRIMARY KEY,
    import_id INTEGER NOT NULL,
    origin TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS memory_origins_import ON memory_origins (import_id);
"""

_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001

_COLS = ("id", "source", "label", "kind", "filename", "status", "stage", "parts_done", "parts_total",
         "conversations", "skipped", "found", "saved", "recent", "error", "task_id",
         "worker_pid", "worker_host", "created_at", "updated_at", "finished_at")
_UPDATABLE = {"status", "stage", "parts_done", "parts_total", "conversations", "skipped", "found",
              "saved", "recent", "error", "task_id", "filename", "kind", "label"}


def _warn(what: str, exc) -> None:
    print(f"[memory-import] warning: {what}: {exc}", file=sys.stderr)


def _host() -> str:
    try:
        return socket.gethostname()
    except Exception:
        return ""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        return True


def is_orphaned(row: dict) -> bool:
    """A 'processing' row whose worker process is gone (the server restarted)."""
    if row.get("status") != "processing":
        return False
    pid, host = row.get("worker_pid"), row.get("worker_host")
    if not pid:
        return False
    if host and host != _host():
        return False
    return not _pid_alive(pid)


def data_root() -> Path:
    """Where import files live. A confined (production, non-owner) user's are in
    their own workspace; the owner's and dev's under ~/.aanya."""
    override = os.environ.get("AANYA_IMPORT_DIR")
    if override:
        return Path(override)
    from .. import user_workspace

    if user_workspace.confined():
        return user_workspace.root() / "imports"
    return Path.home() / ".aanya" / "memory_imports"


def import_dir(import_id: int) -> Path:
    return data_root() / str(int(import_id))


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception as exc:
        _warn("store unavailable", exc)
        return None
    global _schema_ready
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                        user_scope.add_user_id_column(cur, "memory_imports")
                    conn.commit()
                    _schema_ready = True
                except Exception as exc:
                    _warn("schema init failed", exc)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
    return conn


def _row(r) -> dict:
    d = dict(zip(_COLS, r))
    for k in ("created_at", "updated_at", "finished_at"):
        if d.get(k) is not None:
            d[k] = d[k].isoformat()
    try:
        d["recent"] = json.loads(d["recent"]) if d.get("recent") else []
    except ValueError:
        d["recent"] = []
    return d


def create(source: str, *, kind: str = "file", filename: str = "", label: str = "",
           status: str = "processing", stage: str = "queued") -> int | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO memory_imports (source, label, kind, filename, status, stage, user_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (source if source in SOURCES else "other", (label or "")[:60], kind, (filename or "")[:200],
                 status, stage, user_scope.stamp_user_id()),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
        return new_id
    except Exception as exc:
        _warn("create failed", exc)
        return None
    finally:
        conn.close()


def update(import_id: int, *, finished: bool = False, claim: bool = False, **fields) -> bool:
    sets = {k: v for k, v in fields.items() if k in _UPDATABLE}
    if "recent" in sets and not isinstance(sets["recent"], str):
        sets["recent"] = json.dumps(sets["recent"])
    cols = [f"{k} = %s" for k in sets]
    vals = list(sets.values())
    if claim:
        cols += ["worker_pid = %s", "worker_host = %s"]
        vals += [os.getpid(), _host()]
    if finished:
        cols.append("finished_at = now()")
    if not cols:
        return False
    conn = _connect()
    if conn is None:
        return False
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"UPDATE memory_imports SET {', '.join(cols)}, updated_at = now() "
                        f"WHERE id = %s AND {clause}", (*vals, int(import_id), *params))
            ok = cur.rowcount > 0
        conn.commit()
        return ok
    except Exception as exc:
        _warn("update failed", exc)
        return False
    finally:
        conn.close()


def get(import_id: int) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(_COLS)} FROM memory_imports WHERE id = %s AND {clause}",
                        (int(import_id), *params))
            r = cur.fetchone()
        return _row(r) if r else None
    except Exception as exc:
        _warn("get failed", exc)
        return None
    finally:
        conn.close()


def list_imports(limit: int = 30) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(_COLS)} FROM memory_imports WHERE {clause} "
                        "ORDER BY id DESC LIMIT %s", (*params, max(1, min(100, int(limit)))))
            rows = cur.fetchall()
        return [_row(r) for r in rows]
    except Exception as exc:
        _warn("list failed", exc)
        return []
    finally:
        conn.close()


def record_origin(memory_id: int, import_id: int, origin: str) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO memory_origins (memory_id, import_id, origin) VALUES (%s, %s, %s) "
                "ON CONFLICT (memory_id) DO UPDATE SET import_id = EXCLUDED.import_id, origin = EXCLUDED.origin",
                (int(memory_id), int(import_id), origin[:80]),
            )
        conn.commit()
    except Exception as exc:
        _warn("record_origin failed", exc)
    finally:
        conn.close()


def origins_for(memory_ids: list[int]) -> dict[int, str]:
    """{memory_id: "ChatGPT"} for the given memories that came from an import."""
    ids = [int(i) for i in memory_ids or []]
    if not ids:
        return {}
    conn = _connect()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT memory_id, origin FROM memory_origins WHERE memory_id = ANY(%s)", (ids,))
            return {int(r[0]): r[1] for r in cur.fetchall()}
    except Exception as exc:
        _warn("origins_for failed", exc)
        return {}
    finally:
        conn.close()


def memory_ids(import_id: int) -> list[int]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT memory_id FROM memory_origins WHERE import_id = %s", (int(import_id),))
            return [int(r[0]) for r in cur.fetchall()]
    except Exception as exc:
        _warn("memory_ids failed", exc)
        return []
    finally:
        conn.close()


def expire_now(memory_id: int) -> None:
    """Put an imported, time-sensitive, old memory straight under "Needs a
    look": true when it was said, quite possibly not now."""
    conn = _connect()
    if conn is None:
        return
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"UPDATE memories SET valid_until = now() WHERE id = %s AND {clause}",
                        (int(memory_id), *params))
        conn.commit()
    except Exception as exc:
        _warn("expire_now failed", exc)
    finally:
        conn.close()


def delete(import_id: int) -> bool:
    """Remove the import row, its origin rows and its files. The memories
    themselves are the caller's to remove first if it wants them gone."""
    conn = _connect()
    if conn is None:
        return False
    folder = import_dir(import_id)
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM memory_imports WHERE id = %s AND {clause}", (int(import_id), *params))
            ok = cur.rowcount > 0
            if ok:
                cur.execute("DELETE FROM memory_origins WHERE import_id = %s", (int(import_id),))
        conn.commit()
    except Exception as exc:
        _warn("delete failed", exc)
        return False
    finally:
        conn.close()
    if ok:
        shutil.rmtree(folder, ignore_errors=True)
    return ok
