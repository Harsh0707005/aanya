"""Tests for the durable watcher store (orchestrator/watchers/store.py),
mirroring orchestrator/tests/test_tasks_store.py's DB-availability pattern.
"""

import os

import pytest

from orchestrator.watchers import store


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


@pytest.fixture
def created_ids():
    ids = []
    yield ids
    for wid in ids:
        store.delete_watcher(wid)


@requires_db
def test_create_get_list_roundtrip(created_ids):
    row = store.create_watcher("web_page", "test watcher", {"url": "https://example.com"}, "check it")
    assert row is not None
    created_ids.append(row["id"])
    assert row["status"] == "stopped"
    assert row["config"] == {"url": "https://example.com"}
    assert row["instructions"] == "check it"

    fetched = store.get_watcher(row["id"])
    assert fetched["name"] == "test watcher"

    all_rows = store.list_watchers()
    assert any(r["id"] == row["id"] for r in all_rows)


@requires_db
def test_update_status_and_list_running(created_ids):
    row = store.create_watcher("web_page", "status test", {"url": "https://example.com"})
    created_ids.append(row["id"])

    assert store.update_status(row["id"], "running") is True
    running = store.list_running()
    assert any(r["id"] == row["id"] for r in running)

    assert store.update_status(row["id"], "error", "boom") is True
    fetched = store.get_watcher(row["id"])
    assert fetched["status"] == "error"
    assert fetched["last_error"] == "boom"
    assert not any(r["id"] == row["id"] for r in store.list_running())


@requires_db
def test_touch_last_event_sets_timestamp(created_ids):
    row = store.create_watcher("web_page", "touch test", {"url": "https://example.com"})
    created_ids.append(row["id"])
    assert store.get_watcher(row["id"])["last_event_at"] is None
    store.touch_last_event(row["id"])
    assert store.get_watcher(row["id"])["last_event_at"] is not None


@requires_db
def test_log_event_and_recent_events(created_ids):
    row = store.create_watcher("web_page", "events test", {"url": "https://example.com"})
    created_ids.append(row["id"])

    store.log_event(row["id"], {"snippet": "one"})
    store.log_event(row["id"], {"snippet": "two"})

    events = store.recent_events(row["id"], limit=10)
    assert len(events) == 2
    # Newest first.
    assert events[0]["payload"]["snippet"] == "two"
    assert events[1]["payload"]["snippet"] == "one"


@requires_db
def test_delete_watcher_removes_it_and_cascades_events(created_ids):
    row = store.create_watcher("web_page", "delete test", {"url": "https://example.com"})
    store.log_event(row["id"], {"x": 1})
    assert store.delete_watcher(row["id"]) is True
    assert store.get_watcher(row["id"]) is None
    assert store.delete_watcher(row["id"]) is False  # already gone


def test_degrades_cleanly_without_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert store.create_watcher("web_page", "x", {}) is None
    assert store.get_watcher(1) is None
    assert store.list_watchers() == []
    assert store.list_running() == []
    assert store.update_status(1, "running") is False
    assert store.delete_watcher(1) is False
    assert store.recent_events(1) == []
    store.touch_last_event(1)  # must not raise
    store.log_event(1, {"a": 1})  # must not raise
