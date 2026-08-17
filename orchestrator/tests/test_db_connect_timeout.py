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

# Every file in this project that calls psycopg.connect() directly (not via
# a shared pool — see the module docstring). Keep this list in sync with the
# codebase; a new DB module should be added here too.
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
]


def test_every_db_module_calls_connect_with_a_bounded_timeout():
    missing = []
    for rel in _DB_MODULES:
        text = (_REPO_ROOT / rel).read_text()
        calls = re.findall(r"psycopg\.connect\([^)]*\)", text)
        assert calls, f"{rel}: expected at least one psycopg.connect(...) call"
        for call in calls:
            if "connect_timeout" not in call:
                missing.append(f"{rel}: {call}")
    assert not missing, f"psycopg.connect() call(s) missing connect_timeout: {missing}"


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
