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
