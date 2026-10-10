"""POST /monitors/create must not send a worker after a tool it cannot use.

In production a non-owner's worker has no manage_watchers (OWNER_ONLY), so
the brief it gets must point at schedule_task only — otherwise the task ends
with no monitor. Both briefs ask for a plain one-sentence reason on failure,
which the desktop shows as-is.
"""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _capture_dispatch(monkeypatch, srv):
    captured = {}

    class _Task:
        id = "t9"

        class status:
            value = "queued"

        def summary(self):
            return {"id": self.id, "status": "queued", "title": "x"}

    def dispatch(**kwargs):
        captured.update(kwargs)
        return _Task()

    monkeypatch.setattr(srv.task_runner, "dispatch", dispatch)
    return captured


def test_watchers_allowed_brief_offers_both_tools(client, monkeypatch):
    api, srv = client
    monkeypatch.setattr(srv, "_watchers_allowed", lambda: True)
    captured = _capture_dispatch(monkeypatch, srv)
    res = api.post("/monitors/create", headers=GOOD, json={"prompt": "tell me when my bank emails"})
    assert res.status_code == 200
    req = captured["request"]
    assert "manage_watchers" in req and "schedule_task" in req
    assert "plain sentence" in req
    assert req.endswith("tell me when my bank emails")


def test_no_watchers_brief_uses_schedules_only(client, monkeypatch):
    api, srv = client
    monkeypatch.setattr(srv, "_watchers_allowed", lambda: False)
    captured = _capture_dispatch(monkeypatch, srv)
    res = api.post("/monitors/create", headers=GOOD, json={"prompt": "tell me when my bank emails"})
    assert res.status_code == 200
    assert res.json()["task_id"] == "t9"
    req = captured["request"]
    assert "schedule_task" in req
    assert "do not try manage_watchers" in req
    assert "precheck" in req
    assert "plain sentence" in req
    assert req.endswith("tell me when my bank emails")
