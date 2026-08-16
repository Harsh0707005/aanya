"""Tests for activity mirroring + /ask/stream SSE on the server."""

from __future__ import annotations

import importlib
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from orchestrator import activity, ui

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    # Fresh per-IP state so one test's rate limiting can't leak into another.
    srv._request_times.clear()
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.1.{n}"}


def _parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].lstrip()))
    return events


def test_activity_publish_is_noop_without_subscribers():
    # Must not raise and must not retain state — local mode depends on this.
    activity.publish_line("→ should disappear")
    assert activity.has_subscribers() is False


def test_activity_session_receives_mirrored_lines():
    with activity.session() as session:
        ui.write_line("→ thinking (test)...")
        event = session.q.get(timeout=1)
        assert event == {"type": "activity", "text": "→ thinking (test)..."}
    assert activity.has_subscribers() is False


def test_activity_publish_line_includes_task_id_from_label(monkeypatch):
    """Background-worker lines should carry task_id so the PWA can route them."""
    monkeypatch.setattr(ui, "current_label", lambda: ("t3", "demo"))
    with activity.session() as session:
        activity.publish_line("┃ t3 using tool: run_shell")
        event = session.q.get(timeout=1)
        assert event["type"] == "activity"
        assert event["task_id"] == "t3"
        assert "run_shell" in event["text"]


def test_activity_session_routes_by_task_id():
    with activity.session() as session:
        session.note_task("t9")
        # Simulate a worker thread that isn't the session owner.
        def worker():
            activity.publish_line("┃ t9 doing work", task_id="t9")

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        event = session.q.get(timeout=1)
        assert "t9 doing work" in event["text"]
        assert event.get("task_id") == "t9"


def test_ask_stream_emits_activity_then_answer(client, monkeypatch):
    c, srv = client

    def fake_run(text, **kw):
        # Emit the same way core.run does — through ui.write_line.
        ui.write_line("→ thinking (fake)...")
        ui.write_line(f"→ using tool: run_shell(command=echo {text})")
        return f"answered:{text}"

    monkeypatch.setattr(srv, "core_run", fake_run)

    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "hi"},
        headers={**GOOD, **_ip(1)},
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    types = [e["type"] for e in events]
    assert "activity" in types
    assert types.count("answer") == 1
    assert types[-1] == "done"
    answer = next(e for e in events if e["type"] == "answer")
    assert answer["answer"] == "answered:hi"
    texts = [e["text"] for e in events if e["type"] == "activity"]
    assert any("thinking" in t for t in texts)
    assert any("run_shell" in t for t in texts)


def test_ask_stream_requires_auth(client):
    c, _ = client
    r = c.post("/ask/stream", json={"text": "hi"}, headers=_ip(2))
    assert r.status_code == 401


def test_ask_stream_forwards_voice_flag(client, monkeypatch):
    c, srv = client
    seen = {}

    def fake_run(text, **kw):
        seen.update(kw)
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_run)
    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "hi", "voice": True},
        headers={**GOOD, **_ip(3)},
    ) as resp:
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    assert any(e.get("type") == "answer" and e.get("answer") == "ok" for e in events)
    assert seen.get("voice") is True
    assert seen.get("manager") is True


def test_ask_stream_error_becomes_error_event(client, monkeypatch):
    c, srv = client

    def boom(text, **kw):
        raise RuntimeError("model exploded")

    monkeypatch.setattr(srv, "core_run", boom)
    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "hi"},
        headers={**GOOD, **_ip(4)},
    ) as resp:
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    err = next(e for e in events if e["type"] == "error")
    assert "model exploded" in err["error"]
    assert events[-1]["type"] == "done"


def test_plain_ask_still_works_unchanged(client, monkeypatch):
    """The non-streaming /ask endpoint must stay byte-compatible for the phone UI."""
    c, srv = client
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: f"answered:{text}")
    r = c.post("/ask", json={"text": "hi"}, headers={**GOOD, **_ip(5)})
    assert r.status_code == 200
    assert r.json() == {"answer": "answered:hi"}


def test_write_line_still_prints_when_no_session(capsys):
    ui.write_line("→ local only")
    captured = capsys.readouterr()
    assert "→ local only" in captured.err
