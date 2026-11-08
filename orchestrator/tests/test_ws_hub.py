"""Tests for the persistent ``/ws`` live-activity feed.

Focus is the security boundary, the handshake (hello + snapshot), and
thread-safe broadcasting from worker threads — the same shape that
background tasks actually emit through. ``core_run`` is stubbed; these
are hermetic.
"""

from __future__ import annotations

import importlib
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from orchestrator import activity, ui, ws_hub
from orchestrator.tasks.registry import TaskRegistry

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
    # The in-memory task registry is process-global. Isolate it so leftover
    # rows from these tests can't make later files (e.g. test_task_endpoints
    # asserting GET /tasks == []) fail, and so a leftover queued t1 can't
    # pin /ask/stream's post-answer tail.
    saved_tasks = dict(task_runner._registry._tasks)
    task_runner._registry._tasks.clear()
    yield TestClient(srv.app), srv
    ws_hub.reset()
    task_runner._registry._tasks.clear()
    task_runner._registry._tasks.update(saved_tasks)


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.3.{n}"}


def _drain_hello(ws) -> dict:
    """Consume the hello + snapshot handshake; return the snapshot event."""
    hello = ws.receive_json()
    assert hello["type"] == "hello"
    snap = ws.receive_json()
    assert snap["type"] == "snapshot"
    assert "tasks" in snap
    return snap


# ---------------------------------------------------------------------
# Hub unit tests (no HTTP)
# ---------------------------------------------------------------------


def test_broadcast_is_noop_without_subscribers():
    ws_hub.reset()
    assert ws_hub.has_subscribers() is False
    ws_hub.broadcast({"type": "activity", "text": "gone"})
    ws_hub.broadcast_task_log("t1", "also gone")


def test_task_event_shape_matches_sse():
    class _T:
        id = "t4"
        title = "demo"
        result = "ok"
        error = None
        conversation_id = "conv-abc"
        activity = [{"ts": 1.0, "message": "using run shell..."}]

    event = ws_hub.task_event("done", _T())
    assert event["type"] == "task"
    assert event["task_id"] == "t4"
    assert event["status"] == "done"
    assert event["title"] == "demo"
    assert event["result"] == "ok"
    assert event["current_step"] == "using run shell..."
    assert event["conversation_id"] == "conv-abc"


def test_task_event_stringifies_numeric_task_id():
    class _T:
        id = 7
        title = "n"
        result = None
        error = None
        conversation_id = None
        activity = []

    event = ws_hub.task_event("started", _T())
    assert event["task_id"] == "7"
    assert "conversation_id" not in event
    assert "result" not in event


def test_task_event_failed_carries_error():
    class _T:
        id = "t9"
        title = "broke"
        result = None
        error = "boom"
        conversation_id = None
        activity = []

    event = ws_hub.task_event("failed", _T())
    assert event["error"] == "boom"
    assert "result" not in event


def test_connection_wants_filters_by_task_id():
    class _DummyWs:
        pass

    class _Loop:
        pass

    # Admin: subscription filtering is what is under test here; the
    # non-admin brain-activity gate has its own tests below.
    conn = ws_hub.WsConnection(_DummyWs(), _Loop(), is_admin=True)  # type: ignore[arg-type]
    assert conn.wants({"type": "activity", "text": "hi"}) is True
    conn.task_ids = {"t1"}
    assert conn.wants({"type": "activity", "text": "hi"}) is True  # no task_id
    assert conn.wants({"type": "activity", "task_id": "t1", "text": "a"}) is True
    assert conn.wants({"type": "activity", "task_id": "t2", "text": "b"}) is False
    assert conn.wants({"type": "hello"}) is True
    assert conn.wants({"type": "snapshot", "tasks": []}) is True


# ---------------------------------------------------------------------
# Endpoint: auth + handshake
# ---------------------------------------------------------------------


def test_ws_requires_auth(client):
    c, _ = client
    with c.websocket_connect("/ws", headers=_ip(1)) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "error"
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401


def test_ws_rejects_wrong_token(client):
    c, _ = client
    with c.websocket_connect("/ws?token=nope", headers=_ip(2)) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "error"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_ws_accepts_query_token(client):
    c, _ = client
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(3)) as ws:
        snap = _drain_hello(ws)
        assert snap["tasks"] == []


def test_ws_accepts_bearer_header(client):
    c, _ = client
    with c.websocket_connect("/ws", headers={**GOOD, **_ip(4)}) as ws:
        _drain_hello(ws)


def test_ws_snapshot_includes_existing_tasks(client):
    c, srv = client
    task = srv.task_runner.registry().create(title="live one", request="r")
    srv.task_runner.registry().add_activity(task.id, "using run shell...")
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(5)) as ws:
        snap = _drain_hello(ws)
    ids = [t["id"] for t in snap["tasks"]]
    assert task.id in ids
    match = next(t for t in snap["tasks"] if t["id"] == task.id)
    assert match["title"] == "live one"
    assert match["current_step"] == "using run shell..."


def test_ws_ping_pong(client):
    c, _ = client
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(6)) as ws:
        _drain_hello(ws)
        ws.send_json({"type": "ping"})
        msg = ws.receive_json()
        assert msg == {"type": "pong"}


# ---------------------------------------------------------------------
# Live fan-out from worker threads
# ---------------------------------------------------------------------


def test_ws_receives_activity_with_no_sse_session(client):
    """The whole point of /ws: activity still flows after /ask/stream ends."""
    c, _ = client
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(7)) as ws:
        _drain_hello(ws)
        assert ws_hub.has_subscribers() is True
        assert activity.has_subscribers() is False

        def worker():
            ui.write_line("→ thinking (ws)...")

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        event = ws.receive_json()
        assert event["type"] == "activity"
        assert "thinking (ws)" in event["text"]
    assert ws_hub.has_subscribers() is False


def test_ws_receives_task_lifecycle_from_runner_emit(client):
    c, srv = client
    task = srv.task_runner.registry().create(title="emit me", request="r")
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(8)) as ws:
        _drain_hello(ws)

        def worker():
            srv.task_runner._emit("started", task)

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        event = ws.receive_json()
        assert event["type"] == "task"
        assert event["task_id"] == task.id
        assert event["status"] == "started"
        assert event["title"] == "emit me"


def test_ws_receives_done_with_result_from_runner_emit(client):
    """The app replaces the ack bubble from this payload — result must
    be on the wire, not only in the in-memory Task."""
    c, srv = client
    task = srv.task_runner.registry().create(
        title="finish me", request="r", conversation_id="conv-pwa"
    )
    srv.task_runner.registry().update(
        task.id, status=srv.task_runner.TaskStatus.DONE, result="3 unread"
    )
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(13)) as ws:
        _drain_hello(ws)

        def worker():
            srv.task_runner._emit("done", task)

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        event = ws.receive_json()
        assert event["type"] == "task"
        assert event["task_id"] == task.id
        assert event["status"] == "done"
        assert event["result"] == "3 unread"
        assert event["conversation_id"] == "conv-pwa"


def test_ws_snapshot_includes_conversation_id(client):
    c, srv = client
    task = srv.task_runner.registry().create(
        title="snap", request="r", conversation_id="conv-snap"
    )
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(14)) as ws:
        snap = _drain_hello(ws)
    match = next(t for t in snap["tasks"] if t["id"] == task.id)
    assert match["conversation_id"] == "conv-snap"


def test_dispatch_stamps_conversation_id_on_task(client, monkeypatch):
    c, srv = client

    def fake_core_run(request, **kw):
        return "ok"

    monkeypatch.setattr("orchestrator.core.run", fake_core_run)
    task = srv.task_runner.dispatch(
        title="cid", request="do it", voice=False, conversation_id="conv-d"
    )
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if task.is_terminal():
            break
        time.sleep(0.01)
    assert task.conversation_id == "conv-d"
    assert task.summary()["conversation_id"] == "conv-d"


def test_task_conversation_id_lookup(client):
    c, srv = client
    task = srv.task_runner.registry().create(
        title="lookup", request="r", conversation_id="conv-lookup"
    )
    assert ws_hub.task_conversation_id(task.id) == "conv-lookup"
    assert ws_hub.task_conversation_id("no-such-task") is None
    assert ws_hub.task_conversation_id(None) is None
    other = srv.task_runner.registry().create(title="no-convo", request="r")
    assert ws_hub.task_conversation_id(other.id) is None


def test_broadcast_task_log_includes_conversation_id(client):
    """A client must be able to tell which chat thread a live task_log
    line belongs to WITHOUT guessing from whatever conversation happens to
    be open — this is what makes a task's activity stay pinned to the
    conversation it was dispatched from even while another one is on screen."""
    c, srv = client
    task = srv.task_runner.registry().create(
        title="pinned", request="r", conversation_id="conv-pinned"
    )
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(15)) as ws:
        _drain_hello(ws)

        def worker():
            srv.task_runner.registry().add_activity(task.id, "step for conv-pinned")

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        deadline = time.monotonic() + 2.0
        event = None
        while time.monotonic() < deadline:
            event = ws.receive_json()
            if event.get("type") == "task_log" and event.get("task_id") == task.id:
                break
        assert event is not None
        assert event["conversation_id"] == "conv-pinned"


def test_broadcast_task_log_omits_conversation_id_when_task_has_none(client):
    c, srv = client
    task = srv.task_runner.registry().create(title="unscoped", request="r")
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(16)) as ws:
        _drain_hello(ws)

        def worker():
            srv.task_runner.registry().add_activity(task.id, "no conversation here")

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        deadline = time.monotonic() + 2.0
        event = None
        while time.monotonic() < deadline:
            event = ws.receive_json()
            if event.get("type") == "task_log" and event.get("task_id") == task.id:
                break
        assert event is not None
        assert "conversation_id" not in event


def test_activity_publish_attaches_conversation_id_for_task_scoped_line(client):
    """orchestrator.ui.write_line(task_id=...) is what core.run's per-worker
    status lines go through — the resulting WS 'activity' event must carry
    the task's owning conversation so a client can route it correctly even
    when it isn't currently displaying that conversation."""
    c, srv = client
    task = srv.task_runner.registry().create(
        title="worker line", request="r", conversation_id="conv-activity"
    )
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(17)) as ws:
        _drain_hello(ws)

        def worker():
            ui.write_line("→ using tool: run_shell(...)", task_id=task.id)

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        deadline = time.monotonic() + 2.0
        event = None
        while time.monotonic() < deadline:
            event = ws.receive_json()
            if event.get("type") == "activity" and event.get("task_id") == task.id:
                break
        assert event is not None
        assert event["conversation_id"] == "conv-activity"


def test_activity_publish_does_not_overwrite_explicit_conversation_id(client):
    """If a caller already set conversation_id on the event, the lookup must
    not clobber it with the task's own (defends against a future caller that
    deliberately routes an event to a different conversation)."""
    c, srv = client
    task = srv.task_runner.registry().create(
        title="explicit", request="r", conversation_id="conv-from-task"
    )
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(18)) as ws:
        _drain_hello(ws)

        def worker():
            activity.publish(
                {
                    "type": "activity",
                    "text": "explicit routing",
                    "task_id": task.id,
                    "conversation_id": "conv-explicit-override",
                }
            )

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        deadline = time.monotonic() + 2.0
        event = None
        while time.monotonic() < deadline:
            event = ws.receive_json()
            if event.get("type") == "activity" and event.get("text") == "explicit routing":
                break
        assert event is not None
        assert event["conversation_id"] == "conv-explicit-override"


def test_ws_receives_task_log_from_add_activity(client):
    c, srv = client
    task = srv.task_runner.registry().create(title="log me", request="r")
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(9)) as ws:
        _drain_hello(ws)

        def worker():
            srv.task_runner.registry().add_activity(task.id, "using aws integration...")

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        # Drain until our task_log arrives — a prior test's late `task`
        # lifecycle frame can still be sitting on the hub when this socket
        # connects (order-dependent flake when the full suite runs).
        deadline = time.monotonic() + 2.0
        event = None
        while time.monotonic() < deadline:
            event = ws.receive_json()
            if event.get("type") == "task_log" and event.get("task_id") == task.id:
                break
        assert event is not None
        assert event["type"] == "task_log"
        assert event["task_id"] == task.id
        assert "aws integration" in event["message"]


def test_ws_subscribe_filters_other_tasks(client):
    c, _ = client
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(10)) as ws:
        _drain_hello(ws)
        ws.send_json({"type": "subscribe", "task_ids": ["t1"]})
        # Ping/pong after subscribe proves the reader processed it (same
        # socket, ordered) before we broadcast.
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        ws_hub.broadcast({"type": "activity", "task_id": "t2", "text": "secret"})
        ws_hub.broadcast({"type": "activity", "task_id": "t1", "text": "wanted"})
        # Skip any leftover frames from earlier tests on a shared hub.
        deadline = time.monotonic() + 2.0
        event = None
        while time.monotonic() < deadline:
            event = ws.receive_json()
            if event.get("type") == "activity" and event.get("task_id") == "t1":
                break
        assert event is not None
        assert event["type"] == "activity"
        assert event["task_id"] == "t1"
        assert event["text"] == "wanted"


def test_ws_disconnect_clears_subscribers(client):
    c, _ = client
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(11)) as ws:
        _drain_hello(ws)
        assert ws_hub.has_subscribers() is True
    assert ws_hub.has_subscribers() is False


def test_add_activity_still_works_without_ws_listeners():
    """Broadcast is best-effort — registry behaviour is unchanged offline."""
    ws_hub.reset()
    reg = TaskRegistry()
    task = reg.create(title="t", request="r")
    assert reg.add_activity(task.id, "step one") is True
    assert task.activity[-1]["message"] == "step one"


def test_activity_publish_still_reaches_sse_when_ws_is_also_up(client, monkeypatch):
    """SSE sessions must keep working; WS is additive, not a replacement
    of /ask/stream (that still delivers the answer)."""
    c, srv = client

    def fake_run(text, **kw):
        ui.write_line("→ thinking (both)...")
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_run)
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(12)) as ws:
        _drain_hello(ws)
        with c.stream(
            "POST",
            "/ask/stream",
            json={"text": "hi"},
            headers={**GOOD, **_ip(12)},
        ) as resp:
            body = "".join(resp.iter_text())
        events = []
        for block in body.split("\n\n"):
            for line in block.splitlines():
                if line.startswith("data:"):
                    events.append(json.loads(line[5:].lstrip()))
        assert any(
            e.get("type") == "activity" and "thinking (both)" in e.get("text", "")
            for e in events
        )
        saw = False
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                msg = ws.receive_json()
            except Exception:
                break
            if msg.get("type") == "activity" and "thinking (both)" in msg.get("text", ""):
                saw = True
                break
        assert saw


# ---------------------------------------------------------------------
# Admin-only brain activity: 'activity' / 'task_log' / other users' 'task'
# ---------------------------------------------------------------------


def _as(monkeypatch, srv, *, admin: bool, user_id=None):
    """Make /ws resolve every token to a fixed identity."""
    import uuid

    from orchestrator import auth_store

    uid = user_id or uuid.uuid4()
    resolved = auth_store.ResolvedUser(
        user_id=uid,
        email="u@example.test",
        display_name="u",
        status="active",
        is_owner=False,
        auth_method="session",
        is_admin=admin,
    )
    monkeypatch.setattr(srv, "_resolve_token", lambda ip, supplied: resolved)
    return uid


def _fire_all(srv, task):
    """One of each event type a worker/brain emits, from a worker thread."""

    def worker():
        ws_hub.broadcast({"type": "activity", "text": "→ thinking (brain)..."})
        ws_hub.broadcast_task_log(task.id, "using run shell(command=secret)")
        srv.task_runner._emit("started", task)
        ws_hub.broadcast({"type": "aanya", "state": "idle"})

    t = threading.Thread(target=worker)
    t.start()
    t.join()


def _collect(ws, until_type="aanya", limit=10):
    """Read frames up to and including the first ``until_type`` sentinel."""
    seen = []
    for _ in range(limit):
        ev = ws.receive_json()
        seen.append(ev)
        if ev.get("type") == until_type:
            break
    return seen


def test_non_admin_gets_no_brain_activity_or_foreign_tasks(client, monkeypatch):
    import uuid

    c, srv = client
    _as(monkeypatch, srv, admin=False)
    other = srv.task_runner.registry().create(title="someone else's", request="r")
    other.user_id = uuid.uuid4()
    with c.websocket_connect("/ws", headers=_ip(21)) as ws:
        _drain_hello(ws)
        _fire_all(srv, other)
        # 'aanya' is the sentinel emitted LAST; anything the hub would have
        # delivered before it is already in the queue, so this is complete.
        seen = _collect(ws)
    types = [e["type"] for e in seen]
    assert types == ["aanya"], types


def test_non_admin_still_gets_own_task_lifecycle(client, monkeypatch):
    c, srv = client
    uid = _as(monkeypatch, srv, admin=False)
    mine = srv.task_runner.registry().create(title="mine", request="r")
    mine.user_id = uid
    with c.websocket_connect("/ws", headers=_ip(22)) as ws:
        _drain_hello(ws)
        _fire_all(srv, mine)
        seen = _collect(ws)
    types = [e["type"] for e in seen]
    assert types == ["task", "aanya"], types
    assert seen[0]["task_id"] == mine.id


def test_non_admin_unknown_task_denied_even_when_subscribed(client, monkeypatch):
    c, srv = client
    _as(monkeypatch, srv, admin=False)
    with c.websocket_connect("/ws", headers=_ip(23)) as ws:
        _drain_hello(ws)
        ws_hub.broadcast({"type": "task", "task_id": "t999", "status": "started"})
        ws_hub.broadcast({"type": "aanya", "state": "idle"})
        assert [e["type"] for e in _collect(ws)] == ["aanya"]
        # A subscription narrows what a caller sees; it must never WIDEN it
        # (task ids are sequential, so honouring it for an unowned/unknown id
        # would let any user watch anyone's tasks by guessing ids).
        ws.send_json({"type": "subscribe", "task_ids": ["t999"]})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        ws_hub.broadcast({"type": "task", "task_id": "t999", "status": "done"})
        ws_hub.broadcast({"type": "activity", "task_id": "t999", "text": "nope"})
        ws_hub.broadcast({"type": "aanya", "state": "idle"})
        seen = _collect(ws)
    assert [e["type"] for e in seen] == ["aanya"]


def test_admin_receives_activity_task_log_and_all_tasks(client, monkeypatch):
    import uuid

    c, srv = client
    _as(monkeypatch, srv, admin=True)
    other = srv.task_runner.registry().create(title="someone else's", request="r")
    other.user_id = uuid.uuid4()
    with c.websocket_connect("/ws", headers=_ip(24)) as ws:
        _drain_hello(ws)
        _fire_all(srv, other)
        seen = _collect(ws)
    assert [e["type"] for e in seen] == ["activity", "task_log", "task", "aanya"]


def test_master_token_is_admin_and_still_receives_activity(client):
    """The owner (legacy master token) keeps today's view."""
    c, srv = client
    t = srv.task_runner.registry().create(title="own", request="r")
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(25)) as ws:
        _drain_hello(ws)
        _fire_all(srv, t)
        seen = _collect(ws)
    assert [e["type"] for e in seen] == ["activity", "task_log", "task", "aanya"]


def test_snapshot_backfill_is_admin_only(client, monkeypatch):
    c, srv = client
    uid = _as(monkeypatch, srv, admin=False)
    mine = srv.task_runner.registry().create(title="mine", request="r")
    mine.user_id = uid
    srv.task_runner.registry().add_activity(mine.id, "using run shell...")
    with c.websocket_connect("/ws", headers=_ip(26)) as ws:
        snap = _drain_hello(ws)
    # Their own task is still listed (Tasks tab), but no log lines.
    assert mine.id in [t["id"] for t in snap["tasks"]]
    assert snap["activity_backfill"] == []

    _as(monkeypatch, srv, admin=True, user_id=uid)
    with c.websocket_connect("/ws", headers=_ip(27)) as ws:
        snap = _drain_hello(ws)
    assert any(e["task_id"] == mine.id for e in snap["activity_backfill"])


def test_wants_never_raises_and_defaults_to_non_admin():
    conn = ws_hub.WsConnection(None, None)  # type: ignore[arg-type]
    assert conn.is_admin is False
    assert conn.wants({"type": "activity", "text": "x"}) is False
    assert conn.wants({"type": "task_log", "task_id": "t1", "message": "x"}) is False
    assert conn.wants({"type": "task", "task_id": "t1"}) is False
    assert conn.wants({"type": "aanya", "state": "idle"}) is True
    assert conn.wants(None) is False  # type: ignore[arg-type]


def test_task_events_say_whether_they_are_the_receivers_own(client):
    """An admin's socket carries everyone's task events; each one says whether
    the task is the receiver's own, so the office draws only that person's
    workers. The master token is the owner: a NULL-owned task is its own, a
    task stamped with another user's id is not."""
    import uuid as _uuid

    c, srv = client
    mine = srv.task_runner.registry().create(title="mine", request="r")
    other = srv.task_runner.registry().create(title="someone else's", request="r")
    other.user_id = _uuid.uuid4()
    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(21)) as ws:
        _drain_hello(ws)
        for task in (mine, other):
            th = threading.Thread(target=lambda task=task: srv.task_runner._emit("started", task))
            th.start()
            th.join()
        seen = {}
        for _ in range(2):
            ev = ws.receive_json()
            assert ev["type"] == "task"
            seen[ev["task_id"]] = ev["mine"]
        assert seen == {mine.id: True, other.id: False}
