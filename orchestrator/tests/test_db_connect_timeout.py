"""Every module that opens its own ``psycopg.connect()`` (this project's
established pattern — a fresh connection per call, no shared pool; see
memory/store.py's own docstring on the deadlock incident this project already
fixed once) must bound how long a single connection attempt can block.

Without a timeout, a slow/overloaded/partitioned Postgres turns "open a
connection" into an indefinite hang on whichever request thread called it —
which is exactly what a sync FastAPI endpoint (GET /conversations, GET
/tasks, ...) does on every call, competing for the same limited worker
threadpool that /ask/stream also depends on (see test_activity_stream.py's
heartbeat tests). A bounded connect_timeout turns "hangs forever" into "fails
fast and degrades gracefully", which every one of these ``_connect()``
functions already does via its surrounding try/except.

Two layers: a structural grep (so a new DB module, or a regression in an
existing one, can't silently drop the timeout) and a functional test against
one representative module proving the kwarg actually reaches psycopg.connect.
"""

from __future__ import annotations

import re
from pathlib import Path

from orchestrator import conversations as conv

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Every file in this project that opens a database connection. They all go
# through orchestrator/db.py (dev: a plain psycopg.connect with
# connect_timeout; production: a pooled connection), so the bound lives in ONE
# place — see test_db_pool.py for the production half. Keep this list in sync
# with the codebase; a new DB module should be added here too.
_DB_MODULES = [
    "orchestrator/conversations.py",
    "orchestrator/projects.py",
    "orchestrator/logging_store.py",
    "orchestrator/state_sync.py",
    "orchestrator/schedules/store.py",
    "orchestrator/memory/store.py",
    "orchestrator/tasks/store.py",
    "orchestrator/tools/meetings.py",
    "orchestrator/workflows/store.py",
    "orchestrator/app_memory.py",
    "orchestrator/site_memory.py",
    "orchestrator/auth_store.py",
    "orchestrator/command_log.py",
    "orchestrator/pending_turns.py",
    "orchestrator/release_notices.py",
    "orchestrator/watchers/store.py",
    "orchestrator/image_harvest/store.py",
    "orchestrator/quota.py",
    "orchestrator/credentials.py",
]


def test_every_db_module_opens_connections_through_db_connect():
    """No module may call psycopg.connect directly any more: a direct call
    bypasses the production pool (a connection storm at multi-user scale) AND
    is a place the connect bound could be silently dropped."""
    offenders = []
    for rel in _DB_MODULES:
        text = (_REPO_ROOT / rel).read_text()
        assert re.search(r"\bdb\.connect\(", text), f"{rel}: expected a db.connect(...) call"
        if re.search(r"\bpsycopg\.connect\(", text):
            offenders.append(rel)
    assert not offenders, f"direct psycopg.connect() bypasses orchestrator/db.py: {offenders}"


def test_db_connect_passes_a_bounded_timeout_by_default(monkeypatch):
    import orchestrator.db as db

    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    calls = []
    monkeypatch.setattr(db.psycopg, "connect", lambda dsn, **kw: calls.append(kw) or object())
    db.connect("postgresql://example.invalid/db")
    assert calls and calls[0].get("connect_timeout") == 5


def test_conversations_connect_passes_bounded_timeout_to_psycopg(monkeypatch):
    """Functional check on one representative module: the kwarg genuinely
    reaches psycopg.connect(), not just present as text somewhere nearby."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/db")
    calls: list[dict] = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **kw):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            pass

        def close(self):
            pass

    def fake_connect(dsn, **kwargs):
        calls.append(kwargs)
        return FakeConn()

    monkeypatch.setattr(conv.psycopg, "connect", fake_connect)
    # Force the schema-ensure path to actually run through our fake connect
    # regardless of whether an earlier test in this process already set it.
    monkeypatch.setattr(conv, "_schema_ready", False)

    conn = conv._connect()

    assert conn is not None
    assert calls, "psycopg.connect was never called"
    assert calls[0].get("connect_timeout") == 5
