"""The two small server additions behind the desktop "office" scene:

- ``{"type":"aanya","state":"busy|idle"}`` on ``/ws`` around every /ask
  turn (edge-triggered on the in-flight counter), plus ``aanya_busy`` on the
  handshake snapshot, so the scene knows whether aanya is at her desk.
- ``POST /tasks/{id}/thought`` — the HTTP twin of the ``send_thought`` tool,
  so the panel can direct a running worker without going through the
  manager.

Hermetic: ``core_run`` is stubbed, same fixture shape as test_ws_hub.
"""

from __future__ import annotations

import importlib
import threading

import pytest
from fastapi.testclient import TestClient

from orchestrator import ws_hub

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
    ws_hub.reset()
    saved = dict(task_runner._registry._tasks)
    task_runner._registry._tasks.clear()
    yield TestClient(srv.app), srv
    ws_hub.reset()
    task_runner._registry._tasks.clear()
    task_runner._registry._tasks.update(saved)


def _handshake(ws) -> dict:
    assert ws.receive_json()["type"] == "hello"
    snap = ws.receive_json()
    assert snap["type"] == "snapshot"
    return snap


def _next_of_type(ws, kind: str, limit: int = 20) -> dict:
    for _ in range(limit):
        ev = ws.receive_json()
        if ev.get("type") == kind:
            return ev
    raise AssertionError(f"no {kind!r} event within {limit} frames")


# ---------------------------------------------------------------------
# aanya busy / idle
# ---------------------------------------------------------------------


def test_snapshot_reports_idle_when_nothing_in_flight(client):
    tc, srv = client
    with tc.websocket_connect("/ws", headers=GOOD) as ws:
        snap = _handshake(ws)
        assert snap["aanya_busy"] is False


def test_snapshot_reports_busy_from_the_in_flight_counter(client, monkeypatch):
    tc, srv = client
    srv._ask_enter()  # simulate a turn already in progress when the client connects
    try:
        with tc.websocket_connect("/ws", headers=GOOD) as ws:
            snap = _handshake(ws)
            assert snap["aanya_busy"] is True
    finally:
        srv._ask_leave()


def test_ask_turn_emits_busy_then_idle(client, monkeypatch):
    tc, srv = client
    monkeypatch.setattr(srv, "core_run", lambda *a, **k: "42")
    with tc.websocket_connect("/ws", headers=GOOD) as ws:
        _handshake(ws)
        done = threading.Event()

        def worker():
            try:
                r = tc.post("/ask", json={"text": "6 times 7"}, headers=GOOD)
                assert r.status_code == 200
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        first = _next_of_type(ws, "aanya")
        second = _next_of_type(ws, "aanya")
        assert done.wait(5)
    assert (first["state"], second["state"]) == ("busy", "idle")


def test_overlapping_turns_are_edge_triggered(client):
    """Two concurrent turns → exactly one busy and one idle, not a flap per turn."""
    tc, srv = client
    seen: list[dict] = []
    ws_hub.reset()

    class _Sink:
        task_ids = None
        _closed = False
        is_admin = True
        user_id = None

        def wants(self, ev):
            return True

        def put(self, ev):
            seen.append(ev)

    with ws_hub._lock:
        ws_hub._connections.append(_Sink())
    try:
        srv._ask_enter()
        srv._ask_enter()
        srv._ask_leave()
        srv._ask_leave()
    finally:
        ws_hub.reset()
    kinds = [(e["type"], e["state"]) for e in seen if e.get("type") == "aanya"]
    assert kinds == [("aanya", "busy"), ("aanya", "idle")]


def test_subscribed_client_still_receives_aanya_events(client):
    """A client filtered to specific task ids must still see aanya's state."""
    conn = ws_hub.WsConnection.__new__(ws_hub.WsConnection)
    conn.task_ids = {"t9"}
    conn.user_id = None
    conn.is_admin = False
    conn.monitors = False
    assert conn.wants({"type": "aanya", "state": "busy"}) is True
    assert conn.wants({"type": "task_log", "task_id": "t1", "message": "x"}) is False


# ---------------------------------------------------------------------
# POST /tasks/{id}/thought
# ---------------------------------------------------------------------


def test_thought_endpoint_queues_into_the_task_inbox(client):
    tc, srv = client
    task = srv.task_runner.registry().create(title="live one", request="r")
    r = tc.post(f"/tasks/{task.id}/thought", json={"text": "also check the logs"}, headers=GOOD)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {"queued": True, "task_id": task.id, "terminal": False}
    assert [i["text"] for i in task.inbox] == ["also check the logs"]
    assert task.inbox[0]["delivered"] is False
    # the worker's drain path sees it exactly once
    assert srv.task_runner.registry().drain_thoughts(task.id) == ["also check the logs"]
    assert srv.task_runner.registry().drain_thoughts(task.id) == []


def test_thought_endpoint_marks_terminal_tasks(client):
    tc, srv = client
    from orchestrator.tasks.registry import TaskStatus

    task = srv.task_runner.registry().create(title="finished", request="r")
    srv.task_runner.registry().update(task.id, status=TaskStatus.DONE, result="ok")
    r = tc.post(f"/tasks/{task.id}/thought", json={"text": "too late"}, headers=GOOD)
    assert r.status_code == 200
    assert r.json()["terminal"] is True
    assert task.inbox and task.inbox[-1]["delivered"] is False


def test_thought_endpoint_rejects_unknown_task_and_empty_text(client):
    tc, srv = client
    assert tc.post("/tasks/nope/thought", json={"text": "hi"}, headers=GOOD).status_code == 404
    task = srv.task_runner.registry().create(title="t", request="r")
    assert tc.post(f"/tasks/{task.id}/thought", json={"text": "   "}, headers=GOOD).status_code == 400
    assert task.inbox == []


def test_thought_endpoint_requires_auth(client):
    tc, srv = client
    task = srv.task_runner.registry().create(title="t", request="r")
    assert tc.post(f"/tasks/{task.id}/thought", json={"text": "hi"}).status_code == 401
