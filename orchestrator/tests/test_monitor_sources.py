"""A monitor / scheduled run must never reach a conversation.

Covers the source_kind plumbing (Task / registry / summary), the REST + WS
exclusions (with the opt-in that a Monitors surface uses), the /ask/stream
sink guard, the list_tasks tool's durable-row filter, and the scheduled half
of the read-only /monitors API.

Hermetic where it can be (core.run stubbed, stores faked); the schedules-store
run-history test uses the real Postgres when DATABASE_URL is set, exactly like
test_tasks_store.
"""

from __future__ import annotations

import importlib
import json
import os

import pytest
from fastapi.testclient import TestClient

from orchestrator import ws_hub
from orchestrator.tasks import runner as task_runner
from orchestrator.tasks.registry import Task, normalize_source_kind

from .test_tasks_store import _FAKE_PID_BASE, requires_db

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.9.7.{n}"}


class _DummyWs:
    pass


class _Loop:
    pass


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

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


def _drain_hello(ws) -> dict:
    assert ws.receive_json()["type"] == "hello"
    snap = ws.receive_json()
    assert snap["type"] == "snapshot"
    return snap


def _sse_events(body: str) -> list[dict]:
    out = []
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            out.append(json.loads(line[len("data:"):].strip()))
    return out


# ------------------------------------------------------------ source_kind model

def test_task_defaults_to_the_task_kind():
    t = Task(id="t1", title="x", request="r")
    assert t.source_kind == "task"
    assert t.is_monitor() is False
    assert t.summary()["source_kind"] == "task"


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, "task"),
        ("", "task"),
        ("TASK", "task"),
        ("schedule", "schedule"),
        ("Watcher", "watcher"),
        ("nonsense", "task"),
    ],
)
def test_normalize_source_kind(raw, expected):
    assert normalize_source_kind(raw) == expected


def test_registry_stamps_and_normalizes_source_kind(client):
    _c, srv = client
    reg = srv.task_runner.registry()
    mon = reg.create(title="m", request="r", source_kind="schedule")
    unknown = reg.create(title="u", request="r", source_kind="martian")
    assert mon.source_kind == "schedule" and mon.is_monitor() is True
    assert unknown.source_kind == "task" and unknown.is_monitor() is False


# --------------------------------------------------- tasks_for_caller filtering

def test_tasks_for_caller_excludes_monitors_by_default(client):
    _c, srv = client
    reg = srv.task_runner.registry()
    normal = reg.create(title="normal", request="r")
    sched = reg.create(title="sched", request="r", source_kind="schedule")
    watch = reg.create(title="watch", request="r", source_kind="watcher")

    default = {t.id for t in srv.task_runner.tasks_for_caller()}
    assert normal.id in default
    assert sched.id not in default and watch.id not in default

    with_m = {t.id for t in srv.task_runner.tasks_for_caller(include_monitors=True)}
    assert {normal.id, sched.id, watch.id} <= with_m

    only_sched = {t.id for t in srv.task_runner.tasks_for_caller(sources={"schedule"})}
    assert only_sched == {sched.id}


# ---------------------------------------------------------------- GET /tasks

def test_get_tasks_hides_monitors_but_offers_an_opt_in(client):
    c, srv = client
    reg = srv.task_runner.registry()
    normal = reg.create(title="normal", request="r")
    sched = reg.create(title="Ishita email monitor", request="r", source_kind="schedule")

    body = c.get("/tasks", headers={**GOOD, **_ip(1)}).json()
    ids = {t["id"] for t in body["tasks"]}
    assert normal.id in ids and sched.id not in ids
    assert all("source_kind" in t for t in body["tasks"])

    opt = c.get("/tasks?include_monitors=true", headers={**GOOD, **_ip(2)}).json()
    assert sched.id in {t["id"] for t in opt["tasks"]}

    only = c.get("/tasks?sources=schedule", headers={**GOOD, **_ip(3)}).json()
    assert {t["id"] for t in only["tasks"]} == {sched.id}


# -------------------------------------------------------------- WS snapshots

def test_ws_snapshot_and_hub_snapshot_exclude_monitors(client):
    c, srv = client
    reg = srv.task_runner.registry()
    normal = reg.create(title="n", request="r")
    sched = reg.create(title="s", request="r", source_kind="schedule")

    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(4)) as ws:
        snap = _drain_hello(ws)
    ws_ids = {t["id"] for t in snap["tasks"]}
    assert normal.id in ws_ids and sched.id not in ws_ids

    hub_ids = {t["id"] for t in ws_hub.tasks_snapshot()}
    assert normal.id in hub_ids and sched.id not in hub_ids
    assert sched.id in {t["id"] for t in ws_hub.tasks_snapshot(include_monitors=True)}


# ----------------------------------------------------- the WS delivery gate

def test_wants_drops_monitor_events_unless_opted_in(client):
    _c, srv = client
    sched = srv.task_runner.registry().create(title="m", request="r", source_kind="schedule")
    ev = ws_hub.task_event("started", sched)
    assert ev["source_kind"] == "schedule"

    # a conversation client (even an admin one) must not receive it
    assert ws_hub.WsConnection(_DummyWs(), _Loop()).wants(ev) is False
    assert ws_hub.WsConnection(_DummyWs(), _Loop(), is_admin=True).wants(ev) is False

    # the Monitors surface opts in (the desktop's admin connection)...
    conn = ws_hub.WsConnection(_DummyWs(), _Loop(), is_admin=True)
    conn.monitors = True
    assert conn.wants(ev) is True

    # ...or subscribes to that one task id (an explicit subscription bypasses
    # the monitor gate for a task the caller OWNS; it never widens visibility
    # to another user's task — see test_multiuser_isolation_http).
    from orchestrator import user_scope

    sub = ws_hub.WsConnection(_DummyWs(), _Loop(), user_id=user_scope.OWNER_USER_ID)
    sub.task_ids = {sched.id}
    assert sub.wants(ev) is True


def test_normal_task_event_payload_is_unchanged(client):
    _c, srv = client
    normal = srv.task_runner.registry().create(title="n", request="r")
    ev = ws_hub.task_event("started", normal)
    assert "source_kind" not in ev  # byte-identical to before for real tasks
    assert ws_hub.WsConnection(_DummyWs(), _Loop(), is_admin=True).wants(ev) is True


def test_live_ws_skips_monitor_events_but_keeps_task_events(client):
    """Ordering proof: with a monitor event broadcast BEFORE a normal task
    event on the same connection, the first thing the client receives is the
    normal task — the monitor event was never queued at all."""
    c, srv = client
    reg = srv.task_runner.registry()
    sched = reg.create(title="m", request="r", source_kind="schedule")
    normal = reg.create(title="n", request="r")

    with c.websocket_connect(f"/ws?token={TOKEN}", headers=_ip(5)) as ws:
        _drain_hello(ws)
        ws_hub.broadcast_task("started", sched)
        ws_hub.broadcast_task("started", normal)
        got = ws.receive_json()

    assert got["task_id"] == normal.id
    assert "source_kind" not in got


# ------------------------------------------------------------ /ask/stream

def test_ask_stream_never_streams_monitor_events(client, monkeypatch):
    c, srv = client
    from types import SimpleNamespace

    def ev(kind, **kw):
        base = dict(result=None, error=None, conversation_id=None, activity=[])
        base.update(kw)
        return SimpleNamespace(**base)

    def fake_run(text, **kw):
        # a scheduled run fires while this conversation's stream is open...
        sink = srv.task_runner._event_sink
        sink("started", ev("m", id="m1", title="Ishita email monitor",
                           source_kind="schedule"), "")
        sink("done", ev("m", id="m1", title="Ishita email monitor",
                        result="no new mail", source_kind="schedule"), "")
        # ...alongside a task this conversation actually dispatched
        sink("started", ev("t", id="t-real", title="real", source_kind="task",
                           conversation_id="conv-x"), "")
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_run)
    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "hi", "conversation_id": "conv-x"},
        headers={**GOOD, **_ip(6)},
    ) as resp:
        body = "".join(resp.iter_text())

    events = _sse_events(body)
    task_ids = {e.get("task_id") for e in events if e.get("type") == "task"}
    assert "m1" not in task_ids
    assert "t-real" in task_ids


# ------------------------------------------------- list_tasks durable filter

@requires_db
def test_list_tasks_tool_hides_monitor_rows(monkeypatch):
    from orchestrator.tasks import store as ts
    from orchestrator.tools import list_tasks as lt

    pid = _FAKE_PID_BASE + 61
    ts.upsert(pid=pid, local_id="t1", source="schedule:t1:zz-monitor", title="zz-sched-monitor",
              request="r", status="done", result="x")
    ts.upsert(pid=pid, local_id="t2", source="watcher:t2:zz-watch", title="zz-watch-monitor",
              request="r", status="done", result="y")
    ts.upsert(pid=pid, local_id="t3", source="task:t3:zz-real", title="zz-real-task",
              request="r", status="done", result="z")
    try:
        monkeypatch.setattr(task_runner, "tasks_for_caller", lambda **k: [])
        text = lt._list_tasks()
        assert "zz-sched-monitor" not in text
        assert "zz-watch-monitor" not in text
        assert "zz-real-task" in text
    finally:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid = %s", (pid,))
            conn.commit()


# -------------------------------------------------------- /monitors (scheduled)

def _sched_snap(ok=True, error=None, schedules=None, counts=None, latest=None):
    return {
        "ok": ok, "error": error, "schedules": schedules or [],
        "run_counts": counts or {}, "latest_runs": latest or {},
    }


def _sched_row():
    return {
        "id": 20, "title": "Ishita email monitor (every 10 min)", "request": "r",
        "kind": "interval", "spec": {"seconds": 600}, "cadence": "every 10 min",
        "next_run_at": "2026-10-04T11:44:47+05:30", "last_run_at": "2026-10-04T11:34:47+05:30",
        "enabled": True, "created_at": "2026-10-01T00:00:00+05:30",
    }


def test_monitors_list_includes_scheduled_jobs(client, monkeypatch):
    c, srv = client
    monkeypatch.setattr(srv.schedule_store, "schedules_snapshot", lambda: _sched_snap(
        schedules=[_sched_row()], counts={20: 3},
        latest={20: {"at": "2026-10-04T11:34:47+05:30", "title": "t",
                     "status": "done", "summary": "No new email from Ishita."}},
    ))
    monkeypatch.setattr(srv.watcher_store, "monitors_snapshot", lambda: {
        "ok": True, "error": None, "watchers": [], "event_counts": {}, "latest_events": {},
    })
    monkeypatch.setattr(srv, "_watcher_daemon_alive", lambda: True)

    body = c.get("/monitors", headers={**GOOD, **_ip(7)}).json()
    assert sorted(body) == ["daemon", "degraded", "monitors", "note", "scheduled"]
    s = body["scheduled"][0]
    assert s["id"] == 20 and s["kind"] == "schedule"
    assert s["name"].startswith("Ishita")
    assert s["cadence"] == "every 10 min" and s["status"] == "enabled"
    assert s["run_count"] == 3
    assert s["last_summary"] == "No new email from Ishita."
    assert body["degraded"] is False and body["note"] is None


def test_monitors_degraded_when_schedule_store_is_down(client, monkeypatch):
    c, srv = client
    monkeypatch.setattr(srv.watcher_store, "monitors_snapshot", lambda: {
        "ok": True, "error": None, "watchers": [], "event_counts": {}, "latest_events": {},
    })
    monkeypatch.setattr(srv, "_watcher_daemon_alive", lambda: True)
    monkeypatch.setattr(srv.schedule_store, "schedules_snapshot", lambda: _sched_snap(
        ok=False, error="connection refused",
    ))
    body = c.get("/monitors", headers={**GOOD, **_ip(8)}).json()
    assert body["degraded"] is True
    assert "connection refused" in body["note"]


def test_scheduled_monitor_detail_shape_and_404(client, monkeypatch):
    c, srv = client
    detail = {
        "ok": True, "error": None, "found": True,
        "schedule": dict(_sched_row(), id=20),
        "runs": [{
            "id": 5, "at": "2026-10-04T11:34:47+05:30", "title": "Ishita email monitor",
            "task_local_id": "t2", "status": "done", "error": None, "found": True,
            "summary": "No new email from Ishita.", "finished_at": None,
        }],
        "run_count": 1,
    }
    monkeypatch.setattr(srv.schedule_store, "schedule_detail", lambda sid, limit=50: detail)

    body = c.get("/monitors/scheduled/20", headers={**GOOD, **_ip(9)}).json()
    assert sorted(body) == ["degraded", "monitor", "note", "run_count", "runs"]
    assert body["monitor"]["id"] == 20 and body["run_count"] == 1
    run = body["runs"][0]
    assert set(run) == {"id", "at", "kind", "title", "summary", "found", "status",
                        "task_id", "task_status"}
    assert run["found"] is True and run["status"] == "done" and run["kind"] == "schedule"

    monkeypatch.setattr(srv.schedule_store, "schedule_detail", lambda sid, limit=50: {
        "ok": True, "error": None, "found": False, "schedule": None, "runs": [], "run_count": 0,
    })
    assert c.get("/monitors/scheduled/999", headers={**GOOD, **_ip(10)}).status_code == 404


def test_scheduled_monitor_requires_auth(client):
    c, _ = client
    assert c.get("/monitors/scheduled/20").status_code == 401


# ----------------------------------------------- schedules store (real Postgres)

@requires_db
def test_scheduled_monitor_runs_read_back_from_the_task_shadow():
    """The scheduled run history is the durable task shadow (source
    'schedule:<id>:<title>') — prove the store reads a real fire back, links
    it to its schedule by title, and derives found/status/summary."""
    from orchestrator.schedules import store as sstore
    from orchestrator.tasks import store as ts

    pid = _FAKE_PID_BASE + 62
    title = f"zz-scheduled-monitor-test-{os.getpid()}"
    sid = sstore.create(
        title=title, request="r", kind="interval",
        spec={"seconds": 600}, next_run_at=None,
    )
    assert sid, "schedule create returned None (no DB?)"
    try:
        # a run that found something, and one that found nothing
        ts.upsert(pid=pid, local_id="t9", source=f"schedule:t9:{title}",
                  title=title, request="r", status="done",
                  result="New email from Ishita: subject line here.")
        ts.upsert(pid=pid, local_id="t10", source=f"schedule:t10:{title}",
                  title=title, request="r", status="done",
                  result="Nothing new")

        runs = sstore.runs_for(sid, limit=5)
        assert len(runs) == 2
        newest = runs[0]  # t10 was created after t9
        assert newest["task_local_id"] == "t10"
        assert newest["status"] == "done" and newest["found"] is True
        assert newest["summary"] == "Nothing new"
        assert runs[1]["task_local_id"] == "t9"
        assert runs[1]["found"] is True

        snap = sstore.schedules_snapshot()
        assert snap["ok"] is True
        assert snap["run_counts"][sid] == 2
        assert snap["latest_runs"][sid]["summary"] == "Nothing new"

        detail = sstore.schedule_detail(sid, limit=1)
        assert detail["ok"] and detail["found"]
        assert detail["run_count"] == 2      # total, not the page size
        assert len(detail["runs"]) == 1      # limit respected
    finally:
        sstore.cancel(sid)
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid = %s", (pid,))
            conn.commit()
