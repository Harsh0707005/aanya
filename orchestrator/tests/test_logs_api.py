"""/logs/* and /admin/logs* — authz matrix, per-user isolation, SSE framing.

Mirrors test_admin_gating.py's conventions: requires_db skipif, master token,
importlib.reload(srv), authtest- emails, per-test X-Forwarded-For, teardown
that deletes exactly what it created. Seeded command_log rows carry a unique
`logtest-` tool prefix so cleanup can't touch real rows.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import command_log, user_scope

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}
PREFIX = "logtest-"


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.delenv("AANYA_ADMIN_EMAILS", raising=False)
    import orchestrator.auth_store as auth_store
    import orchestrator.server as srv

    auth_store._schema_ready = False
    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


@pytest.fixture
def created_emails():
    emails: list[str] = []
    yield emails
    if not _db_available():
        return
    import psycopg

    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                if emails:
                    cur.execute(
                        "DELETE FROM users WHERE lower(email) = ANY(%s)",
                        ([e.lower() for e in emails],),
                    )
                cur.execute("DELETE FROM command_log WHERE tool LIKE %s", (PREFIX + "%",))
            conn.commit()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _clean_ring():
    yield
    command_log._ring.clear()


def _user(c, created_emails, n: int, tag: str):
    """Sign up, approve, log in a non-admin user. Returns (user_id, headers)."""
    email = f"authtest-{tag}{uuid.uuid4().hex[:10]}@example.com"
    created_emails.append(email)
    ip = {"X-Forwarded-For": f"10.0.9.{n}"}
    r = c.post(
        "/auth/signup",
        json={"email": email, "password": "hunter2222", "display_name": tag},
        headers=ip,
    )
    uid = r.json()["user"]["id"]
    assert c.post(f"/admin/users/{uid}/approve", headers=GOOD).status_code == 200
    token = c.post(
        "/auth/login", json={"email": email, "password": "hunter2222"}, headers=ip
    ).json()["token"]
    return uid, {"Authorization": f"Bearer {token}"}


def _seed(uid: str | None, scope: str, tool: str) -> None:
    ctx = user_scope.acting_as(uuid.UUID(uid)) if uid else contextlib.nullcontext()
    with ctx:
        command_log.record(scope=scope, tool=PREFIX + tool, args_preview="command=ls")


def _tools(payload) -> list[str]:
    return [r["tool"] for r in payload["rows"] if (r.get("tool") or "").startswith(PREFIX)]


@requires_db
@pytest.mark.parametrize("path", ["/logs/events", "/admin/logs", "/logs/stream", "/admin/logs/stream"])
@pytest.mark.parametrize("scope", ["device", "server"])
def test_anonymous_is_401(client, path, scope):
    c, _ = client
    assert c.get(f"{path}?scope={scope}").status_code == 401
    assert c.get(f"{path}?scope={scope}", headers={"Authorization": "Bearer nope"}).status_code == 401


@requires_db
@pytest.mark.parametrize("path", ["/logs/events", "/admin/logs", "/logs/stream", "/admin/logs/stream"])
def test_non_admin_server_scope_is_403(client, created_emails, path):
    c, _ = client
    _, headers = _user(c, created_emails, 1, "nonadmin")
    assert c.get(f"{path}?scope=server", headers=headers).status_code == 403
    assert c.get(f"{path}?scope=server", headers=headers).json()["error"] == "admin required"


@requires_db
def test_403_is_not_bypassable_via_query_params(client, created_emails):
    c, _ = client
    uid, headers = _user(c, created_emails, 2, "bypass")
    owner = str(user_scope.OWNER_USER_ID)
    for extra in (f"&user_id={owner}", f"&user_id={uid}", "&all_users=true", "&admin=1"):
        assert c.get(f"/logs/events?scope=server{extra}", headers=headers).status_code == 403


@requires_db
def test_invalid_scope_is_422(client):
    c, _ = client
    assert c.get("/logs/events?scope=everything", headers=GOOD).status_code == 422


@requires_db
def test_non_admin_device_scope_sees_only_own_rows(client, created_emails):
    c, _ = client
    a, ha = _user(c, created_emails, 3, "a")
    b, hb = _user(c, created_emails, 4, "b")
    _seed(a, "device", "a-cmd")
    _seed(b, "device", "b-cmd")
    _seed(a, "server", "a-server-cmd")

    r = c.get("/logs/events?scope=device", headers=ha)
    assert r.status_code == 200
    body = r.json()
    assert body["scope"] == "device"
    assert _tools(body) == [PREFIX + "a-cmd"]
    assert all(row["user_id"] == a for row in body["rows"])
    assert all("user_email" not in row for row in body["rows"])
    assert body["latest_id"] >= max(row["id"] for row in body["rows"])

    # user_id of someone else is IGNORED for a non-admin (no error, no escape).
    r = c.get(f"/logs/events?scope=device&user_id={b}", headers=ha)
    assert r.status_code == 200
    assert _tools(r.json()) == [PREFIX + "a-cmd"]

    assert _tools(c.get("/logs/events?scope=device", headers=hb).json()) == [PREFIX + "b-cmd"]


@requires_db
def test_admin_sees_all_device_rows_and_server_rows(client, created_emails):
    c, _ = client
    a, _ha = _user(c, created_emails, 5, "a")
    b, _hb = _user(c, created_emails, 6, "b")
    _seed(a, "device", "a-cmd")
    _seed(b, "device", "b-cmd")
    _seed(None, "server", "srv-cmd")

    dev = c.get("/logs/events?scope=device&limit=1000", headers=GOOD).json()
    assert {PREFIX + "a-cmd", PREFIX + "b-cmd"} <= set(_tools(dev))
    labelled = [r for r in dev["rows"] if r["user_id"] in (a, b)]
    assert labelled and all(r.get("user_email", "").startswith("authtest-") for r in labelled)

    only_a = c.get(f"/logs/events?scope=device&user_id={a}&limit=1000", headers=GOOD).json()
    assert _tools(only_a) == [PREFIX + "a-cmd"]

    srv_rows = c.get("/logs/events?scope=server&limit=1000", headers=GOOD).json()
    assert PREFIX + "srv-cmd" in _tools(srv_rows)
    assert PREFIX + "a-cmd" not in _tools(srv_rows)

    # /admin/logs is the same handler.
    alias = c.get("/admin/logs?scope=server&limit=1000", headers=GOOD).json()
    assert PREFIX + "srv-cmd" in _tools(alias)

    assert c.get("/logs/events?scope=device&user_id=not-a-uuid", headers=GOOD).status_code == 400


@requires_db
def test_after_id_returns_only_newer_rows(client, created_emails):
    c, _ = client
    a, ha = _user(c, created_emails, 7, "a")
    _seed(a, "device", "one")
    first = c.get("/logs/events?scope=device", headers=ha).json()
    _seed(a, "device", "two")
    newer = c.get(f"/logs/events?scope=device&after_id={first['latest_id']}", headers=ha).json()
    assert _tools(newer) == [PREFIX + "two"]


def _finite(monkeypatch):
    """Make the infinite SSE generator terminate after its backfill so
    TestClient (which buffers the whole body) can read it: the subscriber queue
    is given the None sentinel the generator already treats as 'exit'."""
    real = command_log.subscribe

    @contextlib.contextmanager
    def ending(*a, **kw):
        with real(*a, **kw) as q:
            q.put(None)
            yield q

    monkeypatch.setattr(command_log, "subscribe", ending)


def _frames(text: str) -> list[dict]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


@requires_db
@pytest.mark.parametrize("path", ["/logs/stream", "/admin/logs/stream"])
def test_sse_hello_then_backfill_rows(client, created_emails, monkeypatch, path):
    c, _ = client
    a, ha = _user(c, created_emails, 8, "a")
    b, _hb = _user(c, created_emails, 9, "b")
    _seed(a, "device", "mine")
    _seed(b, "device", "theirs")
    _finite(monkeypatch)

    r = c.get(f"{path}?scope=device", headers=ha)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "no-store" in r.headers["cache-control"]
    assert r.headers["x-accel-buffering"] == "no"
    frames = _frames(r.text)
    assert frames[0] == {"type": "hello", "scope": "device", "admin": False}
    rows = [f for f in frames[1:] if (f.get("tool") or "").startswith(PREFIX)]
    assert [f["tool"] for f in rows] == [PREFIX + "mine"]
    assert rows[0]["backfill"] is True and rows[0]["user_id"] == a
    assert all(f.get("user_id") in (None, a) for f in frames[1:])


@requires_db
def test_sse_admin_server_scope_and_token_query_param(client, monkeypatch):
    c, _ = client
    _seed(None, "server", "srv-line")
    _finite(monkeypatch)
    # No Authorization header — ?token= is accepted on /logs/* streams.
    r = c.get(f"/logs/stream?scope=server&token={TOKEN}")
    assert r.status_code == 200
    frames = _frames(r.text)
    assert frames[0] == {"type": "hello", "scope": "server", "admin": True}
    assert PREFIX + "srv-line" in [f.get("tool") for f in frames]
    # ...but not on an arbitrary endpoint.
    assert c.get(f"/tasks?token={TOKEN}").status_code == 401


@requires_db
def test_sse_delivers_live_rows_only_for_the_subscriber(client, created_emails, monkeypatch):
    """Drive the generator directly: a row recorded after the stream opens is
    delivered to its owner, and another user's row never is. The backfill read
    is stubbed empty so the row can only arrive through the live queue."""
    import asyncio

    from orchestrator import logs

    c, _ = client
    a, _ha = _user(c, created_emails, 10, "a")
    b, _hb = _user(c, created_emails, 11, "b")
    caller = logs._Caller("device", False, uuid.UUID(a), False, a)
    monkeypatch.setattr(command_log, "tail", lambda *a, **k: [])
    resp = logs._stream(caller, 200, 0)

    async def run():
        it = resp.body_iterator.__aiter__()
        first = await it.__anext__()
        assert json.loads(first[6:])["type"] == "hello"
        _seed(b, "device", "live-theirs")
        _seed(a, "device", "live-mine")
        got = json.loads((await it.__anext__())[6:])
        await it.aclose()
        return got

    got = asyncio.run(run())
    assert got["tool"] == PREFIX + "live-mine" and got["user_id"] == a
    assert "backfill" not in got
    assert command_log._subscribers == []  # unsubscribed on close
