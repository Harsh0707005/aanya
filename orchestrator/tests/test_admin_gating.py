"""Approval-gated signup + /admin/* user-approval endpoints.

Follows test_auth.py conventions exactly: requires_db skipif, reload
server per test via the client fixture, authtest- emails, teardown that
deletes precisely the rows it created.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import uuid

import pytest
from fastapi.testclient import TestClient

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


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

if not _db_available():
    print(
        "[test_admin_gating] DATABASE_URL is not usable from this environment — "
        "tests below will SKIP rather than silently pass.",
    )


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.delenv("AANYA_ADMIN_EMAILS", raising=False)
    import orchestrator.auth_store as auth_store
    import orchestrator.server as srv

    # Force schema re-ensure so ADD COLUMN / owner-admin bootstrap always
    # run against the live DB in this process (auth_store is not reloaded).
    auth_store._schema_ready = False
    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.8.{n}"}


def _fresh_email(tag: str = "") -> str:
    return f"authtest-{tag}{uuid.uuid4().hex[:10]}@example.com"


@pytest.fixture
def created_emails():
    emails: list[str] = []
    yield emails
    if not emails or not _db_available():
        return
    import psycopg

    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM users WHERE lower(email) = ANY(%s)",
                    ([e.lower() for e in emails],),
                )
            conn.commit()
    except Exception:
        pass


def _signup(c, email, password="hunter2222", display_name="", headers=None):
    return c.post(
        "/auth/signup",
        json={"email": email, "password": password, "display_name": display_name},
        headers=headers or {},
    )


# ---------------------------------------------------------------------
# signup pending + login gating
# ---------------------------------------------------------------------


@requires_db
def test_signup_returns_pending_without_token(client, created_emails):
    c, _srv = client
    email = _fresh_email("pend")
    created_emails.append(email)

    r = _signup(c, email, display_name="Pending User", headers=_ip(1))
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "pending"
    assert body["requires_approval"] is True
    assert body["token"] is None
    assert body["expires_at"] is None
    assert body["message"]
    assert body["user"]["status"] == "pending"
    assert body["user"]["email"] == email

    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM users WHERE lower(email) = %s", (email,))
            row = cur.fetchone()
    assert row is not None
    assert row[0] == "pending"


@requires_db
def test_pending_user_cannot_login_or_authenticate(client, created_emails):
    c, _srv = client
    email = _fresh_email("nologin")
    created_emails.append(email)
    password = "hunter2222"
    r = _signup(c, email, password=password, headers=_ip(2))
    user_id = r.json()["user"]["id"]

    login = c.post(
        "/auth/login",
        json={"email": email, "password": password},
        headers=_ip(2),
    )
    assert login.status_code == 403
    body = login.json()
    assert body["code"] == "pending"
    assert "approval" in body["error"].lower()
    assert body["status"] == "pending"

    # Made-up token → 401
    assert c.get("/auth/whoami", headers={"Authorization": "Bearer not-a-real-token"}).status_code == 401

    # Manually-inserted session for a pending user must NOT authenticate.
    import psycopg

    raw = "pending-session-token-for-test-xxxxxxxx"
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO sessions (id, user_id, token_hash, expires_at) "
                "VALUES (%s, %s, %s, now() + interval '1 day')",
                (uuid.uuid4(), user_id, token_hash),
            )
        conn.commit()

    assert c.get("/auth/whoami", headers={"Authorization": f"Bearer {raw}"}).status_code == 401
    assert c.get("/tasks", headers={"Authorization": f"Bearer {raw}"}).status_code == 401


@requires_db
def test_approve_then_login_works(client, created_emails):
    c, _srv = client
    email = _fresh_email("ok")
    created_emails.append(email)
    password = "hunter2222"
    r = _signup(c, email, password=password, headers=_ip(3))
    user_id = r.json()["user"]["id"]

    ar = c.post(f"/admin/users/{user_id}/approve", headers=GOOD)
    assert ar.status_code == 200
    assert ar.json()["ok"] is True
    assert ar.json()["event"] == "user.approved"
    assert ar.json()["user"]["status"] == "active"

    login = c.post(
        "/auth/login",
        json={"email": email, "password": password},
        headers=_ip(3),
    )
    assert login.status_code == 200
    token = login.json()["token"]
    assert token

    headers = {"Authorization": f"Bearer {token}"}
    who = c.get("/auth/whoami", headers=headers)
    assert who.status_code == 200
    assert who.json()["user"]["email"] == email
    assert c.get("/tasks", headers=headers).status_code == 200


@requires_db
def test_decline_then_login_403(client, created_emails):
    c, _srv = client
    email = _fresh_email("nope")
    created_emails.append(email)
    password = "hunter2222"
    r = _signup(c, email, password=password, headers=_ip(4))
    user_id = r.json()["user"]["id"]

    dr = c.post(f"/admin/users/{user_id}/decline", headers=GOOD)
    assert dr.status_code == 200
    assert dr.json()["event"] == "user.declined"

    login = c.post(
        "/auth/login",
        json={"email": email, "password": password},
        headers=_ip(4),
    )
    assert login.status_code == 403
    assert login.json()["code"] == "declined"


# ---------------------------------------------------------------------
# admin authz
# ---------------------------------------------------------------------


@requires_db
def test_admin_endpoints_require_admin(client, created_emails):
    c, _srv = client
    email = _fresh_email("norm")
    created_emails.append(email)
    password = "hunter2222"
    r = _signup(c, email, password=password, headers=_ip(5))
    user_id = r.json()["user"]["id"]
    assert c.post(f"/admin/users/{user_id}/approve", headers=GOOD).status_code == 200
    token = c.post(
        "/auth/login", json={"email": email, "password": password}, headers=_ip(5)
    ).json()["token"]
    ordinary = {"Authorization": f"Bearer {token}"}

    assert c.get("/admin/users").status_code == 401
    assert c.get("/admin/users", headers=ordinary).status_code == 403
    assert c.get(f"/admin/users/{user_id}").status_code == 401
    assert c.get(f"/admin/users/{user_id}", headers=ordinary).status_code == 403
    assert c.post(f"/admin/users/{user_id}/approve").status_code == 401
    assert c.post(f"/admin/users/{user_id}/approve", headers=ordinary).status_code == 403
    assert c.post(f"/admin/users/{user_id}/decline").status_code == 401
    assert c.post(f"/admin/users/{user_id}/decline", headers=ordinary).status_code == 403


@requires_db
def test_list_users_includes_created_and_status_filter(client, created_emails):
    c, _srv = client
    email = _fresh_email("list")
    created_emails.append(email)
    r = _signup(c, email, headers=_ip(6))
    user_id = r.json()["user"]["id"]

    listed = c.get("/admin/users", headers=GOOD)
    assert listed.status_code == 200
    body = listed.json()
    assert "users" in body and "total" in body
    match = next((u for u in body["users"] if u["id"] == user_id), None)
    assert match is not None
    assert match["status"] == "pending"
    assert "created_at" in match
    assert "last_active_at" in match
    assert "session_count" in match

    filtered = c.get("/admin/users?status=pending", headers=GOOD)
    assert filtered.status_code == 200
    assert any(u["id"] == user_id for u in filtered.json()["users"])

    active_only = c.get("/admin/users?status=active", headers=GOOD)
    assert active_only.status_code == 200
    assert not any(u["id"] == user_id for u in active_only.json()["users"])


@requires_db
def test_user_detail_isolation_pagination_no_embedding(client, created_emails):
    c, _srv = client
    from orchestrator import conversations, user_scope
    from orchestrator.memory import store as memory_store

    email_a = _fresh_email("deta")
    email_b = _fresh_email("detb")
    created_emails.extend([email_a, email_b])
    ra = _signup(c, email_a, headers=_ip(7))
    rb = _signup(c, email_b, headers=_ip(8))
    uid_a = uuid.UUID(ra.json()["user"]["id"])
    uid_b = uuid.UUID(rb.json()["user"]["id"])

    marker_a = f"ADMINTEST-MEM-A-{uuid.uuid4().hex[:8]}"
    marker_b = f"ADMINTEST-MEM-B-{uuid.uuid4().hex[:8]}"
    mem_ids: list[int] = []
    convo_ids: list[str] = []
    try:
        with user_scope.acting_as(uid_a):
            mid = memory_store.insert_memory("fact", marker_a, [0.1, 0.2, 0.3])
            assert mid is not None
            mem_ids.append(mid)
            cid = conversations.create_conversation("admin-test-a", source="test")
            assert cid is not None
            convo_ids.append(cid)

        with user_scope.acting_as(uid_b):
            mid = memory_store.insert_memory("fact", marker_b, [0.4, 0.5, 0.6])
            assert mid is not None
            mem_ids.append(mid)

        detail = c.get(
            f"/admin/users/{uid_a}?mem_limit=9999&conv_limit=9999",
            headers=GOOD,
        )
        assert detail.status_code == 200
        body = detail.json()
        assert body["user"]["id"] == str(uid_a)
        assert body["memories"]["limit"] == 100  # clamped
        assert body["conversations"]["limit"] == 100
        contents = {m["content"] for m in body["memories"]["items"]}
        assert marker_a in contents
        assert marker_b not in contents
        for m in body["memories"]["items"]:
            assert "embedding" not in m
        assert any(x["id"] == convo_ids[0] for x in body["conversations"]["items"])
    finally:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                if mem_ids:
                    cur.execute("DELETE FROM memories WHERE id = ANY(%s)", (mem_ids,))
                if convo_ids:
                    cur.execute("DELETE FROM conversations WHERE id = ANY(%s)", (convo_ids,))
            conn.commit()


@requires_db
def test_approve_decline_unknown_and_malformed_id(client):
    c, _srv = client
    missing = str(uuid.uuid4())
    assert c.post(f"/admin/users/{missing}/approve", headers=GOOD).status_code == 404
    assert c.post(f"/admin/users/{missing}/decline", headers=GOOD).status_code == 404
    assert c.get(f"/admin/users/{missing}", headers=GOOD).status_code == 404
    assert c.post("/admin/users/not-a-uuid/approve", headers=GOOD).status_code == 404
    assert c.get("/admin/users/not-a-uuid", headers=GOOD).status_code == 404


@requires_db
def test_admin_emails_auto_approve(client, created_emails, monkeypatch):
    admin_email = _fresh_email("autoadmin")
    created_emails.append(admin_email)
    monkeypatch.setenv("AANYA_ADMIN_EMAILS", admin_email)
    # create_user reads env at call time — no schema reset needed.
    c, _srv = client

    r = _signup(c, admin_email, password="hunter2222", headers=_ip(9))
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "active"
    assert body["requires_approval"] is False
    assert body["token"]
    assert body["user"]["is_admin"] is True
    assert body["user"]["status"] == "active"

    who = c.get("/auth/whoami", headers={"Authorization": f"Bearer {body['token']}"})
    assert who.status_code == 200
    assert who.json()["user"]["is_admin"] is True


@requires_db
def test_owner_is_admin_and_master_token_lists_users(client):
    c, _srv = client
    from orchestrator import auth_store, user_scope

    # Touch the store so schema bootstrap has run.
    owner = auth_store.get_user(user_scope.OWNER_USER_ID)
    assert owner is not None
    assert owner["is_admin"] is True

    listed = c.get("/admin/users", headers=GOOD)
    assert listed.status_code == 200
    assert "users" in listed.json()

    who = c.get("/auth/whoami", headers=GOOD)
    assert who.status_code == 200
    assert who.json()["user"]["is_admin"] is True
    assert who.json()["auth"] == "master"


# ---------------------------------------------------------------------
# reading a user's conversation
# ---------------------------------------------------------------------


@requires_db
def test_admin_reads_a_users_conversation_and_ownership_is_enforced(client, created_emails):
    c, _srv = client
    from orchestrator import conversations, logging_store, user_scope

    email_a = _fresh_email("reada")
    email_b = _fresh_email("readb")
    created_emails.extend([email_a, email_b])
    uid_a = uuid.UUID(_signup(c, email_a, headers=_ip(10)).json()["user"]["id"])
    uid_b = uuid.UUID(_signup(c, email_b, headers=_ip(11)).json()["user"]["id"])

    marker = f"ADMINREAD-{uuid.uuid4().hex[:8]}"
    convo_ids: list[str] = []
    exchange_ids: list[int] = []
    try:
        # The exchange is logged AS user A (stamped with their user_id), the way
        # a real turn is. The earlier version logged it unstamped, which the
        # admin's owner scope happened to match, so this test passed while the
        # live panel showed "0 messages" for every real user's conversation.
        with user_scope.acting_as(uid_a):
            cid = conversations.create_conversation("admin read test", source="test")
            assert cid is not None
            convo_ids.append(cid)
            eid = logging_store.log_exchange(
                "test", "test-model", f"question {marker}", f"answer {marker}", conversation_id=cid
            )
        assert eid is not None
        exchange_ids.append(eid)

        r = c.get(f"/admin/users/{uid_a}/conversations/{cid}/messages", headers=GOOD)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["user"]["id"] == str(uid_a)
        assert body["conversation"]["id"] == cid
        assert body["conversation"]["title"] == "admin read test"
        assert body["conversation"]["message_count"] == 1
        assert body["conversation"]["total_messages"] == 1
        assert len(body["messages"]) == 1
        msg = body["messages"][0]
        assert msg["query"] == f"question {marker}"
        assert msg["response"] == f"answer {marker}"
        assert msg["created_at"]

        # Ownership: the same conversation id under the OTHER user is a 404 —
        # never a cross-user read (conversation_exchanges alone is unscoped).
        wrong = c.get(f"/admin/users/{uid_b}/conversations/{cid}/messages", headers=GOOD)
        assert wrong.status_code == 404
        assert wrong.json()["error"] == "conversation not found"
        assert marker not in wrong.text

        # unknown user / malformed user id / unknown conversation → 404
        assert c.get(f"/admin/users/{uuid.uuid4()}/conversations/{cid}/messages", headers=GOOD).status_code == 404
        assert c.get(f"/admin/users/not-a-uuid/conversations/{cid}/messages", headers=GOOD).status_code == 404
        assert c.get(f"/admin/users/{uid_a}/conversations/nope/messages", headers=GOOD).status_code == 404

        # Voice day-groups are synthetic: an explicit, honest 404 and no read.
        day = c.get(f"/admin/users/{uid_a}/conversations/day:2026-01-01/messages", headers=GOOD)
        assert day.status_code == 404
        assert "day-groups" in day.json()["error"]

        # ...and the user's listing says day-groups are excluded, and lists
        # only real conversations (no "day:" ids).
        listing = c.get(f"/admin/users/{uid_a}", headers=GOOD).json()["conversations"]
        assert listing["day_groups"] == "excluded"
        assert all(not str(x["id"]).startswith("day:") for x in listing["items"])
    finally:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                if exchange_ids:
                    cur.execute("DELETE FROM exchanges WHERE id = ANY(%s)", (exchange_ids,))
                if convo_ids:
                    cur.execute("DELETE FROM conversations WHERE id = ANY(%s)", (convo_ids,))
            conn.commit()


@requires_db
def test_conversation_messages_require_admin(client, created_emails):
    c, _srv = client
    email = _fresh_email("readnoadmin")
    created_emails.append(email)
    r = _signup(c, email, headers=_ip(12))
    user_id = r.json()["user"]["id"]
    assert c.post(f"/admin/users/{user_id}/approve", headers=GOOD).status_code == 200
    token = c.post(
        "/auth/login", json={"email": email, "password": "hunter2222"}, headers=_ip(12)
    ).json()["token"]
    url = f"/admin/users/{user_id}/conversations/anything/messages"
    assert c.get(url).status_code == 401
    assert c.get(url, headers={"Authorization": f"Bearer {token}"}).status_code == 403
