"""GET /monitors/runs: monitor runs happening now (and just finished), shown
pinned and view-only in the desktop sidebar."""

import importlib
import time

import pytest
from fastapi.testclient import TestClient

from orchestrator.tasks.registry import TaskStatus

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv
    from orchestrator.tasks import runner as task_runner

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    saved = dict(task_runner._registry._tasks)
    task_runner._registry._tasks.clear()
    yield TestClient(srv.app), task_runner._registry
    task_runner._registry._tasks.clear()
    task_runner._registry._tasks.update(saved)


def test_lists_running_and_recent_monitor_runs_only(client):
    c, reg = client
    running = reg.create("Check new email from Ishita", "Check for new mail and summarise it\n\nPrecheck result (already fetched by x, new items):\nsecret raw output", source_kind="schedule")
    running.status = TaskStatus.RUNNING
    running.started_at = time.time()
    reg.add_activity(running.id, "note: Checking her inbox now.")
    recent = reg.create("Watch the pricing page", "Tell me what changed", source_kind="watcher")
    recent.status, recent.result, recent.finished_at = TaskStatus.DONE, "Prices dropped 10%.", time.time() - 60
    old = reg.create("Old run", "x", source_kind="schedule")
    old.status, old.finished_at = TaskStatus.DONE, time.time() - 3600
    chat = reg.create("A conversation task", "y")
    chat.status = TaskStatus.RUNNING

    r = c.get("/monitors/runs", headers=GOOD)
    assert r.status_code == 200
    runs = r.json()["runs"]
    assert [x["title"] for x in runs] == ["Check new email from Ishita", "Watch the pricing page"]
    first = runs[0]
    assert first["status"] == "running" and first["request"] == "Check for new mail and summarise it"
    assert any("Checking her inbox" in a["message"] for a in first["recent_activity"])
    assert runs[1]["result"] == "Prices dropped 10%." and runs[1]["source_kind"] == "watcher"


def test_needs_auth(client):
    c, _ = client
    assert c.get("/monitors/runs").status_code == 401


def test_runs_of_one_monitor_share_a_key(client):
    c, reg = client
    for _ in range(3):
        t = reg.create("P&L update", "Report P&L", source_kind="schedule")
        t.status, t.result, t.finished_at = TaskStatus.DONE, "ok", time.time() - 30
    other = reg.create("Watch the pricing page", "x", source_kind="watcher")
    other.status = TaskStatus.RUNNING
    runs = c.get("/monitors/runs", headers=GOOD).json()["runs"]
    keys = {r["monitor_key"] for r in runs}
    assert keys == {"schedule:P&L update", "watcher:Watch the pricing page"}


def test_thread_returns_saved_runs_oldest_first(client, monkeypatch):
    c, _ = client
    from datetime import datetime, timezone
    from orchestrator.tasks import store as task_store

    def rows(kind, title, limit=30):
        assert (kind, title) == ("schedule", "P&L update")
        mk = lambda i, at: {"id": i, "local_id": f"t{i}", "title": title, "status": "done",
                            "result": f"run {i}", "error": None,
                            "request": "Report P&L\n\nPrecheck result (x):\nraw",
                            "created_at": datetime.fromtimestamp(at, timezone.utc),
                            "started_at": None, "finished_at": None}
        return [mk(2, 2000), mk(1, 1000)]  # newest first, as the store returns

    monkeypatch.setattr(task_store, "monitor_runs", rows)
    r = c.get("/monitors/thread", params={"key": "schedule:P&L update"}, headers=GOOD)
    assert r.status_code == 200
    runs = r.json()["runs"]
    assert [x["id"] for x in runs] == ["t1", "t2"]
    assert runs[0]["request"] == "Report P&L" and runs[0]["created_at"] == 1000
    assert c.get("/monitors/thread", params={"key": "task:x"}, headers=GOOD).status_code == 400
    assert c.get("/monitors/thread", params={"key": "schedule:x"}).status_code == 401
