"""Mutation routes for monitors: watcher start/stop/remove, schedule
enable/disable/cancel, and create-from-prompt.

The stores and the watcher daemon are faked. What is under test is the HTTP
contract (auth, 404, degraded-not-500, and that the returned monitor object
is the same shape GET already uses). Live proof against Postgres and the
daemon is a separate run, not this file.
"""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}

WATCHER_KEYS = {
    "id", "name", "type", "status", "created_at", "last_event_at",
    "last_error", "event_count", "last_summary",
}
SCHEDULE_KEYS = {
    "id", "kind", "name", "type", "cadence", "status", "created_at",
    "next_run_at", "last_run_at", "run_count", "last_summary",
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    monkeypatch.setattr(srv, "_watcher_daemon_alive", lambda: True)
    yield TestClient(srv.app), srv


def _watcher_detail(*, found=True, ok=True, error=None, status="running"):
    if not ok:
        return {
            "ok": False, "error": error or "db down", "found": False,
            "watcher": None, "events": [], "event_count": 0,
        }
    if not found:
        return {
            "ok": True, "error": None, "found": False,
            "watcher": None, "events": [], "event_count": 0,
        }
    return {
        "ok": True,
        "error": None,
        "found": True,
        "watcher": {
            "id": 7,
            "type": "web_page",
            "name": "example watch",
            "status": status,
            "created_at": "2026-10-04T00:00:00+00:00",
            "last_event_at": None,
            "last_error": None,
        },
        "events": [],
        "event_count": 0,
    }


def _schedule_detail(*, found=True, ok=True, error=None, enabled=True):
    if not ok:
        return {
            "ok": False, "error": error or "db down", "found": False,
            "schedule": None, "runs": [], "run_count": 0,
        }
    if not found:
        return {
            "ok": True, "error": None, "found": False,
            "schedule": None, "runs": [], "run_count": 0,
        }
    return {
        "ok": True,
        "error": None,
        "found": True,
        "schedule": {
            "id": 20,
            "title": "daily check",
            "request": "check",
            "kind": "daily",
            "spec": {},
            "cadence": "every day at 09:00",
            "next_run_at": "2099-01-01T09:00:00+00:00",
            "last_run_at": None,
            "enabled": enabled,
            "created_at": "2026-10-04T00:00:00+00:00",
        },
        "runs": [],
        "run_count": 0,
    }


def test_mutations_require_auth(client, monkeypatch):
    api, srv = client
    calls = []
    monkeypatch.setattr(srv.watcher_store, "monitor_detail", lambda *a, **k: calls.append("watcher") or _watcher_detail())
    monkeypatch.setattr(srv.schedule_store, "schedule_detail", lambda *a, **k: calls.append("sched") or _schedule_detail())
    paths = [
        "/monitors/7/start",
        "/monitors/7/stop",
        "/monitors/7/remove",
        "/monitors/scheduled/20/enable",
        "/monitors/scheduled/20/disable",
        "/monitors/scheduled/20/cancel",
        "/monitors/create",
    ]
    for path in paths:
        body = {"prompt": "watch example.com"} if path.endswith("/create") else None
        res = api.post(path, json=body)
        assert res.status_code == 401, path
    assert calls == []


def test_watcher_start_stop_remove_round_trip(client, monkeypatch):
    api, srv = client
    status = {"value": "stopped"}
    daemon_calls = []

    def detail(watcher_id, limit=50):
        assert watcher_id == 7
        return _watcher_detail(status=status["value"])

    def daemon(method, path, **kwargs):
        daemon_calls.append((method, path))
        if path.endswith("/start"):
            status["value"] = "running"
            return {"ok": True, "message": "already running"} if daemon_calls.count((method, path)) > 1 else {"ok": True}
        if path.endswith("/stop"):
            status["value"] = "stopped"
            return {"ok": True}
        if method == "DELETE":
            status["value"] = "gone"
            return {"ok": True}
        return {"error": "unexpected"}

    monkeypatch.setattr(srv.watcher_store, "monitor_detail", detail)
    monkeypatch.setattr("orchestrator.tools.watchers.call_daemon", daemon)

    started = api.post("/monitors/7/start", headers=GOOD)
    assert started.status_code == 200
    body = started.json()
    assert body["ok"] is True
    assert set(body["monitor"]) == WATCHER_KEYS
    assert body["monitor"]["status"] == "running"
    assert body["monitor"]["id"] == 7
    assert "message" not in body

    again = api.post("/monitors/7/start", headers=GOOD).json()
    assert again["ok"] is True
    assert again["message"] == "already running"
    assert again["monitor"]["status"] == "running"

    stopped = api.post("/monitors/7/stop", headers=GOOD).json()
    assert stopped["ok"] is True
    assert stopped["monitor"]["status"] == "stopped"
    assert set(stopped["monitor"]) == WATCHER_KEYS

    removed = api.post("/monitors/7/remove", headers=GOOD)
    assert removed.status_code == 200
    assert removed.json() == {"ok": True}
    assert ("DELETE", "/watchers/7") in daemon_calls


def test_unknown_watcher_is_404_and_does_not_call_the_daemon(client, monkeypatch):
    api, srv = client
    daemon_calls = []
    monkeypatch.setattr(srv.watcher_store, "monitor_detail", lambda *a, **k: _watcher_detail(found=False))
    monkeypatch.setattr(
        "orchestrator.tools.watchers.call_daemon",
        lambda *a, **k: daemon_calls.append(a) or {"ok": True},
    )
    for path in ("/monitors/99/start", "/monitors/99/stop", "/monitors/99/remove"):
        res = api.post(path, headers=GOOD)
        assert res.status_code == 404, path
        assert res.json()["error"] == "no monitor '99'"
    assert daemon_calls == []


def test_watcher_store_down_degrades_without_calling_the_daemon(client, monkeypatch):
    api, srv = client
    daemon_calls = []
    monkeypatch.setattr(
        srv.watcher_store, "monitor_detail",
        lambda *a, **k: _watcher_detail(ok=False, error="connection refused"),
    )
    monkeypatch.setattr(
        "orchestrator.tools.watchers.call_daemon",
        lambda *a, **k: daemon_calls.append(a) or {"ok": True},
    )
    res = api.post("/monitors/7/start", headers=GOOD)
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False and body["degraded"] is True
    assert "connection refused" in body["note"]
    assert body["monitor"] is None
    assert daemon_calls == []


def test_daemon_failure_is_degraded_not_500(client, monkeypatch):
    api, srv = client
    monkeypatch.setattr(srv.watcher_store, "monitor_detail", lambda *a, **k: _watcher_detail(status="running"))
    monkeypatch.setattr(
        "orchestrator.tools.watchers.call_daemon",
        lambda *a, **k: {"error": "could not reach the watcher daemon: refused"},
    )
    res = api.post("/monitors/7/stop", headers=GOOD)
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False and body["degraded"] is True
    assert body["monitor"]["id"] == 7
    assert "refused" in body["note"]


def test_schedule_enable_disable_cancel(client, monkeypatch):
    api, srv = client
    enabled = {"value": True}
    cancelled = {"value": False}

    def detail(schedule_id, limit=50):
        assert schedule_id == 20
        if cancelled["value"]:
            return _schedule_detail(found=False)
        return _schedule_detail(enabled=enabled["value"])

    def set_enabled(schedule_id, on):
        assert schedule_id == 20
        enabled["value"] = on
        return True

    def cancel(schedule_id):
        assert schedule_id == 20
        cancelled["value"] = True
        return True

    monkeypatch.setattr(srv.schedule_store, "schedule_detail", detail)
    monkeypatch.setattr(srv.schedule_store, "set_enabled", set_enabled)
    monkeypatch.setattr(srv.schedule_store, "cancel", cancel)

    off = api.post("/monitors/scheduled/20/disable", headers=GOOD)
    assert off.status_code == 200
    body = off.json()
    assert body["ok"] is True
    assert set(body["monitor"]) == SCHEDULE_KEYS
    assert body["monitor"]["status"] == "disabled"
    assert body["monitor"]["kind"] == "schedule"
    assert body["monitor"]["id"] == 20

    on = api.post("/monitors/scheduled/20/enable", headers=GOOD).json()
    assert on["ok"] is True
    assert on["monitor"]["status"] == "enabled"

    gone = api.post("/monitors/scheduled/20/cancel", headers=GOOD)
    assert gone.status_code == 200
    assert gone.json() == {"ok": True}
    assert api.get("/monitors/scheduled/20", headers=GOOD).status_code == 404


def test_unknown_schedule_is_404(client, monkeypatch):
    api, srv = client
    touched = []
    monkeypatch.setattr(srv.schedule_store, "schedule_detail", lambda *a, **k: _schedule_detail(found=False))
    monkeypatch.setattr(srv.schedule_store, "set_enabled", lambda *a, **k: touched.append("set") or True)
    monkeypatch.setattr(srv.schedule_store, "cancel", lambda *a, **k: touched.append("cancel") or True)
    for path in (
        "/monitors/scheduled/404/enable",
        "/monitors/scheduled/404/disable",
        "/monitors/scheduled/404/cancel",
    ):
        res = api.post(path, headers=GOOD)
        assert res.status_code == 404, path
        assert res.json()["error"] == "no scheduled monitor '404'"
    assert touched == []


def test_schedule_store_down_degrades(client, monkeypatch):
    api, srv = client
    monkeypatch.setattr(
        srv.schedule_store, "schedule_detail",
        lambda *a, **k: _schedule_detail(ok=False, error="timeout"),
    )
    res = api.post("/monitors/scheduled/20/disable", headers=GOOD)
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False and body["degraded"] is True
    assert "timeout" in body["note"]


def test_create_dispatches_a_task_with_the_prompt_and_attachments(client, monkeypatch):
    api, srv = client
    captured = {}

    class _Task:
        id = "t4"

        class status:
            value = "queued"

        def summary(self):
            return {"id": self.id, "status": "queued", "title": "watch the page"}

    def dispatch(**kwargs):
        captured.update(kwargs)
        return _Task()

    monkeypatch.setattr(srv.task_runner, "dispatch", dispatch)
    res = api.post(
        "/monitors/create",
        headers=GOOD,
        json={
            "prompt": "watch https://example.com and tell me when it changes",
            "attachments": [{
                "id": "up1",
                "filename": "note.txt",
                "content_type": "text/plain",
                "size": 4,
                "path": "/tmp/aanya-no-such-upload-note.txt",
            }],
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["task_id"] == "t4"
    assert body["status"] == "queued"
    assert captured["source_kind"] == "task"
    assert captured["voice"] is False
    assert "watch https://example.com" in captured["request"]
    assert "note.txt" in captured["request"]
    assert "manage_watchers" in captured["request"]
    assert "schedule_task" in captured["request"]


def test_create_rejects_an_empty_body(client, monkeypatch):
    api, srv = client
    monkeypatch.setattr(srv.task_runner, "dispatch", lambda **k: (_ for _ in ()).throw(AssertionError("dispatched")))
    res = api.post("/monitors/create", headers=GOOD, json={"prompt": "   ", "attachments": []})
    assert res.status_code == 400
