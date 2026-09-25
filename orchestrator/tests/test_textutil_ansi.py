"""Tests for orchestrator.textutil.strip_ansi and the publish/broadcast
clean-up boundary that keeps ANSI out of remote activity streams."""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

from orchestrator import activity, ws_hub
from orchestrator.textutil import strip_ansi, strip_ansi_fields

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


def test_strip_ansi_plain_unchanged():
    assert strip_ansi("hello") == "hello"
    assert strip_ansi("") == ""
    assert strip_ansi(None) == ""
    assert strip_ansi("┃ t3 ↳ cursor-agent: editing foo") == "┃ t3 ↳ cursor-agent: editing foo"


def test_strip_ansi_csi():
    raw = "\x1b[34m┃ t3\x1b[0m \x1b[2m↳\x1b[0m cursor-agent: Confirm"
    assert strip_ansi(raw) == "┃ t3 ↳ cursor-agent: Confirm"


def test_strip_ansi_osc_and_c1():
    # OSC: ESC ] … BEL
    osc_bel = "pre\x1b]0;title\x07post"
    assert strip_ansi(osc_bel) == "prepost"
    # OSC: ESC ] … ESC \\
    osc_st = "pre\x1b]8;;http://x\x1b\\post"
    assert strip_ansi(osc_st) == "prepost"
    # 8-bit C1 CSI
    c1 = "a\x9b31mb"
    assert strip_ansi(c1) == "ab"
    # Other single-char escape (ESC M = reverse index; in [@-_])
    assert strip_ansi("x\x1bMy") == "xy"


def test_strip_ansi_fields_noop_when_clean():
    ev = {"type": "activity", "text": "plain", "task_id": "t1"}
    out = strip_ansi_fields(ev)
    assert out is ev


def test_strip_ansi_fields_copies_when_dirty():
    ev = {"type": "activity", "text": "\x1b[31mred\x1b[0m", "message": "ok"}
    out = strip_ansi_fields(ev)
    assert out is not ev
    assert out["text"] == "red"
    assert out["message"] == "ok"
    assert ev["text"] == "\x1b[31mred\x1b[0m"  # original untouched


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv
    from orchestrator.tasks import runner as task_runner

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    ws_hub.reset()
    saved_tasks = dict(task_runner._registry._tasks)
    task_runner._registry._tasks.clear()
    yield TestClient(srv.app), srv
    ws_hub.reset()
    task_runner._registry._tasks.clear()
    task_runner._registry._tasks.update(saved_tasks)


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.9.{n}"}


def _drain_hello(ws) -> dict:
    hello = ws.receive_json()
    assert hello["type"] == "hello"
    snap = ws.receive_json()
    assert snap["type"] == "snapshot"
    return snap


def test_activity_publish_strips_ansi_before_sse(monkeypatch):
    """SSE session queue gets clean text; the coloured terminal string is gone."""
    coloured = "\x1b[34m┃ t3\x1b[0m \x1b[2m↳\x1b[0m cursor-agent: Confirm"
    with activity.session() as s:
        activity.publish({"type": "activity", "text": coloured, "task_id": "t3"}, task_id="t3")
        event = s.q.get(timeout=1)
    assert event["text"] == "┃ t3 ↳ cursor-agent: Confirm"
    assert "\x1b" not in event["text"]


def test_ws_broadcast_strips_ansi_on_activity_and_task_log(client):
    c, _ = client
    # Master token is admin → receives activity / task_log.
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(1)) as ws:
        _drain_hello(ws)
        coloured = "\x1b[34m┃ t3\x1b[0m \x1b[2m↳\x1b[0m cursor-agent: Confirm"
        ws_hub.broadcast({"type": "activity", "text": coloured, "task_id": "t3"})
        ev = ws.receive_json()
        assert ev["type"] == "activity"
        assert ev["text"] == "┃ t3 ↳ cursor-agent: Confirm"
        assert "\x1b" not in ev["text"]

        ws_hub.broadcast_task_log("t3", "\x1b[2m↳\x1b[0m editing foo.py")
        ev2 = ws.receive_json()
        assert ev2["type"] == "task_log"
        assert ev2["message"] == "↳ editing foo.py"
        assert "\x1b" not in ev2["message"]


def test_ws_broadcast_strips_current_step(client):
    c, _ = client
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(2)) as ws:
        _drain_hello(ws)

        class _T:
            id = "t9"
            title = "demo"
            result = "ok"
            error = None
            conversation_id = None
            activity = [{"ts": 1.0, "message": "\x1b[31musing tool: x\x1b[0m"}]

        ws_hub.broadcast_task("done", _T())
        ev = ws.receive_json()
        assert ev["type"] == "task"
        assert ev["current_step"] == "using tool: x"
        assert "\x1b" not in ev["current_step"]


def test_activity_publish_line_reaches_ws_clean(client):
    c, _ = client
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(3)) as ws:
        _drain_hello(ws)
        coloured = "\x1b[34m┃ t1\x1b[0m thinking..."
        activity.publish_line(coloured, task_id="t1")
        ev = ws.receive_json()
        assert ev["type"] == "activity"
        assert ev["text"] == "┃ t1 thinking..."
        assert "\x1b" not in ev["text"]
