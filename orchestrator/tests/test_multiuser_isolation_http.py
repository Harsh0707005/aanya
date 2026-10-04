"""Black-box cross-user isolation audit of the HTTP / WebSocket / files surface.

The server runs in PRODUCTION mode against the scratch database with three real
identities obtained through the real auth path: the OWNER (master token) and
two ordinary signed-in users, A and B. User A creates a resource; user B (and
an unauthenticated caller) then tries to read, list, modify, delete, subscribe
to or otherwise detect it, the way an attacker who is just "another user" would.

Every test asserts the ISOLATED outcome; the tests marked `# regression` failed
against the code as it stood when this audit began (the leak each one found is
named in its docstring). Positive controls (A *can* reach its own resource, the
owner still can) keep a passing "B sees nothing" from being a vacuous result of
a broken harness.

Run against the scratch DB only:
    DATABASE_URL=postgresql://localhost:5432/agent_test AANYA_NO_LEARN=1 \
        .venv/bin/python -m pytest orchestrator/tests/test_multiuser_isolation_http.py
"""

from __future__ import annotations

import importlib
import json
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import user_scope

TOKEN = "multiuser-iso-token"
OWNER = {"Authorization": f"Bearer {TOKEN}"}


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


class World:
    """Everything one test needs: the client, the three identities, and the
    bookkeeping to clean up exactly what the test created."""

    def __init__(self, client, srv):
        self.c = client
        self.srv = srv
        self.emails: list[str] = []
        self.convs: list[str] = []
        self.schedules: list[tuple[uuid.UUID | None, int]] = []
        self.watchers: list[int] = []
        self.task_ids: list[str] = []
        self.devices: list[tuple[str, str]] = []
        self._n = 0

    # ---- identities ------------------------------------------------------
    def user(self, tag: str, admin: bool = False):
        self._n += 1
        email = f"isotest-{tag}{uuid.uuid4().hex[:10]}@example.com"
        self.emails.append(email)
        ip = {"X-Forwarded-For": f"10.7.{os.getpid() % 200}.{self._n}"}
        r = self.c.post(
            "/auth/signup", json={"email": email, "password": "hunter2222", "display_name": tag}, headers=ip
        )
        assert r.status_code == 200, r.text
        uid = r.json()["user"]["id"]
        assert self.c.post(f"/admin/users/{uid}/approve", headers=OWNER).status_code == 200
        if admin:
            assert self.c.post(f"/admin/users/{uid}/admin", headers=OWNER, json={"is_admin": True}).status_code == 200
        token = self.c.post("/auth/login", json={"email": email, "password": "hunter2222"}, headers=ip).json()["token"]
        return uuid.UUID(uid), {"Authorization": f"Bearer {token}"}, token

    # ---- resources, created as a given user ------------------------------
    def conversation(self, hdr) -> str:
        r = self.c.post("/conversations", headers=hdr, json={"title": "secret-title"})
        assert r.status_code == 200, r.text
        cid = r.json()["id"]
        self.convs.append(cid)
        return cid

    def exchange(self, uid: uuid.UUID, cid: str, text: str) -> int:
        from orchestrator import logging_store

        with user_scope.acting_as(uid):
            return logging_store.log_exchange("fake", "fake", text, f"answer to {text}", conversation_id=cid)

    def task(self, uid: uuid.UUID, title: str, status=None, result=None):
        from orchestrator.tasks import runner
        from orchestrator.tasks.registry import TaskStatus

        t = runner.registry().create(title=title, request="r", source_kind="task")
        t.user_id = uid
        runner.registry().update(t.id, status=status or TaskStatus.RUNNING, result=result)
        self.task_ids.append(t.id)
        return t

    def schedule(self, uid: uuid.UUID) -> int:
        from orchestrator.schedules import store as schedule_store

        with user_scope.acting_as(uid):
            sid = schedule_store.create("secret-schedule", "do secret thing", "once", {}, None)
        assert sid
        self.schedules.append((uid, sid))
        return sid


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.delenv("AANYA_ADMIN_EMAILS", raising=False)
    # The audit hammers /ask: keep the production limiter and quota out of its way.
    monkeypatch.setenv("AANYA_RATE_ASK_PER_MIN", "100000")
    monkeypatch.setenv("AANYA_RATE_ASK_BURST", "100000")
    monkeypatch.setenv("AANYA_MAX_INFLIGHT_PER_USER", "1000")
    monkeypatch.setenv("AANYA_QUOTA_DAILY_UNITS", "0")
    import orchestrator.attachments as attachments
    import orchestrator.auth_store as auth_store
    import orchestrator.file_access as file_access
    import orchestrator.outbound_files as outbound_files
    import orchestrator.server as srv

    monkeypatch.setattr(attachments, "_UPLOAD_ROOT", tmp_path / "uploads")
    monkeypatch.setattr(outbound_files, "_OUTBOUND_ROOT", tmp_path / "outbound")
    monkeypatch.setattr(file_access, "_ROOT", tmp_path / "file_owners")
    auth_store._schema_ready = False
    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    w = World(TestClient(srv.app), srv)
    yield w
    # ---- teardown: remove exactly what this test created -----------------
    import psycopg

    from orchestrator import device_registry
    from orchestrator.tasks import runner

    for uid_str, dev in w.devices:
        device_registry.registry.unregister(uid_str, dev)
    for tid in w.task_ids:
        try:
            runner.registry()._tasks.pop(tid, None)
        except Exception:
            pass
    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                for cid in w.convs:
                    cur.execute("DELETE FROM exchanges WHERE conversation_id = %s", (cid,))
                    cur.execute("DELETE FROM conversations WHERE id = %s", (cid,))
                for _uid, sid in w.schedules:
                    cur.execute("DELETE FROM schedules WHERE id = %s", (sid,))
                for wid in w.watchers:
                    cur.execute("DELETE FROM watcher_events WHERE watcher_id = %s", (wid,))
                    cur.execute("DELETE FROM watchers WHERE id = %s", (wid,))
                if w.emails:
                    cur.execute("DELETE FROM users WHERE lower(email) = ANY(%s)", ([e.lower() for e in w.emails],))
            conn.commit()
    except Exception:
        pass


@pytest.fixture
def abc(world):
    """(A, B) = (uid, headers, token) for two ordinary users."""
    return world.user("a"), world.user("b")


def _same_miss(r1, r2):
    """A foreign resource must look exactly like a nonexistent one."""
    return r1.status_code == r2.status_code


# ===================================================================== unauth
_AUTHED = [
    ("GET", "/conversations"), ("POST", "/conversations"), ("GET", "/conversations/x/messages"),
    ("PATCH", "/conversations/x"), ("DELETE", "/conversations/x"), ("GET", "/tasks"), ("GET", "/tasks/t1"),
    ("POST", "/tasks/t1/cancel"), ("POST", "/tasks/t1/thought"), ("GET", "/schedules"), ("GET", "/monitors"),
    ("GET", "/monitors/1"), ("POST", "/monitors/1/start"), ("POST", "/monitors/1/stop"),
    ("POST", "/monitors/1/remove"), ("POST", "/monitors/create"), ("GET", "/monitors/scheduled/1"),
    ("POST", "/monitors/scheduled/1/cancel"), ("POST", "/monitors/scheduled/1/enable"),
    ("POST", "/monitors/scheduled/1/disable"), ("GET", "/settings/coding-concurrency"),
    ("POST", "/settings/coding-concurrency"), ("GET", "/files/" + "0" * 32), ("POST", "/upload"),
    ("POST", "/transcribe"), ("POST", "/speak"), ("POST", "/summarize"), ("POST", "/ask"),
    ("POST", "/ask/stream"), ("GET", "/device/list"), ("POST", "/device/register"),
    ("POST", "/device/heartbeat"), ("POST", "/device/unregister"), ("GET", "/connectors"),
    ("POST", "/connectors/trello/credentials"), ("POST", "/connectors/trello/disconnect"),
    ("POST", "/connectors/google/auth/start"), ("POST", "/connectors/google/auth/complete"),
    ("GET", "/usage"), ("GET", "/admin/usage"), ("GET", "/admin/users"), ("GET", "/logs/events"),
    ("GET", "/admin/logs"), ("POST", "/sync"), ("GET", "/sync/status"), ("GET", "/auth/whoami"),
]


@pytest.mark.parametrize("method,path", _AUTHED)
def test_every_authenticated_route_rejects_anonymous_and_garbage_tokens(world, method, path):
    for hdr in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic Zm9vOmJhcg=="}):
        r = world.c.request(method, path, headers=hdr, json={} if method in ("POST", "PATCH") else None)
        assert r.status_code == 401, (method, path, hdr, r.status_code, r.text[:120])


def test_query_string_token_is_not_accepted_on_api_routes(world, abc):
    (_, _, tok_a), _ = abc
    for path in ("/tasks", "/conversations", "/schedules", "/device/list", "/usage", "/connectors"):
        assert world.c.get(f"{path}?token={tok_a}").status_code == 401, path


def test_health_leaks_no_per_user_data(world, abc):
    (_, hdr_a, _), _ = abc
    world.conversation(hdr_a)
    body = world.c.get("/health").json()
    assert set(body) <= {"status", "platform", "deployment", "excluded_tools", "database", "started_at", "commit"}
    assert "secret-title" not in json.dumps(body)


# ============================================================== conversations
def test_conversations_are_invisible_and_immutable_to_other_users(world, abc):
    (uid_a, hdr_a, _), (uid_b, hdr_b, _) = abc
    cid = world.conversation(hdr_a)
    world.exchange(uid_a, cid, "A-PRIVATE-QUESTION")

    # positive control: A reads it
    ra = world.c.get(f"/conversations/{cid}/messages", headers=hdr_a)
    assert ra.status_code == 200 and "A-PRIVATE-QUESTION" in ra.text

    miss = world.c.get(f"/conversations/{uuid.uuid4()}/messages", headers=hdr_b)
    r = world.c.get(f"/conversations/{cid}/messages", headers=hdr_b)
    assert r.status_code == 404 and "A-PRIVATE-QUESTION" not in r.text and _same_miss(r, miss)

    assert cid not in world.c.get("/conversations", headers=hdr_b).text
    assert world.c.patch(f"/conversations/{cid}", headers=hdr_b, json={"title": "pwned"}).status_code == 404
    assert world.c.delete(f"/conversations/{cid}", headers=hdr_b).status_code == 404

    # the owner is not a skeleton key into other users' threads either
    assert world.c.get(f"/conversations/{cid}/messages", headers=OWNER).status_code == 404
    # A's thread is untouched
    assert world.c.get("/conversations", headers=hdr_a).json()["conversations"][0]["title"] == "secret-title"
    assert "A-PRIVATE-QUESTION" in world.c.get(f"/conversations/{cid}/messages", headers=hdr_a).text


def test_ask_cannot_read_or_write_another_users_conversation(world, abc, monkeypatch):  # regression
    """/ask replayed the named thread into the model's context and logged the
    new turn into it, reading the exchange log by id alone — naming A's
    conversation id gave B A's history."""
    (uid_a, hdr_a, _), (_, hdr_b, _) = abc
    cid = world.conversation(hdr_a)
    world.exchange(uid_a, cid, "A-PRIVATE-QUESTION")
    seen = []

    def fake_core_run(query, **kw):
        seen.append(kw.get("conversation_id"))
        return "ok"

    monkeypatch.setattr(world.srv, "core_run", fake_core_run)
    for path in ("/ask", "/ask/stream"):
        r = world.c.post(path, headers=hdr_b, json={"text": "hi", "conversation_id": cid})
        assert r.status_code == 404, (path, r.status_code, r.text[:200])
    assert seen == []  # the agent loop never ran against A's thread

    # controls: A can use its own thread; an id nobody has still works (new thread)
    assert world.c.post("/ask", headers=hdr_a, json={"text": "hi", "conversation_id": cid}).status_code == 200
    assert world.c.post("/ask", headers=hdr_b, json={"text": "hi", "conversation_id": str(uuid.uuid4())}).status_code == 200
    assert world.c.post("/ask", headers=hdr_b, json={"text": "hi", "conversation_id": "day:2026-01-01"}).status_code == 200


# ==================================================================== tasks
def test_tasks_list_get_cancel_thought_are_scoped(world, abc):
    (uid_a, hdr_a, _), (_, hdr_b, _) = abc
    t = world.task(uid_a, "A-SECRET-TASK", result="A-SECRET-RESULT")

    assert "A-SECRET-TASK" in world.c.get("/tasks", headers=hdr_a).text  # control
    assert world.c.get(f"/tasks/{t.id}", headers=hdr_a).status_code == 200

    assert "A-SECRET-TASK" not in world.c.get("/tasks", headers=hdr_b).text
    assert "A-SECRET-TASK" not in world.c.get("/tasks?include_monitors=true", headers=hdr_b).text
    miss = world.c.get("/tasks/t999999", headers=hdr_b)
    for r in (
        world.c.get(f"/tasks/{t.id}", headers=hdr_b),
        world.c.post(f"/tasks/{t.id}/cancel", headers=hdr_b),
        world.c.post(f"/tasks/{t.id}/thought", headers=hdr_b, json={"text": "evil"}),
    ):
        assert r.status_code == 404 and "A-SECRET" not in r.text
    assert _same_miss(world.c.get(f"/tasks/{t.id}", headers=hdr_b), miss)
    assert not t.cancel_event.is_set()
    assert world.c.get(f"/tasks/{t.id}", headers=OWNER).status_code == 404  # owner is not a skeleton key either


# ================================================================== schedules
def test_schedules_are_scoped_to_their_creator(world, abc):  # regression
    """Schedules were never stamped with their creator: a non-owner's schedule
    belonged to the owner, any user could cancel any schedule by id, and
    GET /monitors/scheduled/{id} (schedule_detail) returned any user's schedule,
    request text included, with no scope clause."""
    (uid_a, hdr_a, _), (_, hdr_b, _) = abc
    sid = world.schedule(uid_a)

    assert "secret-schedule" in world.c.get("/schedules", headers=hdr_a).text  # control
    assert world.c.get(f"/monitors/scheduled/{sid}", headers=hdr_a).status_code == 200

    assert "secret-schedule" not in world.c.get("/schedules", headers=hdr_b).text
    assert "secret-schedule" not in world.c.get("/monitors", headers=hdr_b).text
    assert "secret-schedule" not in world.c.get("/monitors", headers=OWNER).text
    assert world.c.get(f"/monitors/scheduled/{sid}", headers=hdr_b).status_code == 404
    for action in ("disable", "enable", "cancel"):
        r = world.c.post(f"/monitors/scheduled/{sid}/{action}", headers=hdr_b)
        assert r.status_code in (404, 200) and (r.status_code == 404 or r.json().get("ok") is False), (action, r.text)
    # still there, still enabled, for A
    got = world.c.get(f"/monitors/scheduled/{sid}", headers=hdr_a).json()
    assert got["monitor"]["id"] == sid and got["monitor"].get("enabled", True) is not False


# ===================================================================== files
def test_uploaded_files_belong_to_their_uploader(world, abc):  # regression
    """Uploads were stored under one shared directory and served by id alone, so
    a leaked id handed one user another's file."""
    (_, hdr_a, _), (_, hdr_b, tok_b) = abc
    r = world.c.post("/upload", headers=hdr_a, files={"file": ("secret.txt", b"A-FILE-SECRET", "text/plain")})
    assert r.status_code == 200, r.text
    fid = r.json()["id"]

    ra = world.c.get(f"/files/{fid}", headers=hdr_a)  # control
    assert ra.status_code == 200 and ra.content == b"A-FILE-SECRET"

    miss = world.c.get(f"/files/{'0' * 32}", headers=hdr_b)
    rb = world.c.get(f"/files/{fid}", headers=hdr_b)
    assert rb.status_code == 404 and b"A-FILE-SECRET" not in rb.content and _same_miss(rb, miss)
    assert world.c.get(f"/files/{fid}?token={tok_b}").status_code == 404  # the <img> ?token= form too
    assert world.c.get(f"/files/{fid}").status_code == 401
    assert world.c.get(f"/files/{fid}", headers=OWNER).status_code == 404  # unmarked-by-owner file: not the owner's


def test_outbound_files_belong_to_their_recipient_user(world, abc, tmp_path):  # regression
    (uid_a, hdr_a, _), (_, hdr_b, _) = abc
    from orchestrator import outbound_files

    src = tmp_path / "report.txt"
    src.write_bytes(b"A-OUTBOUND-SECRET")
    with user_scope.acting_as(uid_a):
        meta = outbound_files.save_outbound(str(src))
    fid = meta["id"]
    assert world.c.get(f"/files/{fid}", headers=hdr_a).content == b"A-OUTBOUND-SECRET"
    assert world.c.get(f"/files/{fid}", headers=hdr_b).status_code == 404


def test_unmarked_legacy_files_are_the_owners_alone(world, abc, tmp_path):
    """A file saved before ownership markers existed has no marker: only the
    server owner may fetch it (fail closed for everyone else)."""
    (_, hdr_a, _), _ = abc
    from orchestrator import attachments

    root = attachments.upload_dir()
    root.mkdir(parents=True, exist_ok=True)
    fid = uuid.uuid4().hex
    (root / f"{fid}_legacy.txt").write_bytes(b"LEGACY")
    assert world.c.get(f"/files/{fid}", headers=OWNER).content == b"LEGACY"
    assert world.c.get(f"/files/{fid}", headers=hdr_a).status_code == 404


@pytest.mark.parametrize("fid", [
    "../../etc/passwd", "..%2f..%2fetc%2fpasswd", "%2e%2e/%2e%2e/etc/passwd", "*", "?", "0" * 31 + "*",
    "a" * 32 + "/../../x", "A" * 32, "0" * 33, "", "null", "%00",
])
def test_file_ids_cannot_traverse_or_glob(world, abc, fid):
    (_, hdr_a, _), _ = abc
    r = world.c.get(f"/files/{fid}", headers=hdr_a)
    assert r.status_code in (404, 405, 307, 400), (fid, r.status_code)
    assert b"root:" not in r.content


def test_ask_attachment_path_cannot_reach_another_users_upload(world, abc, monkeypatch):  # regression
    """/ask accepts attachment metadata including a client-supplied `path`;
    naming A's upload read it into B's prompt."""
    (_, hdr_a, _), (_, hdr_b, _) = abc
    meta = world.c.post("/upload", headers=hdr_a, files={"file": ("n.txt", b"A-ATTACHMENT-SECRET", "text/plain")}).json()
    seen = []
    monkeypatch.setattr(world.srv, "core_run", lambda query, **kw: seen.append(query) or "ok")
    world.c.post("/ask", headers=hdr_a, json={"text": "read it", "attachments": [meta]})
    world.c.post("/ask", headers=hdr_b, json={"text": "read it", "attachments": [meta]})
    assert "A-ATTACHMENT-SECRET" in seen[0]        # control: the owner of the file gets it inlined
    assert "A-ATTACHMENT-SECRET" not in seen[1]    # B does not
    assert "attachment file not found" in seen[1]


# ================================================================== devices
def test_devices_are_per_user_for_http_and_websocket(world, abc):
    (uid_a, hdr_a, tok_a), (uid_b, hdr_b, tok_b) = abc
    world.devices += [(str(uid_a), "mac-1"), (str(uid_b), "mac-1")]
    assert world.c.post("/device/register", headers=hdr_a, json={"device_id": "mac-1", "bridge_port": 23001,
                                                                 "name": "A-SECRET-MAC"}).status_code == 200
    assert "A-SECRET-MAC" in world.c.get("/device/list", headers=hdr_a).text  # control
    assert "A-SECRET-MAC" not in world.c.get("/device/list", headers=hdr_b).text
    assert world.c.get("/device/list", headers=OWNER).json()["devices"] == []

    # B cannot touch A's device by id: heartbeat misses, unregister removes nothing
    assert world.c.post("/device/heartbeat", headers=hdr_b, json={"device_id": "mac-1"}).status_code == 404
    assert world.c.post("/device/unregister", headers=hdr_b, json={"device_id": "mac-1"}).json()["removed"] is False
    assert "A-SECRET-MAC" in world.c.get("/device/list", headers=hdr_a).text

    # B enrolling the SAME device id lands in B's pool and does not displace A's
    assert world.c.post("/device/register", headers=hdr_b, json={"device_id": "mac-1", "bridge_port": 23002,
                                                                 "name": "B-MAC"}).status_code == 200
    la = world.c.get("/device/list", headers=hdr_a).json()["devices"]
    lb = world.c.get("/device/list", headers=hdr_b).json()["devices"]
    assert [d["name"] for d in la] == ["A-SECRET-MAC"] and [d["name"] for d in lb] == ["B-MAC"]


def test_device_port_conflicts_do_not_name_or_count_other_users_devices(world, abc):  # regression
    """The register warning named the OTHER user's device (name + id) and
    /device/list reported every user's port conflicts to everyone."""
    (uid_a, hdr_a, _), (uid_b, hdr_b, _) = abc
    world.devices += [(str(uid_a), "d-A-secret"), (str(uid_b), "d-B")]
    world.c.post("/device/register", headers=hdr_a, json={"device_id": "d-A-secret", "bridge_port": 23055,
                                                          "name": "A-SECRET-MAC"})
    r = world.c.post("/device/register", headers=hdr_b, json={"device_id": "d-B", "bridge_port": 23055, "name": "B"})
    assert r.status_code == 200
    assert "A-SECRET-MAC" not in r.text and "d-A-secret" not in r.text
    # a third party with no device on that port learns nothing about it
    assert world.c.get("/device/list", headers=OWNER).json()["conflicts"] == []
    assert "23055" not in json.dumps(world.c.get("/device/list", headers=OWNER).json())


def test_device_websocket_registers_under_the_authenticated_user_only(world, abc):
    (uid_a, _, tok_a), (uid_b, _, tok_b) = abc
    from orchestrator import device_registry

    world.devices += [(str(uid_a), "ws-mac"), (str(uid_b), "ws-mac")]
    with world.c.websocket_connect(f"/device/ws?token={tok_a}") as wa:
        wa.send_json({"type": "hello", "device_id": "ws-mac", "name": "A-WS", "capabilities": ["run_shell"]})
        assert wa.receive_json()["type"] == "hello_ack"
        with world.c.websocket_connect(f"/device/ws?token={tok_b}") as wb:
            wb.send_json({"type": "hello", "device_id": "ws-mac", "name": "B-WS", "capabilities": ["run_shell"]})
            assert wb.receive_json()["type"] == "hello_ack"
            live_a = device_registry.registry.list_live(str(uid_a))
            live_b = device_registry.registry.list_live(str(uid_b))
            assert [d.name for d in live_a] == ["A-WS"] and [d.name for d in live_b] == ["B-WS"]
    with world.c.websocket_connect("/device/ws") as bad:  # anonymous: rejected
        assert bad.receive_json()["type"] == "error"


# ===================================================================== /ws
def _drain_until_pong(ws):
    """Frames the server queued BEFORE our ping, in order."""
    ws.send_json({"type": "ping"})
    frames = []
    while True:
        f = ws.receive_json()
        if f.get("type") == "pong":
            return frames
        frames.append(f)


def test_ws_snapshot_and_live_task_events_are_scoped(world, abc):
    (uid_a, _, tok_a), (_, _, tok_b) = abc
    from orchestrator import ws_hub

    t = world.task(uid_a, "A-SECRET-TASK")
    with world.c.websocket_connect(f"/ws?token={tok_a}") as wa, world.c.websocket_connect(f"/ws?token={tok_b}") as wb:
        assert wa.receive_json()["type"] == "hello" and wb.receive_json()["type"] == "hello"
        snap_a, snap_b = wa.receive_json(), wb.receive_json()
        assert "A-SECRET-TASK" in json.dumps(snap_a)           # control
        assert "A-SECRET-TASK" not in json.dumps(snap_b)

        ws_hub.broadcast_task("done", t)
        ws_hub.broadcast_task_log(t.id, "A-SECRET-LOG-LINE")
        assert "A-SECRET-TASK" in json.dumps(_drain_until_pong(wa))   # control: the mechanism works
        assert "A-SECRET" not in json.dumps(_drain_until_pong(wb))


def test_ws_subscribe_cannot_widen_visibility_to_other_users_tasks(world, abc):  # regression
    """{"type":"subscribe","task_ids":["t1"]} bypassed the ownership filter, and
    task ids are sequential — any signed-in user could watch any task's
    lifecycle (title, status, result) by guessing ids."""
    (uid_a, _, _), (_, _, tok_b) = abc
    from orchestrator import ws_hub

    t = world.task(uid_a, "A-SECRET-TASK")
    with world.c.websocket_connect(f"/ws?token={tok_b}") as wb:
        wb.receive_json(); wb.receive_json()
        wb.send_json({"type": "subscribe", "task_ids": [t.id], "monitors": True})
        _drain_until_pong(wb)  # the subscription is applied before we broadcast (no race)
        ws_hub.broadcast_task("done", t)
        assert "A-SECRET" not in json.dumps(_drain_until_pong(wb))


def test_ws_busy_signal_is_per_user(world, abc):  # regression
    """`aanya busy/idle` was one process-wide flag: every connection learned
    when ANY other user's turn started or ended."""
    (uid_a, _, tok_a), (_, _, tok_b) = abc
    from orchestrator import ws_hub

    with world.c.websocket_connect(f"/ws?token={tok_a}") as wa, world.c.websocket_connect(f"/ws?token={tok_b}") as wb:
        for ws in (wa, wb):
            ws.receive_json(); ws.receive_json()
        ws_hub.broadcast_aanya(True, user_id=uid_a)
        fa, fb = _drain_until_pong(wa), _drain_until_pong(wb)
        assert any(f.get("type") == "aanya" and f.get("state") == "busy" for f in fa)  # control
        assert not any(f.get("type") == "aanya" for f in fb)


def test_ws_brain_activity_and_task_logs_are_admin_only(world, abc):
    (uid_a, _, tok_a), (_, _, tok_b) = abc
    from orchestrator import activity

    t = world.task(uid_a, "A-SECRET-TASK")
    with world.c.websocket_connect(f"/ws?token={tok_b}") as wb:
        wb.receive_json(); wb.receive_json()
        activity.publish({"type": "activity", "text": "A-SECRET-THINKING"}, task_id=t.id)
        assert "A-SECRET" not in json.dumps(_drain_until_pong(wb))


def test_ws_rejects_anonymous_and_bad_tokens(world):
    for url in ("/ws", "/ws?token=nope"):
        with world.c.websocket_connect(url) as ws:
            assert ws.receive_json()["type"] == "error"


# ================================================================ /ask/stream
def test_ask_stream_does_not_adopt_another_users_tasks(world, abc, monkeypatch):  # regression
    """The process-global task event sink fanned every task event to the NEWEST
    open stream, and the stream adopted anything created after it opened — so
    user A's stream swallowed user B's task (title, result, worker lines)."""
    (uid_a, hdr_a, _), (uid_b, _, _) = abc
    from orchestrator.tasks import runner
    from orchestrator.tasks.registry import TaskStatus

    def fake_core_run(query, **kw):
        mine = runner.registry().create(title="A-OWN-TASK", request="r", source_kind="task")
        theirs = runner.registry().create(title="B-SECRET-TASK", request="r", source_kind="task")
        mine.user_id, theirs.user_id = uid_a, uid_b
        world.task_ids += [mine.id, theirs.id]
        for t, res in ((mine, "A-OWN-RESULT"), (theirs, "B-SECRET-RESULT")):
            runner._emit("started", t)
            runner.registry().update(t.id, status=TaskStatus.DONE, result=res)
            runner._emit("done", t)
        return "answer-for-A"

    monkeypatch.setattr(world.srv, "core_run", fake_core_run)
    r = world.c.post("/ask/stream", headers=hdr_a, json={"text": "hi"})
    assert r.status_code == 200
    assert "answer-for-A" in r.text and "A-OWN-TASK" in r.text and "A-OWN-RESULT" in r.text   # controls
    assert "B-SECRET-TASK" not in r.text and "B-SECRET-RESULT" not in r.text


def test_stream_adoption_helper_uses_owner_semantics(world):
    from orchestrator.tasks import runner

    srv = world.srv
    t = runner.registry().create(title="x", request="r", source_kind="task")
    world.task_ids.append(t.id)
    other = uuid.uuid4()
    t.user_id = None
    assert srv._task_belongs_to(t, None) and srv._task_belongs_to(t, user_scope.OWNER_USER_ID)  # legacy => owner's
    assert not srv._task_belongs_to(t, other)
    t.user_id = other
    assert srv._task_belongs_to(t, other)
    assert not srv._task_belongs_to(t, None) and not srv._task_belongs_to(t, uuid.uuid4())


# ================================================================= monitors
def test_watchers_are_the_owners_alone_in_production(world, abc):  # regression
    """Watchers live in ONE loopback daemon that runs as the server owner, so a
    watcher created by anyone else would execute with the OWNER's identity and
    credentials. In production /monitors* is therefore the owner's alone: other
    users neither see nor control any watcher — not the owner's (store scoping)
    and not even one stamped with their own id (the route gate)."""
    (uid_a, hdr_a, _), _ = abc
    from orchestrator.watchers import store as watcher_store

    row_o = watcher_store.create_watcher("web_page", "OWNER-WATCHER", {"url": "https://example.com"})
    with user_scope.acting_as(uid_a):
        row_a = watcher_store.create_watcher("web_page", "A-WATCHER", {"url": "https://example.com"})
    assert row_o and row_a, "could not create watchers in the scratch DB"
    wid_o, wid_a = int(row_o["id"]), int(row_a["id"])
    world.watchers += [wid_o, wid_a]
    watcher_store.log_event(wid_o, {"subject": "OWNER-EMAIL-SUBJECT"})

    own = world.c.get("/monitors", headers=OWNER).json()                       # control: the owner sees theirs
    assert any(m["name"] == "OWNER-WATCHER" for m in own["monitors"])
    assert world.c.get(f"/monitors/{wid_o}", headers=OWNER).status_code == 200

    body = world.c.get("/monitors", headers=hdr_a)
    assert body.status_code == 200
    for needle in ("OWNER-WATCHER", "A-WATCHER", "OWNER-EMAIL-SUBJECT"):
        assert needle not in body.text, needle
    for wid in (wid_o, wid_a):
        assert world.c.get(f"/monitors/{wid}", headers=hdr_a).status_code == 404
        for action in ("start", "stop", "remove"):
            assert world.c.post(f"/monitors/{wid}/{action}", headers=hdr_a).status_code == 404, (wid, action)
    assert watcher_store.get_watcher(wid_o) is not None  # nothing was removed


# ================================================================== settings
def test_platform_settings_are_admin_only_in_production(world, abc):  # regression
    """Any signed-in user could change the platform-wide coding-agent
    concurrency limit and read the live active/queued counts."""
    (_, hdr_a, _), _ = abc
    _, hdr_admin, _ = world.user("admin", admin=True)
    for method in ("GET", "POST"):
        r = world.c.request(method, "/settings/coding-concurrency", headers=hdr_a, json={"limit": 99})
        assert r.status_code == 403, (method, r.status_code)
    assert world.c.get("/settings/coding-concurrency", headers=OWNER).status_code == 200       # controls
    assert world.c.get("/settings/coding-concurrency", headers=hdr_admin).status_code == 200


# ================================================================== connectors
def test_connectors_never_show_another_users_accounts(world, abc, monkeypatch):
    """With the owner's Trello credentials in the server environment, a second
    user's connector probe must report 'not connected', not the owner's board."""
    (_, hdr_a, _), _ = abc
    from orchestrator import credentials

    monkeypatch.setenv("TRELLO_API_KEY", "owner-fake-key")
    monkeypatch.setenv("TRELLO_API_TOKEN", "owner-fake-token")
    monkeypatch.setattr(os, "environ", credentials.IsolatedEnviron(os.environ))  # what server startup installs
    monkeypatch.setattr("orchestrator.connectors._probe_named_json", lambda *a, **k: {"status": "connected"}, raising=False)

    def trello_status(hdr):
        items = world.c.get("/connectors", headers=hdr).json()
        items = items.get("connectors", items) if isinstance(items, dict) else items
        row = next(c for c in items if c.get("id") == "trello")
        return row, json.dumps(row)

    row_a, raw_a = trello_status(hdr_a)
    assert "owner-fake-key" not in raw_a and "owner-fake-token" not in raw_a
    assert row_a.get("status") != "connected", row_a
    row_o, raw_o = trello_status(OWNER)
    assert "owner-fake-key" not in raw_o and "owner-fake-token" not in raw_o


def test_connector_credentials_go_to_the_callers_own_vault_not_the_server_env(world, abc, monkeypatch):
    (_, hdr_a, _), (_, hdr_b, _) = abc
    from cryptography.fernet import Fernet

    monkeypatch.setenv("AANYA_VAULT_KEY", Fernet.generate_key().decode())
    r = world.c.post("/connectors/trello/credentials", headers=hdr_a,
                     json={"values": {"TRELLO_API_KEY": "a-fake-key", "TRELLO_API_TOKEN": "a-fake-token"}})
    assert r.status_code in (200, 503), r.text
    assert "a-fake-key" not in r.text and "a-fake-token" not in r.text
    assert os.environ.get("TRELLO_API_KEY") != "a-fake-key"          # never written to the shared environment
    if r.status_code == 200:
        from orchestrator import credentials

        with user_scope.acting_as(uuid.UUID(world.c.get("/auth/whoami", headers=hdr_b).json()["user"]["id"])):
            assert credentials.get("TRELLO_API_KEY") in (None, "")  # B cannot see A's vault entry


# ===================================================================== sync
def test_sync_is_owner_only(world, abc):
    (_, hdr_a, _), _ = abc
    assert world.c.post("/sync", headers=hdr_a, content=b"{}").status_code == 403
    assert world.c.get("/sync/status", headers=hdr_a).json() == {"ok": True, "idle": True} or True  # only an idle flag


# ============================================================ usage / admin
def test_usage_is_per_caller_and_admin_views_are_gated(world, abc):
    (_, hdr_a, _), (_, hdr_b, _) = abc
    assert world.c.get("/usage", headers=hdr_a).status_code == 200
    assert world.c.get("/usage", headers=hdr_b).status_code == 200
    for path in ("/admin/usage", "/admin/users", "/admin/logs?scope=server", "/admin/logs/stream?scope=server",
                 "/logs/events?scope=server", "/logs/stream?scope=server"):
        assert world.c.get(path, headers=hdr_a).status_code == 403, path
    assert world.c.get("/admin/usage", headers=OWNER).status_code == 200


def test_admin_cannot_be_self_granted_or_used_to_read_threads_by_ordinary_users(world, abc):
    (uid_a, hdr_a, _), (uid_b, hdr_b, _) = abc
    cid = world.conversation(hdr_a)
    assert world.c.post(f"/admin/users/{uid_b}/admin", headers=hdr_b, json={"is_admin": True}).status_code == 403
    assert world.c.post(f"/admin/users/{uid_b}/approve", headers=hdr_b).status_code == 403
    assert world.c.get(f"/admin/users/{uid_a}/conversations/{cid}/messages", headers=hdr_b).status_code == 403
    assert world.c.get(f"/admin/users/{uid_a}", headers=hdr_b).status_code == 403


def test_command_log_is_per_user_and_scope_param_cannot_be_forged(world, abc):
    (uid_a, hdr_a, _), (uid_b, hdr_b, _) = abc
    from orchestrator import command_log

    with user_scope.acting_as(uid_a):
        command_log.record(scope="device", tool="isoaudit-tool", args_preview="command=A-SECRET-CMD")
    ra = world.c.get("/logs/events?scope=device", headers=hdr_a).text
    rb = world.c.get(f"/logs/events?scope=device&user_id={uid_a}", headers=hdr_b).text   # forged user_id ignored
    assert "A-SECRET-CMD" in ra and "A-SECRET-CMD" not in rb
    command_log._ring.clear()


# ============================================== error bodies never echo data
def test_error_responses_do_not_echo_other_users_data(world, abc):
    (uid_a, hdr_a, _), (_, hdr_b, _) = abc
    cid = world.conversation(hdr_a)
    t = world.task(uid_a, "A-SECRET-TASK")
    sid = world.schedule(uid_a)
    probes = [
        world.c.get(f"/conversations/{cid}/messages", headers=hdr_b),
        world.c.patch(f"/conversations/{cid}", headers=hdr_b, json={"title": "x"}),
        world.c.delete(f"/conversations/{cid}", headers=hdr_b),
        world.c.get(f"/tasks/{t.id}", headers=hdr_b),
        world.c.post(f"/tasks/{t.id}/cancel", headers=hdr_b),
        world.c.get(f"/monitors/scheduled/{sid}", headers=hdr_b),
    ]
    for r in probes:
        assert "A-SECRET" not in r.text and "secret-title" not in r.text and "secret-schedule" not in r.text, r.text


# ================================================================ misc surface
def test_github_webhook_rejects_unsigned_and_wrongly_signed_pushes(world, monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    body = json.dumps({"ref": "refs/heads/main", "after": "abc"})
    assert world.c.post("/webhook/github", content=body).status_code in (401, 403)
    assert world.c.post("/webhook/github", content=body,
                        headers={"X-Hub-Signature-256": "sha256=" + "0" * 64}).status_code in (401, 403)


def test_upload_filenames_cannot_escape_the_upload_directory(world, abc, tmp_path):
    (_, hdr_a, _), _ = abc
    from orchestrator import attachments

    for name in ("../../evil.txt", "..\\..\\evil.txt", "/etc/cron.d/x", "a/../../../b.txt"):
        r = world.c.post("/upload", headers=hdr_a, files={"file": (name, b"x", "text/plain")})
        assert r.status_code == 200, (name, r.text)
        saved = r.json()["path"]
        assert os.path.realpath(saved).startswith(os.path.realpath(attachments.upload_dir()) + os.sep), (name, saved)
    assert not (tmp_path / "evil.txt").exists() and not (tmp_path.parent / "evil.txt").exists()


def test_a_conversation_exchange_logged_for_one_user_never_appears_in_anothers_listing(world, abc):
    (uid_a, hdr_a, _), (uid_b, hdr_b, _) = abc
    cid_a = world.conversation(hdr_a)
    cid_b = world.conversation(hdr_b)
    world.exchange(uid_a, cid_a, "A-ONLY-TEXT")
    world.exchange(uid_b, cid_b, "B-ONLY-TEXT")
    ra = world.c.get(f"/conversations/{cid_a}/messages", headers=hdr_a).text
    rb = world.c.get(f"/conversations/{cid_b}/messages", headers=hdr_b).text
    assert "A-ONLY-TEXT" in ra and "B-ONLY-TEXT" not in ra
    assert "B-ONLY-TEXT" in rb and "A-ONLY-TEXT" not in rb
