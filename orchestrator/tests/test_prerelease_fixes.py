"""Pre-release server fixes before switching the live box to production.

Each section is one fix; DB-backed tests use the real (scratch) Postgres and
skip cleanly when it is not reachable. Every row created here carries a
unique tag and is removed in teardown.
"""

from __future__ import annotations

import importlib
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from orchestrator import auth_store, device_link, user_scope
from orchestrator.device_registry import registry as global_registry

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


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


requires_db = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


@pytest.fixture(autouse=True)
def _fresh_owner_cache():
    user_scope.clear_owner_cache()
    yield
    user_scope.clear_owner_cache()


@pytest.fixture
def created_emails():
    emails: list[str] = []
    yield emails
    if not emails or not _db_available():
        return
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute("DELETE FROM users WHERE lower(email) = ANY(%s)", ([e.lower() for e in emails],))
        conn.commit()


def _make_user(emails: list[str], tag: str, *, active: bool = True):
    email = f"prerel-{tag}-{uuid.uuid4().hex[:10]}@example.com"
    emails.append(email)
    user = auth_store.create_user(email, "hunter2222", display_name=tag)
    uid = user["id"]
    if active:
        assert auth_store.set_user_status(uid, "active") is not None
    token = None
    if active:
        token, _ = auth_store.create_session(uid)
    return uid, email, token


# ===================================================================== 1. owner by email


def test_is_owner_without_owner_emails_never_touches_the_store(monkeypatch):
    monkeypatch.delenv("AANYA_OWNER_EMAILS", raising=False)
    called = []
    monkeypatch.setattr(auth_store, "user_ids_for_emails", lambda e: called.append(e) or frozenset())
    assert user_scope.is_owner(user_scope.OWNER_USER_ID) is True
    assert user_scope.is_owner(uuid.uuid4()) is False
    assert user_scope.is_owner(None) is False
    assert called == []


def test_owner_email_lookup_is_cached(monkeypatch):
    uid = uuid.uuid4()
    calls = []

    def lookup(emails):
        calls.append(set(emails))
        return frozenset({uid})

    monkeypatch.setenv("AANYA_OWNER_EMAILS", " Boss@Example.com , other@x.com ")
    monkeypatch.setattr(auth_store, "user_ids_for_emails", lookup)
    for _ in range(50):
        assert user_scope.is_owner(uid) is True
        assert user_scope.is_owner(uuid.uuid4()) is False
    assert calls == [{"boss@example.com", "other@x.com"}]


def test_owner_email_store_outage_keeps_last_answer_and_fails_closed(monkeypatch):
    uid = uuid.uuid4()
    monkeypatch.setenv("AANYA_OWNER_EMAILS", "boss@example.com")
    monkeypatch.setattr(auth_store, "user_ids_for_emails", lambda e: None)
    assert user_scope.is_owner(uid) is False  # never resolved: fail closed
    monkeypatch.setattr(auth_store, "user_ids_for_emails", lambda e: frozenset({uid}))
    user_scope.clear_owner_cache()
    assert user_scope.is_owner(uid) is True
    # cache expires while the store is down: the last good answer stands
    monkeypatch.setattr(auth_store, "user_ids_for_emails", lambda e: None)
    monkeypatch.setattr(user_scope, "_OWNER_IDS_TTL_S", 0.0)
    assert user_scope.is_owner(uid) is True


def test_is_owner_identity_is_only_the_pseudo_user(monkeypatch):
    uid = uuid.uuid4()
    monkeypatch.setenv("AANYA_OWNER_EMAILS", "boss@example.com")
    monkeypatch.setattr(auth_store, "user_ids_for_emails", lambda e: frozenset({uid}))
    assert user_scope.is_owner(uid) is True
    assert user_scope.is_owner_identity(uid) is False
    assert user_scope.is_owner_identity(user_scope.OWNER_USER_ID) is True


def test_listed_account_keeps_its_own_data_scope(monkeypatch):
    uid = uuid.uuid4()
    monkeypatch.setenv("AANYA_OWNER_EMAILS", "boss@example.com")
    monkeypatch.setattr(auth_store, "user_ids_for_emails", lambda e: frozenset({uid}))
    with user_scope.acting_as(uid):
        clause, params = user_scope.scope_clause()
    assert clause == "user_id = %s" and params == (uid,)  # never the NULL/owner scope


def test_listed_account_gets_owner_powers_in_production(monkeypatch):
    uid = uuid.uuid4()
    stranger = uuid.uuid4()
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setenv("AANYA_OWNER_EMAILS", "boss@example.com")
    monkeypatch.setattr(auth_store, "user_ids_for_emails", lambda e: frozenset({uid}))
    from orchestrator import credentials, quota
    from orchestrator.tools import policy

    with user_scope.acting_as(uid):
        assert policy.enforced() is False
        assert credentials.user_root() == credentials._aanya_root()
    with user_scope.acting_as(stranger):
        assert policy.enforced() is True
        assert credentials.user_root() != credentials._aanya_root()
    assert quota.is_exempt(uid) is True


def test_credentials_view_does_not_recurse_through_is_owner(monkeypatch):
    """The production environ view asks is_owner() on every read, and
    resolving the email list reads the environment: must not recurse."""
    uid = uuid.uuid4()
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setenv("AANYA_OWNER_EMAILS", "boss@example.com")
    monkeypatch.setenv("SOME_INTEGRATION_API_KEY", "owner-secret")

    def lookup(emails):
        os.environ.get("DATABASE_URL")  # what the real lookup does
        os.environ.get("AANYA_OWNER_EMAILS")
        return frozenset({uid})

    monkeypatch.setattr(auth_store, "user_ids_for_emails", lookup)
    from orchestrator import credentials

    view = credentials.IsolatedEnviron(dict(os.environ))
    with user_scope.acting_as(uid):
        assert view.get("SOME_INTEGRATION_API_KEY") == "owner-secret"


def test_file_access_is_shared_between_owner_identities(tmp_path, monkeypatch):
    from orchestrator import file_access

    uid = uuid.uuid4()
    stranger = uuid.uuid4()
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setenv("AANYA_OWNER_EMAILS", "boss@example.com")
    monkeypatch.setattr(auth_store, "user_ids_for_emails", lambda e: frozenset({uid}))
    monkeypatch.setattr(file_access, "_ROOT", tmp_path)
    owner_file, user_file = "a" * 32, "b" * 32
    (tmp_path / owner_file).write_text(str(user_scope.OWNER_USER_ID))
    (tmp_path / user_file).write_text(str(stranger))
    with user_scope.acting_as(uid):
        assert file_access.may_access(owner_file) is True
        assert file_access.may_access(user_file) is False
        assert file_access.may_access("c" * 32) is True  # unmarked legacy = owner's
    with user_scope.acting_as(stranger):
        assert file_access.may_access(owner_file) is False
        assert file_access.may_access(user_file) is True
        assert file_access.may_access("c" * 32) is False


@requires_db
def test_owner_email_resolves_against_the_users_table(monkeypatch, created_emails, client):
    c, _srv = client
    uid, email, token = _make_user(created_emails, "owner")
    p_uid, p_email, _ = _make_user(created_emails, "pending", active=False)
    monkeypatch.setenv("AANYA_OWNER_EMAILS", f"{email.upper()},{p_email}")
    user_scope.clear_owner_cache()
    assert user_scope.is_owner(uid) is True
    assert user_scope.is_owner(p_uid) is False  # not active: never an owner
    r = c.get("/auth/whoami", headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": "10.7.0.1"})
    assert r.status_code == 200, r.text
    assert r.json()["is_owner"] is True
    assert r.json()["user"]["is_admin"] is True
    resolved = auth_store.resolve_session(token)
    assert resolved.is_owner is True and resolved.is_admin is True
    assert resolved.user_id == uid  # data still keyed by the account itself


# ===================================================================== 3. device link race


class _FakeLink:
    def __init__(self):
        self.failed = []

    def fail_all_pending(self, msg):
        self.failed.append(msg)


def test_unregister_with_a_stale_link_keeps_the_new_one():
    device_link.hub.clear()
    old, new = _FakeLink(), _FakeLink()
    device_link.hub.register("u1", "mac", old)
    device_link.hub.register("u1", "mac", new)  # Mac reconnected
    assert device_link.hub.unregister("u1", "mac", old) is False
    assert device_link.hub.get("u1", "mac") is new
    assert device_link.hub.unregister("u1", "mac", new) is True
    assert device_link.hub.get("u1", "mac") is None
    device_link.hub.clear()


def test_reconnected_mac_survives_the_old_socket_closing(client, monkeypatch):
    c, _srv = client
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    global_registry.clear()
    device_link.hub.clear()
    uid = str(user_scope.OWNER_USER_ID)
    hello = {"type": "hello", "device_id": "mac-race", "name": "Mac", "platform": "darwin",
             "capabilities": ["run_shell"]}
    try:
        old = c.websocket_connect("/device/ws", headers=GOOD).__enter__()
        old.send_json(hello)
        assert old.receive_json()["type"] == "hello_ack"
        with c.websocket_connect("/device/ws", headers=GOOD) as new:
            new.send_json(hello)
            assert new.receive_json()["type"] == "hello_ack"
            new_link = device_link.hub.get(uid, "mac-race")
            old.__exit__(None, None, None)  # the OLD socket closes after the reconnect
            deadline = time.monotonic() + 1  # let the old socket's cleanup run
            while time.monotonic() < deadline:
                time.sleep(0.05)
            assert device_link.hub.get(uid, "mac-race") is new_link
            assert [d.device_id for d in global_registry.list_live(uid)] == ["mac-race"]
        assert device_link.hub.get(uid, "mac-race") is None  # the new one's own close cleans up
    finally:
        global_registry.clear()
        device_link.hub.clear()


# ===================================================================== 4. store outage ≠ signed out


def test_session_lookup_during_store_outage_is_503_not_401(client, monkeypatch):
    c, _srv = client

    def down(_token):
        raise auth_store.StoreUnavailable("down")

    monkeypatch.setattr(auth_store, "resolve_session", down)
    r = c.get("/tasks", headers={"Authorization": "Bearer some-session-token", "X-Forwarded-For": "10.7.0.2"})
    assert r.status_code == 503
    assert "sign-in" in r.text
    # master token still works with the store down
    assert c.get("/tasks", headers={**GOOD, "X-Forwarded-For": "10.7.0.2"}).status_code == 200


def test_resolve_session_raises_on_a_query_failure(monkeypatch):
    class _Conn:
        def cursor(self):
            raise RuntimeError("server closed the connection unexpectedly")

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost:1/none")
    monkeypatch.setattr(auth_store, "_connect", lambda: _Conn())
    with pytest.raises(auth_store.StoreUnavailable):
        auth_store.resolve_session("tok")
    monkeypatch.setattr(auth_store, "_connect", lambda: None)
    with pytest.raises(auth_store.StoreUnavailable):
        auth_store.resolve_session("tok")
    monkeypatch.delenv("DATABASE_URL")
    assert auth_store.resolve_session("tok") is None  # no store configured: a plain miss


def test_middleware_and_auth_disagreeing_is_503_never_unbound(client, monkeypatch):
    """The middleware saw the store down (unbound = owner) but the auth
    dependency then resolved a real user: refuse rather than run as owner."""
    c, _srv = client
    stranger = auth_store.ResolvedUser(
        user_id=uuid.uuid4(), email="x@y.z", display_name="x", status="active",
        is_owner=False, auth_method="session",
    )
    calls = {"n": 0}

    def flaky(_token):
        calls["n"] += 1
        if calls["n"] == 1:
            raise auth_store.StoreUnavailable("blip")
        return stranger

    monkeypatch.setattr(auth_store, "resolve_session", flaky)
    r = c.get("/tasks", headers={"Authorization": "Bearer sess", "X-Forwarded-For": "10.7.0.3"})
    assert r.status_code == 503


def test_unknown_session_is_still_401(client, monkeypatch):
    c, _srv = client
    monkeypatch.setattr(auth_store, "resolve_session", lambda _t: None)
    r = c.get("/tasks", headers={"Authorization": "Bearer nope", "X-Forwarded-For": "10.7.0.4"})
    assert r.status_code == 401


# ===================================================================== 5. schedules snapshot scope


@requires_db
def test_schedules_snapshot_run_counts_are_user_scoped(created_emails):
    from orchestrator.schedules import store as sstore
    from orchestrator.tasks import store as ts

    from .test_tasks_store import _FAKE_PID_BASE

    pid = _FAKE_PID_BASE + 91
    title = f"zz-prerel-sched-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    uid, _email, _tok = _make_user(created_emails, "sched")
    other = uuid.uuid4()
    with user_scope.acting_as(uid):
        sid = sstore.create(title=title, request="r", kind="interval",
                            spec={"seconds": 600}, next_run_at=None)
        assert sid
    try:
        with user_scope.acting_as(other):  # another user's run of a same-titled schedule
            ts.upsert(pid=pid, local_id="t1", source=f"schedule:t1:{title}", title=title,
                      request="r", status="done", result="LEAKED other user's result")
        with user_scope.acting_as(uid):
            ts.upsert(pid=pid, local_id="t2", source=f"schedule:t2:{title}", title=title,
                      request="r", status="done", result="mine")
            snap = sstore.schedules_snapshot()
        assert snap["ok"] is True
        assert snap["run_counts"][sid] == 1
        assert snap["latest_runs"][sid]["summary"] == "mine"
    finally:
        import psycopg

        with user_scope.acting_as(uid):
            sstore.cancel(sid)
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("DELETE FROM tasks WHERE pid = %s", (pid,))
            conn.commit()


# ===================================================================== 6. per-stream task events


def _task(tid: str, **kw):
    base = dict(id=tid, title=tid, result="r", error=None, review=None, conversation_id=None,
                activity=[], source_kind="task", user_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_listeners_do_not_replace_each_other():
    from orchestrator.tasks import runner

    got_a, got_b = [], []
    ha = runner.add_event_listener(lambda k, t, d="": got_a.append((k, t.id)))
    hb = runner.add_event_listener(lambda k, t, d="": got_b.append((k, t.id)))
    runner.remove_event_listener(ha)  # stream A ends first
    runner._emit("done", _task("tb"), "")
    runner.remove_event_listener(hb)
    runner._emit("done", _task("tc"), "")
    assert got_a == [] and got_b == [("done", "tb")]


def test_bad_listener_does_not_starve_others():
    from orchestrator.tasks import runner

    got = []
    h1 = runner.add_event_listener(lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    h2 = runner.add_event_listener(lambda k, t, d="": got.append(t.id))
    try:
        runner._emit("done", _task("t9"), "")
    finally:
        runner.remove_event_listener(h1)
        runner.remove_event_listener(h2)
    assert got == ["t9"]


def test_overlapping_streams_each_keep_their_task_events(client, monkeypatch):
    """Stream A ends while stream B is still running: B must still receive
    its own background task's events (the old single-sink swap dropped them)."""
    c, srv = client
    b_started = threading.Event()
    a_finished = threading.Event()

    def fake_run(text, **kw):
        if text == "A":
            assert b_started.wait(10)
            return "answer A"
        b_started.set()
        assert a_finished.wait(10)
        srv.task_runner._emit("started", _task("tB"), "")
        srv.task_runner._emit("done", _task("tB", result="B result"), "")
        return "answer B"

    from orchestrator.tasks import runner

    before = set(runner._listeners)      # other features listen too, for the life of the process
    monkeypatch.setattr(srv, "core_run", fake_run)
    monkeypatch.setattr(srv, "_STREAM_TAIL_SECONDS", 2, raising=False)
    # Every task is reviewed now; stub it so no live model call decides
    # whether the done event lands before the tail closes.
    monkeypatch.setattr("orchestrator.tasks.review.review", lambda req, res: ("ok", "", ""))
    bodies: dict = {}

    def run(text, ip):
        with c.stream("POST", "/ask/stream", json={"text": text},
                      headers={**GOOD, "X-Forwarded-For": ip}) as resp:
            bodies[text] = "".join(resp.iter_text())
        if text == "A":
            a_finished.set()

    ta = threading.Thread(target=run, args=("A", "10.7.1.1"))
    ta.start()
    tb = threading.Thread(target=run, args=("B", "10.7.1.2"))
    tb.start()
    ta.join(30)
    tb.join(30)
    assert "answer A" in bodies["A"] and "tB" not in bodies["A"]
    assert "answer B" in bodies["B"]
    assert '"task_id": "tB"' in bodies["B"] or '"task_id":"tB"' in bodies["B"]
    assert set(runner._listeners) == before  # both streams removed their listener


# ===================================================================== 7. plain errors for non-owners


def test_user_errors_plain_for_non_owner_in_production(monkeypatch):
    from orchestrator import user_errors

    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    exc = RuntimeError("psycopg.OperationalError: connection to server at 10.0.0.5 failed")
    with user_scope.acting_as(uuid.uuid4()):
        msg = user_errors.for_caller(exc)
    assert "psycopg" not in msg and "10.0.0.5" not in msg
    assert msg == user_errors.SERVICE_UNREACHABLE
    with user_scope.acting_as(user_scope.OWNER_USER_ID):
        assert "psycopg" in user_errors.for_caller(exc)
    monkeypatch.setenv("AANYA_DEPLOYMENT", "dev")
    with user_scope.acting_as(uuid.uuid4()):
        assert "psycopg" in user_errors.for_caller(exc)  # dev unchanged


def test_user_errors_keeps_human_quota_messages(monkeypatch):
    from orchestrator import quota, user_errors

    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    exc = quota.QuotaExceeded("You've used today's aanya allowance.")
    with user_scope.acting_as(uuid.uuid4()):
        assert user_errors.for_caller(exc) == "You've used today's aanya allowance."


def test_ask_500_is_plain_for_non_owner_and_detailed_for_owner(client, monkeypatch):
    c, srv = client
    stranger = auth_store.ResolvedUser(
        user_id=uuid.uuid4(), email="x@y.z", display_name="x", status="active",
        is_owner=False, auth_method="session",
    )
    monkeypatch.setattr(auth_store, "resolve_session", lambda t: stranger if t == "sess" else None)
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setattr(srv.ask_limits, "admit", lambda: SimpleNamespace(release=lambda: None))

    def boom(*a, **k):
        raise RuntimeError("Error code: 500 - {'error': 'internal traceback at /opt/aanya/x.py'}")

    monkeypatch.setattr(srv, "core_run", boom)
    r = c.post("/ask", json={"text": "hi"}, headers={"Authorization": "Bearer sess", "X-Forwarded-For": "10.7.2.1"})
    assert r.status_code == 500
    assert "/opt/aanya" not in r.text and "agent error" not in r.text
    r2 = c.post("/ask", json={"text": "hi"}, headers={**GOOD, "X-Forwarded-For": "10.7.2.2"})
    assert r2.status_code == 500 and "agent error" in r2.text


def test_task_error_text(monkeypatch):
    from orchestrator.tasks import runner

    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    task = SimpleNamespace(id="t1", user_id=uuid.uuid4())
    raw = runner._task_error_text(RuntimeError("KeyError: 'choices' at provider.py:88"), task)
    assert "provider.py" not in raw and raw == __import__("orchestrator.user_errors", fromlist=["x"]).TASK_FAILED
    report = "ran out of tool calls after 60 turns\n\nDONE: a\nREMAINING: b"
    assert runner._task_error_text(RuntimeError(report), task) == report
    owner_task = SimpleNamespace(id="t2", user_id=None)
    assert "provider.py" in runner._task_error_text(RuntimeError("KeyError at provider.py"), owner_task)


def test_monitors_note_hidden_from_non_owner_in_production(client, monkeypatch):
    c, srv = client
    stranger = auth_store.ResolvedUser(
        user_id=uuid.uuid4(), email="x@y.z", display_name="x", status="active",
        is_owner=False, auth_method="session",
    )
    monkeypatch.setattr(auth_store, "resolve_session", lambda t: stranger if t == "sess" else None)
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setattr(srv, "_watcher_daemon_alive", lambda: False)
    monkeypatch.setattr(srv.schedule_store, "schedules_snapshot", lambda: {
        "ok": False, "error": "psycopg.OperationalError: could not connect to 127.0.0.1:5432",
        "schedules": [], "run_counts": {}, "latest_runs": {}})
    # One watcher that should be running, so a dead daemon is worth a note
    # (with nothing to watch, a stopped daemon is normal and says nothing).
    monkeypatch.setattr(srv.watcher_store, "monitors_snapshot", lambda: {
        "ok": True, "event_counts": {}, "latest_events": {},
        "watchers": [{"id": 1, "name": "w", "type": "web_page", "status": "running",
                      "created_at": None, "last_event_at": None, "last_error": None}]})
    r = c.get("/monitors", headers={"Authorization": "Bearer sess", "X-Forwarded-For": "10.7.3.1"})
    body = r.json()
    assert r.status_code == 200
    assert "8791" not in (body["note"] or "") and "psycopg" not in (body["note"] or "")
    assert body["note"]  # still says something is wrong, in plain words
    r2 = c.get("/monitors", headers={**GOOD, "X-Forwarded-For": "10.7.3.2"})
    assert "watcher daemon is not reachable" in r2.json()["note"]


# ===================================================================== 8. interrupted learn sessions


@requires_db
def test_interrupted_learn_session_is_failed_and_reprocessable(client, tmp_path, monkeypatch):
    c, _srv = client
    from orchestrator.learn import process, store as lstore

    monkeypatch.setenv("AANYA_LEARN_DIR", str(tmp_path))
    started = []
    monkeypatch.setattr(process, "start_background", lambda sid, user_id=None: started.append(sid))
    sid = lstore.create("prerel-learn-test")
    assert sid
    try:
        lstore.update(sid, status="processing", stage="extract")
        import psycopg

        dead = 999_999  # no such pid
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("UPDATE learn_sessions SET worker_pid = %s WHERE id = %s", (dead, sid))
            conn.commit()
        (lstore.session_dir(sid)).mkdir(parents=True)
        (lstore.session_dir(sid) / process.EVENTS).write_text("{}")
        # reprocess is allowed on an orphan even before the startup sweep
        r = c.post(f"/learn/sessions/{sid}/reprocess", headers={**GOOD, "X-Forwarded-For": "10.7.4.1"})
        assert r.status_code == 200, r.text
        assert started == [sid]
        # a live processing session (this pid) still answers 409
        r = c.post(f"/learn/sessions/{sid}/reprocess", headers={**GOOD, "X-Forwarded-For": "10.7.4.1"})
        assert r.status_code == 409
        # the startup sweep fails an orphan with a plain message
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("UPDATE learn_sessions SET worker_pid = %s WHERE id = %s", (dead, sid))
            conn.commit()
        assert lstore.mark_interrupted() >= 1
        row = lstore.get(sid)
        assert row["status"] == "failed" and row["error"] == lstore.INTERRUPTED
    finally:
        lstore.delete(sid)


def test_is_orphaned_rules(monkeypatch):
    from orchestrator.learn import store as lstore

    host = lstore._host()
    assert lstore.is_orphaned({"status": "processing", "worker_pid": None}) is True
    assert lstore.is_orphaned({"status": "processing", "worker_pid": os.getpid(), "worker_host": host}) is False
    assert lstore.is_orphaned({"status": "processing", "worker_pid": 999_999, "worker_host": host}) is True
    assert lstore.is_orphaned({"status": "processing", "worker_pid": 999_999, "worker_host": "other-box"}) is False
    assert lstore.is_orphaned({"status": "learned", "worker_pid": 999_999}) is False


# ===================================================================== 9. sliding sessions


def test_renewed_expiry_rules(monkeypatch):
    monkeypatch.setattr(auth_store, "_DEFAULT_SESSION_TTL_SECONDS", 30 * 86400)
    monkeypatch.setattr(auth_store, "_SESSION_RENEW_WITHIN_SECONDS", 7 * 86400)
    monkeypatch.setattr(auth_store, "_SESSION_MAX_LIFETIME_SECONDS", 365 * 86400)
    now = datetime.now(timezone.utc)
    assert auth_store._renewed_expiry(now, now + timedelta(days=20)) is None  # far from expiry
    new = auth_store._renewed_expiry(now - timedelta(days=25), now + timedelta(days=5))
    assert new is not None and (new - now) > timedelta(days=29)
    created = now - timedelta(days=360)
    capped = auth_store._renewed_expiry(created, now + timedelta(days=2))
    assert capped is not None and abs((capped - (created + timedelta(days=365))).total_seconds()) < 2
    assert auth_store._renewed_expiry(now - timedelta(days=400), now + timedelta(days=1)) is None


@requires_db
def test_session_slides_forward_when_used_near_expiry(created_emails):
    uid, _email, _tok = _make_user(created_emails, "slide")
    token, sess = auth_store.create_session(uid, ttl_seconds=3600)  # 1h left: inside the window
    before = sess["expires_at"]
    resolved = auth_store.resolve_session(token)
    assert resolved is not None
    after = resolved.session["expires_at"]
    assert after > before + timedelta(days=1)
    # the database agrees
    again = auth_store.resolve_session(token)
    assert abs((again.session["expires_at"] - after).total_seconds()) < 1
    far_token, far = auth_store.create_session(uid)  # 30 days left: untouched
    assert abs((auth_store.resolve_session(far_token).session["expires_at"] - far["expires_at"]).total_seconds()) < 1


# ===================================================================== 11. file owner backfill


def test_backfill_collects_owners_and_conflicts():
    from orchestrator import file_access_backfill as bf

    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    f1, f2, f3, f4 = "1" * 32, "2" * 32, "3" * 32, "4" * 32
    rows = [
        (a, '{"user_attachments": [{"id": "%s", "filename": "x.png"}]}' % f1),
        (a, {"attachments": [{"id": "", "path": "/srv/out/%s_report.pdf" % f2}]}),
        (b, '{"attachments": [{"id": "%s"}], "user_attachments": [{"id": "%s"}]}' % (f3, f1)),
        (None, '{"attachments": [{"id": "%s"}]}' % f4),  # owner legacy: skipped
        (b, "not json"),
    ]
    owners, conflicts = bf.collect_owners(rows)
    assert owners == {f2: a, f3: b}
    assert conflicts == {f1}


def test_backfill_writes_missing_markers_only(tmp_path):
    from orchestrator import file_access_backfill as bf

    a = str(uuid.uuid4())
    f1, f2 = "5" * 32, "6" * 32
    (tmp_path / f2).write_text("someone-else")
    rows = [(a, '{"user_attachments": [{"id": "%s"}, {"id": "%s"}]}' % (f1, f2))]
    dry = bf.backfill(rows=rows, root=tmp_path, dry_run=True)
    assert dry["written"] == 1 and not (tmp_path / f1).exists()
    res = bf.backfill(rows=rows, root=tmp_path)
    assert res == {"referenced": 2, "written": 1, "existing": 1, "conflicts": 0, "dry_run": False}
    assert (tmp_path / f1).read_text() == a
    assert (tmp_path / f2).read_text() == "someone-else"  # never overwritten
    assert bf.backfill(rows=rows, root=tmp_path)["written"] == 0  # idempotent


@requires_db
def test_backfill_reads_real_exchanges(tmp_path):
    import json

    import psycopg

    from orchestrator import file_access_backfill as bf
    from orchestrator.logging_store import log_exchange

    uid = uuid.uuid4()
    fid = uuid.uuid4().hex
    with user_scope.acting_as(uid):
        ex = log_exchange(provider="t", model="t", query="q", response="r", source="prerel-test")
    assert ex
    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("UPDATE exchanges SET trace = %s WHERE id = %s",
                         (json.dumps({"user_attachments": [{"id": fid}]}), ex))
            conn.commit()
        res = bf.backfill(root=tmp_path)
        assert (tmp_path / fid).read_text() == str(uid)
        assert res["written"] >= 1
    finally:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("DELETE FROM exchanges WHERE id = %s", (ex,))
            conn.commit()
