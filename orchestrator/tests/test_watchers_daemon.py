"""Tests for the watcher daemon's HTTP surface (orchestrator/watchers/
daemon.py) via FastAPI's TestClient — no real network, no real Postgres.
The manager's store dependency is faked (see test_watchers_manager.py's
_FakeStore) so these exercise real routing/validation/error-mapping without
touching a database.
"""

import pytest
from fastapi.testclient import TestClient

from orchestrator.watchers import base, daemon
from orchestrator.watchers.manager import WatcherManager
from orchestrator.tests.test_watchers_manager import _FakeStore


@pytest.fixture
def client(monkeypatch):
    fake_store = _FakeStore()
    fresh_manager = WatcherManager()
    monkeypatch.setattr("orchestrator.watchers.manager.store", fake_store)
    monkeypatch.setattr("orchestrator.watchers.daemon.store", fake_store)
    monkeypatch.setattr("orchestrator.watchers.daemon.manager", lambda: fresh_manager)
    with TestClient(daemon.app) as c:
        yield c, fake_store, fresh_manager
    # Make sure no watcher thread from this test leaks into the next one.
    for w in fresh_manager.list():
        fresh_manager.stop(w["id"])


@pytest.fixture
def registered_type():
    @base.register_watcher_type("_test_daemon_type")
    class _T(base.BaseWatcher):
        config_schema = {"type": "object", "properties": {"needed": {}}, "required": ["needed"]}
        description = "a test type"

        def _run(self):
            self._stop_event.wait(5)

    yield "_test_daemon_type"
    base._TYPES.pop("_test_daemon_type", None)


def test_health_reports_ok_and_watcher_count(client):
    c, fake_store, _ = client
    fake_store.create_watcher("web_page", "one", {"url": "https://example.com"})
    r = c.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "watchers": 1}


def test_list_types_includes_registered_type(client, registered_type):
    c, _, _ = client
    r = c.get("/types")
    assert r.status_code == 200
    names = [t["name"] for t in r.json()["types"]]
    assert registered_type in names
    entry = next(t for t in r.json()["types"] if t["name"] == registered_type)
    assert entry["config_schema"]["required"] == ["needed"]


def test_create_watcher_success(client, registered_type):
    c, fake_store, _ = client
    r = c.post("/watchers", json={"type": registered_type, "name": "t1", "config": {"needed": 1}})
    assert r.status_code == 200
    body = r.json()["watcher"]
    assert body["name"] == "t1"
    assert body["status"] == "running"
    assert len(fake_store.rows) == 1


def test_create_watcher_unknown_type_is_400(client):
    c, _, _ = client
    r = c.post("/watchers", json={"type": "nope", "name": "t1", "config": {}})
    assert r.status_code == 400
    assert "unknown watcher type" in r.json()["detail"]


def test_create_watcher_missing_config_is_400(client, registered_type):
    c, _, _ = client
    r = c.post("/watchers", json={"type": registered_type, "name": "t1", "config": {}})
    assert r.status_code == 400
    assert "needed" in r.json()["detail"]


def test_get_start_stop_delete_lifecycle(client, registered_type):
    c, fake_store, mgr = client
    created = c.post("/watchers", json={"type": registered_type, "name": "life", "config": {"needed": 1}}).json()
    wid = created["watcher"]["id"]

    r = c.get(f"/watchers/{wid}")
    assert r.status_code == 200 and r.json()["alive"] is True

    r = c.post(f"/watchers/{wid}/stop")
    assert r.status_code == 200
    assert c.get(f"/watchers/{wid}").json()["alive"] is False

    r = c.post(f"/watchers/{wid}/start")
    assert r.status_code == 200
    assert c.get(f"/watchers/{wid}").json()["alive"] is True

    r = c.delete(f"/watchers/{wid}")
    assert r.status_code == 200
    assert c.get(f"/watchers/{wid}").status_code == 404


def test_get_unknown_watcher_is_404(client):
    c, _, _ = client
    assert c.get("/watchers/9999").status_code == 404


def test_start_unknown_watcher_is_404(client):
    c, _, _ = client
    assert c.post("/watchers/9999/start").status_code == 404


def test_list_watchers_returns_all(client, registered_type):
    c, _, _ = client
    c.post("/watchers", json={"type": registered_type, "name": "a", "config": {"needed": 1}})
    c.post("/watchers", json={"type": registered_type, "name": "b", "config": {"needed": 1}})
    r = c.get("/watchers")
    names = {w["name"] for w in r.json()["watchers"]}
    assert names == {"a", "b"}


def test_events_endpoint_returns_recent_events(client, registered_type):
    c, fake_store, _ = client
    created = c.post("/watchers", json={"type": registered_type, "name": "e", "config": {"needed": 1}}).json()
    wid = created["watcher"]["id"]
    fake_store.log_event(wid, {"n": 1})
    fake_store.log_event(wid, {"n": 2})
    r = c.get(f"/watchers/{wid}/events", params={"limit": 5})
    assert r.status_code == 200
    assert len(r.json()["events"]) == 2


def test_startup_resumes_previously_running_watchers(monkeypatch, registered_type):
    fake_store = _FakeStore()
    row = fake_store.create_watcher(registered_type, "resumed", {"needed": 1})
    fake_store.update_status(row["id"], "running")

    fresh_manager = WatcherManager()
    monkeypatch.setattr("orchestrator.watchers.manager.store", fake_store)
    monkeypatch.setattr("orchestrator.watchers.daemon.store", fake_store)
    monkeypatch.setattr("orchestrator.watchers.daemon.manager", lambda: fresh_manager)

    with TestClient(daemon.app) as c:
        r = c.get(f"/watchers/{row['id']}")
        assert r.json()["alive"] is True
    fresh_manager.stop(row["id"])
