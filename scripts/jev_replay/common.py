"""Shared plumbing for the Jev replay harness.

Read-only against the live Postgres database (`DATABASE_URL` from the
repo-root `.env`) — no decision module in this package ever writes to an
orchestrator table. Evidence (raw JSONL rows + summaries) is written under
/tmp/jev_replay_evidence/, never into the repo, so real conversation content
never gets committed.
"""

from __future__ import annotations

import csv
import json
import os
import time
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = Path("/tmp/jev_replay_evidence")

_env_loaded = False


def ensure_env_loaded() -> None:
    global _env_loaded
    if not _env_loaded:
        load_dotenv(REPO_ROOT / ".env")
        _env_loaded = True


@contextmanager
def db_connection():
    """A short-lived psycopg connection to DATABASE_URL, closed on exit —
    same connect_timeout=5 convention memory/store.py already uses."""
    ensure_env_loaded()
    import psycopg

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set (check the repo-root .env)")
    conn = psycopg.connect(dsn, connect_timeout=5)
    try:
        yield conn
    finally:
        conn.close()


def rows_as_dicts(cur) -> list[dict]:
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def evidence_dir_for(decision: str) -> Path:
    d = EVIDENCE_DIR / decision
    d.mkdir(parents=True, exist_ok=True)
    return d


def _jsonable(value):
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    return str(value)


class JsonlWriter:
    """Append-only JSONL writer for raw per-case evidence rows."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = open(path, "w", encoding="utf-8")

    def write(self, row: dict) -> None:
        self._fh.write(json.dumps(row, default=_jsonable) + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("")
        return
    fieldnames = list(rows[0].keys())
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


def write_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, indent=2, default=_jsonable))


class Timer:
    """`with Timer() as t: ...` then `t.seconds`."""

    def __enter__(self):
        self._start = time.monotonic()
        self.seconds = 0.0
        return self

    def __exit__(self, *exc):
        self.seconds = time.monotonic() - self._start
        return False


def clip(text: str | None, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "\n...[truncated]"


def pct(n: int, d: int) -> str:
    if d == 0:
        return "n/a (0 cases)"
    return f"{100.0 * n / d:.1f}% ({n}/{d})"


def mean(values: list[float]) -> float:
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else 0.0


def retry_once(fn, *args, **kwargs):
    """Call fn(*args, **kwargs); on exception, retry exactly once; on a
    second failure, re-raise. Matches the brief's "retry once, then move on"
    measurement discipline — callers wrap this in their own try/except to
    turn a persistent failure into a skipped/recorded-as-unavailable case."""
    try:
        return fn(*args, **kwargs)
    except Exception:
        return fn(*args, **kwargs)
