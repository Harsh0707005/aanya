"""Tests for the multi-user identity layer: /auth/signup, /auth/login,
/auth/logout, /auth/whoami (orchestrator/auth.py + auth_store.py), the
refactored master-token-or-session auth dependency in server.py, and the
per-user scoping foundation (orchestrator/user_scope.py) wired into
memory/store.py and conversations.py.

Runs against REAL Postgres (DATABASE_URL) — skips cleanly, and says so, if
it's genuinely unusable. Every row this file creates uses a unique,
clearly-tagged email (a `authtest-` prefix + a uuid) so teardown can delete
precisely those rows without ever touching real data; cascade deletes
(sessions -> user, memories/conversations left alone since they're just
NULL/foreign to a deleted test user) keep this self-contained.

Fixture shape mirrors test_chat_api.py's `api_client` (reload server.py
per test so per-IP/per-email lockout state never leaks between tests) and
test_ws_hub.py's WebSocket pattern for the legacy-token regression test.
"""

from __future__ import annotations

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
        "[test_auth] DATABASE_URL is not usable from this environment — "
        "auth/scoping tests below will SKIP rather than silently pass.",
    )


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.9.{n}"}


def _fresh_email(tag: str = "") -> str:
    return f"authtest-{tag}{uuid.uuid4().hex[:10]}@example.com"


@pytest.fixture
def created_emails():
    """Collects every email this test creates so teardown can delete
    precisely those users (and their sessions, via ON DELETE CASCADE) —
    never anything else in the real `users` table."""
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


def _approve(c, user_id, headers=None):
    return c.post(f"/admin/users/{user_id}/approve", headers=headers or GOOD)


def _signup_then_login(c, email, password="hunter2222", display_name="", headers=None):
    """Invite-only flow: signup (pending) → approve as owner → login → token."""
    r = _signup(c, email, password=password, display_name=display_name, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("token") in (None, "")
    assert body["user"]["status"] == "pending"
    ar = _approve(c, body["user"]["id"])
    assert ar.status_code == 200, ar.text
    login = c.post(
        "/auth/login",
        json={"email": email, "password": password},
        headers=headers or {},
    )
    assert login.status_code == 200, login.text
    return login.json()


# ---------------------------------------------------------------------
# signup / login
# ---------------------------------------------------------------------


@requires_db
def test_signup_creates_account_and_first_session(client, created_emails):
    """Signup is pending (no session); after admin approval, login yields a
    live session token — same end state the old active-on-signup contract
    covered."""
    c, _srv = client
    email = _fresh_email("signup")
    created_emails.append(email)

    r = _signup(c, email, display_name="Harsh", headers=_ip(1))
    assert r.status_code == 200
    body = r.json()
    assert body["user"]["email"] == email
    assert body["user"]["display_name"] == "Harsh"
    assert body["user"]["status"] == "pending"
    assert body["requires_approval"] is True
    assert body["token"] is None
    assert "id" in body["user"] and "created_at" in body["user"]
    assert body["message"]

    ar = _approve(c, body["user"]["id"])
    assert ar.status_code == 200
    login = c.post(
        "/auth/login",
        json={"email": email, "password": "hunter2222"},
        headers=_ip(1),
    )
    assert login.status_code == 200
    token = login.json()["token"]
    assert token and len(token) > 20
    assert login.json()["expires_at"]

    r2 = c.get("/auth/whoami", headers={"Authorization": f"Bearer {token}"})
    assert r2.status_code == 200
    assert r2.json()["user"]["email"] == email
    assert r2.json()["auth"] == "session"


@requires_db
def test_signup_duplicate_email_rejected_case_insensitively(client, created_emails):
    c, _srv = client
    email = _fresh_email("dup")
    created_emails.append(email)

    r1 = _signup(c, email, headers=_ip(2))
    assert r1.status_code == 200

    r2 = _signup(c, email.upper(), headers=_ip(2))
    assert r2.status_code == 409

    r3 = _signup(c, "  " + email.upper() + "  ", headers=_ip(2))
    assert r3.status_code == 409


@requires_db
def test_signup_invalid_email_and_short_password_422(client, created_emails):
    c, _srv = client
    r1 = c.post("/auth/signup", json={"email": "not-an-email", "password": "hunter2222"})
    assert r1.status_code == 422

    email = _fresh_email("shortpw")
    r2 = c.post("/auth/signup", json={"email": email, "password": "short"})
    assert r2.status_code == 422
    # Rejected at validation — must not have created the account.
    r3 = c.post("/auth/login", json={"email": email, "password": "short"})
    assert r3.status_code == 401


@requires_db
def test_login_success_and_wrong_password(client, created_emails):
    c, _srv = client
    email = _fresh_email("login")
    created_emails.append(email)
    session = _signup_then_login(
        c, email, password="correct-horse-battery", headers=_ip(3)
    )
    assert session["token"]

    bad = c.post("/auth/login", json={"email": email, "password": "nope"}, headers=_ip(3))
    assert bad.status_code == 401
    assert bad.json()["error"] == "invalid email or password"

    good = c.post(
        "/auth/login", json={"email": email, "password": "correct-horse-battery"}, headers=_ip(3)
    )
    assert good.status_code == 200
    assert good.json()["user"]["email"] == email
    assert good.json()["token"]


@requires_db
def test_login_unknown_email_same_error_as_wrong_password(client):
    c, _srv = client
    r = c.post(
        "/auth/login",
        json={"email": _fresh_email("neverexisted"), "password": "whatever12"},
        headers=_ip(4),
    )
    assert r.status_code == 401
    assert r.json()["error"] == "invalid email or password"


@requires_db
def test_login_inactive_account_403(client, created_emails):
    c, _srv = client
    email = _fresh_email("inactive")
    created_emails.append(email)
    r = _signup(c, email, password="hunter2222", headers=_ip(5))
    assert r.status_code == 200
    user_id = r.json()["user"]["id"]
    # Approve then suspend — covers the pre-existing suspended path.
    assert _approve(c, user_id).status_code == 200

    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET status = 'suspended' WHERE lower(email) = %s", (email,))
        conn.commit()

    r = c.post("/auth/login", json={"email": email, "password": "hunter2222"}, headers=_ip(5))
    assert r.status_code == 403
    body = r.json()
    assert body.get("code") == "inactive"
    assert "not active" in body.get("error", "").lower()


# ---------------------------------------------------------------------
# session-token auth
# ---------------------------------------------------------------------


@requires_db
def test_session_token_authenticates_whoami_and_an_existing_protected_endpoint(client, created_emails):
    c, _srv = client
    email = _fresh_email("proto")
    created_emails.append(email)
    token = _signup_then_login(c, email, headers=_ip(6))["token"]
    headers = {"Authorization": f"Bearer {token}"}

    who = c.get("/auth/whoami", headers=headers)
    assert who.status_code == 200
    assert who.json()["auth"] == "session"
    assert who.json()["session"]["id"]

    # An EXISTING protected endpoint, unrelated to auth itself.
    tasks = c.get("/tasks", headers=headers)
    assert tasks.status_code == 200
    schedules = c.get("/schedules", headers=headers)
    assert schedules.status_code == 200

    # No credential at all is still rejected on that same endpoint.
    assert c.get("/tasks").status_code in (401, 503)


@requires_db
def test_revoked_token_rejected(client, created_emails):
    c, _srv = client
    email = _fresh_email("revoke")
    created_emails.append(email)
    token = _signup_then_login(c, email, headers=_ip(7))["token"]
    headers = {"Authorization": f"Bearer {token}"}

    assert c.get("/auth/whoami", headers=headers).status_code == 200
    out = c.post("/auth/logout", headers=headers)
    assert out.status_code == 200
    assert out.json() == {"ok": True, "revoked": 1}

    # The now-revoked token can no longer authenticate ANY protected route.
    assert c.get("/auth/whoami", headers=headers).status_code == 401
    assert c.get("/tasks", headers=headers).status_code == 401

    # But logging out AGAIN with that same, already-revoked token is still
    # idempotent (200, revoked=0) — see auth.py's logout() for why this needs
    # its own lenient lookup rather than the normal strict session check.
    again = c.post("/auth/logout", headers=headers)
    assert again.status_code == 200
    assert again.json() == {"ok": True, "revoked": 0}


@requires_db
def test_expired_token_rejected(client, created_emails):
    c, _srv = client
    email = _fresh_email("expire")
    created_emails.append(email)
    token = _signup_then_login(c, email, headers=_ip(8))["token"]

    import hashlib

    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE sessions SET expires_at = now() - interval '1 hour' WHERE token_hash = %s",
                (hashlib.sha256(token.encode()).hexdigest(),),
            )
        conn.commit()

    r = c.get("/auth/whoami", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


@requires_db
def test_logout_master_token_has_no_session_to_revoke(client):
    c, _srv = client
    r = c.post("/auth/logout", headers=GOOD)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "revoked": 0}

    who = c.get("/auth/whoami", headers=GOOD)
    assert who.status_code == 200
    assert who.json()["auth"] == "master"
    assert who.json()["session"] is None
    assert who.json()["user"]["status"] == "active"


# ---------------------------------------------------------------------
# lockout
# ---------------------------------------------------------------------


@requires_db
def test_valid_session_token_is_not_locked_out_by_bad_tokens_from_same_ip(client, created_emails, monkeypatch):
    """The live bug: an IP that had accumulated bad/missing tokens locked a
    real admin out of their own panel. A valid session (and the master token)
    must still get 200 from an IP that is locked out for guessing."""
    monkeypatch.setenv("AANYA_AUTH_LOCKOUT", "1")  # lockout is opt-in
    c, srv = client
    email = _fresh_email("nolockout")
    created_emails.append(email)
    token = _signup_then_login(c, email, headers=_ip(20))["token"]
    session = {"Authorization": f"Bearer {token}"}

    ip = _ip(20)
    for _ in range(srv._MAX_AUTH_FAILURES * 2):
        c.get("/tasks", headers={"Authorization": "Bearer definitely-wrong", **ip})
    assert c.get("/tasks", headers={"Authorization": "Bearer definitely-wrong", **ip}).status_code == 429

    assert c.get("/tasks", headers={**session, **ip}).status_code == 200
    assert c.get("/auth/whoami", headers={**session, **ip}).status_code == 200
    assert c.get("/tasks", headers={**GOOD, **ip}).status_code == 200


@requires_db
def test_admin_panel_never_429s_an_authenticated_admin(client, monkeypatch):
    monkeypatch.setenv("AANYA_AUTH_LOCKOUT", "1")  # lockout is opt-in
    c, srv = client
    ip = _ip(21)
    for _ in range(srv._MAX_AUTH_FAILURES * 2):
        c.get("/admin/users", headers={"Authorization": "Bearer nope", **ip})
    assert c.get("/admin/users", headers={"Authorization": "Bearer nope", **ip}).status_code == 429
    assert c.get("/admin/users", headers={**GOOD, **ip}).status_code == 200


@requires_db
def test_anonymous_requests_do_not_lock_out_the_admin_panel(client):
    """15 unauthenticated calls (what the panel's early, pre-token requests
    look like) → 401 every time, never 429."""
    c, _srv = client
    codes = [c.get("/admin/users", headers=_ip(22)).status_code for _ in range(15)]
    assert codes == [401] * 15


@requires_db
def test_login_lockout_429_after_repeated_failures(client, created_emails, monkeypatch):
    monkeypatch.setenv("AANYA_AUTH_LOCKOUT", "1")  # lockout is opt-in
    c, srv = client
    email = _fresh_email("lockout")
    created_emails.append(email)
    _signup_then_login(c, email, password="hunter2222", headers=_ip(9))

    # Every failure up to and including the one that TRIPS the lockout still
    # reports itself as a plain 401; the next attempt is the first 429.
    for _ in range(srv._MAX_AUTH_FAILURES):
        r = c.post("/auth/login", json={"email": email, "password": "wrongwrong"}, headers=_ip(9))
        assert r.status_code == 401

    locked = c.post("/auth/login", json={"email": email, "password": "wrongwrong"}, headers=_ip(9))
    assert locked.status_code == 429

    # Even the CORRECT password is now locked out (per-email lockout, not
    # just per-IP) — matches the existing master-token lockout's own
    # "locked means locked" behaviour.
    still_locked = c.post("/auth/login", json={"email": email, "password": "hunter2222"}, headers=_ip(9))
    assert still_locked.status_code == 429

    # srv._auth_failures.clear() / srv._locked_until.clear() (the existing
    # per-test teardown pattern) clears this too, since login lockout reuses
    # the SAME dicts under different key namespaces.
    srv._auth_failures.clear()
    srv._locked_until.clear()
    recovered = c.post("/auth/login", json={"email": email, "password": "hunter2222"}, headers=_ip(9))
    assert recovered.status_code == 200


@requires_db
def test_signup_lockout_is_per_ip_and_distinct_from_login_lockout(client, created_emails, monkeypatch):
    monkeypatch.setenv("AANYA_AUTH_LOCKOUT", "1")  # lockout is opt-in
    c, srv = client
    ip = _ip(10)
    email = _fresh_email("siglock")
    created_emails.append(email)
    _signup(c, email, headers=ip)  # one real account at this address

    last = None
    for _ in range(srv._MAX_AUTH_FAILURES):
        last = _signup(c, email, headers=ip)  # every retry collides -> 409
    assert last.status_code == 409

    locked = _signup(c, _fresh_email("siglock2"), headers=ip)
    assert locked.status_code == 429


@requires_db
def test_default_off_login_never_locks_out(client, monkeypatch):
    """The opt-in lockout (AANYA_AUTH_LOCKOUT) stays off by default, so it
    records nothing. A separate always-on floor limits guessing: after 10 wrong
    passwords for one email in 15 minutes the answer is 429."""
    from orchestrator import password_reset

    password_reset.reset_limits()
    monkeypatch.delenv("AANYA_AUTH_LOCKOUT", raising=False)
    c, srv = client
    email = _fresh_email("nolock")
    for _ in range(10):
        r = c.post("/auth/login", json={"email": email, "password": "wrongwrong"}, headers=_ip(30))
        assert r.status_code == 401
    r = c.post("/auth/login", json={"email": email, "password": "wrongwrong"}, headers=_ip(30))
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert not srv._locked_until
    password_reset.reset_limits()


# ---------------------------------------------------------------------
# legacy master-token regression
# ---------------------------------------------------------------------


@requires_db
def test_legacy_master_token_still_authenticates_every_existing_endpoint(client):
    """The one thing that must never break: production's existing
    Authorization: Bearer <AANYA_API_TOKEN> caller keeps working exactly as
    before, on ordinary HTTP endpoints AND the WebSocket ?token= path."""
    c, _srv = client
    assert c.get("/tasks", headers=GOOD).status_code == 200
    assert c.get("/schedules", headers=GOOD).status_code == 200
    assert c.get("/tasks").status_code == 401  # no token, still rejected
    assert c.get("/tasks", headers={"Authorization": "Bearer wrong"}).status_code == 401

    with c.websocket_connect(f"/ws?token={TOKEN}") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"
        snap = ws.receive_json()
        assert snap["type"] == "snapshot"

    with c.websocket_connect("/ws?token=definitely-wrong") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "error"


@requires_db
def test_master_token_unset_returns_503_on_protected_and_ws(monkeypatch):
    monkeypatch.delenv("AANYA_API_TOKEN", raising=False)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    c = TestClient(srv.app)

    r = c.get("/tasks")
    assert r.status_code == 503

    with c.websocket_connect("/ws") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert "misconfigured" in msg["error"]


# ---------------------------------------------------------------------
# per-user scoping
# ---------------------------------------------------------------------


@requires_db
def test_memory_written_by_one_user_is_not_visible_to_another_and_owner_sees_null_rows():
    """Store-level proof of user_scope.py's core semantics, exercised
    directly against memory/store.py (insert_memory / all_memories) —
    memory writes happen deep inside the agent's tool loop (the `remember`
    tool), so this is the precise, fast way to prove the mechanism without
    a real LLM call."""
    from orchestrator import user_scope
    from orchestrator.memory import store as memory_store

    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    marker_a = f"AUTHTEST-MARKER-A-{uuid.uuid4().hex[:8]}"
    marker_owner = f"AUTHTEST-MARKER-OWNER-{uuid.uuid4().hex[:8]}"
    created_ids: list[int] = []
    try:
        tok = user_scope.set_current_user_id(user_a)
        try:
            mid_a = memory_store.insert_memory("fact", marker_a, [0.1, 0.2, 0.3])
        finally:
            user_scope.reset_current_user_id(tok)
        assert mid_a is not None
        created_ids.append(mid_a)

        # Owner (nothing bound -> defaults to owner) writes a memory too —
        # this is what every pre-existing, pre-accounts memory looks like.
        mid_owner = memory_store.insert_memory("fact", marker_owner, [0.4, 0.5, 0.6])
        assert mid_owner is not None
        created_ids.append(mid_owner)

        # User B must see NEITHER — not user A's, not the owner's/legacy one.
        tok = user_scope.set_current_user_id(user_b)
        try:
            visible_to_b = {m["content"] for m in memory_store.all_memories()}
        finally:
            user_scope.reset_current_user_id(tok)
        assert marker_a not in visible_to_b
        assert marker_owner not in visible_to_b

        # User A sees their own, not the owner's/legacy one.
        tok = user_scope.set_current_user_id(user_a)
        try:
            visible_to_a = {m["content"] for m in memory_store.all_memories()}
        finally:
            user_scope.reset_current_user_id(tok)
        assert marker_a in visible_to_a
        assert marker_owner not in visible_to_a

        # The OWNER (default/no context bound, exactly like a one-shot CLI
        # run or the legacy master-token bearer) sees the pre-existing-style
        # row AND their own freshly-stamped one — never user A's.
        visible_to_owner = {m["content"] for m in memory_store.all_memories()}
        assert marker_owner in visible_to_owner
        assert marker_a not in visible_to_owner
    finally:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM memories WHERE id = ANY(%s)", (created_ids,))
            conn.commit()


@requires_db
def test_memory_owner_scope_includes_genuinely_preexisting_null_user_id_rows():
    """Constraint 2's whole point: a row that predates this feature (NULL
    user_id, never migrated) must stay visible to the owner."""
    from orchestrator import user_scope
    from orchestrator.memory import store as memory_store

    marker = f"AUTHTEST-LEGACY-NULL-{uuid.uuid4().hex[:8]}"
    conn_dsn = os.environ["DATABASE_URL"]
    import psycopg

    with psycopg.connect(conn_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO memories (type, content, embedding, user_id) "
                "VALUES ('fact', %s, %s, NULL) RETURNING id",
                (marker, [0.1, 0.1, 0.1]),
            )
            new_id = cur.fetchone()[0]
        conn.commit()

    try:
        visible_to_owner = {m["content"] for m in memory_store.all_memories()}
        assert marker in visible_to_owner

        tok = user_scope.set_current_user_id(uuid.uuid4())
        try:
            visible_to_stranger = {m["content"] for m in memory_store.all_memories()}
        finally:
            user_scope.reset_current_user_id(tok)
        assert marker not in visible_to_stranger
    finally:
        with psycopg.connect(conn_dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM memories WHERE id = %s", (new_id,))
            conn.commit()


@requires_db
def test_conversation_written_by_one_user_not_visible_to_another_store_level():
    from orchestrator import conversations, user_scope

    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    title = f"authtest-convo-{uuid.uuid4().hex[:8]}"

    tok = user_scope.set_current_user_id(user_a)
    try:
        cid = conversations.create_conversation(title, source="test")
    finally:
        user_scope.reset_current_user_id(tok)
    assert cid is not None

    try:
        tok = user_scope.set_current_user_id(user_a)
        try:
            assert conversations.get_conversation(cid) is not None
            ids_a = {c["id"] for c in conversations.list_conversations() if c.get("kind") == "conversation"}
        finally:
            user_scope.reset_current_user_id(tok)
        assert cid in ids_a

        tok = user_scope.set_current_user_id(user_b)
        try:
            assert conversations.get_conversation(cid) is None
            ids_b = {c["id"] for c in conversations.list_conversations() if c.get("kind") == "conversation"}
            # User B trying to delete user A's conversation must fail, not
            # silently detach A's exchanges (see delete_conversation's
            # ownership-check-before-mutating fix).
            assert conversations.delete_conversation(cid) == (False, 0)
        finally:
            user_scope.reset_current_user_id(tok)
        assert cid not in ids_b

        # Still fully intact for its real owner afterwards.
        tok = user_scope.set_current_user_id(user_a)
        try:
            assert conversations.get_conversation(cid) is not None
        finally:
            user_scope.reset_current_user_id(tok)
    finally:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM conversations WHERE id = %s", (cid,))
            conn.commit()


@requires_db
def test_conversation_scoping_end_to_end_over_http_with_two_real_accounts(client, created_emails):
    """The same scoping proof, but through the REAL HTTP stack — two
    genuine signed-up accounts, each creating a conversation through
    POST /conversations, confirming the scoping middleware (not just the
    store functions in isolation) actually keeps them apart."""
    c, _srv = client
    email_a = _fresh_email("scopea")
    email_b = _fresh_email("scopeb")
    created_emails.extend([email_a, email_b])

    token_a = _signup_then_login(c, email_a, headers=_ip(11))["token"]
    token_b = _signup_then_login(c, email_b, headers=_ip(12))["token"]
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    created = c.post("/conversations", json={"title": "user A's private thread"}, headers=headers_a)
    assert created.status_code == 200
    cid = created.json()["id"]

    try:
        # User A sees it in their own list.
        list_a = c.get("/conversations", headers=headers_a).json()["conversations"]
        assert any(row["id"] == cid for row in list_a)

        # User B's list must NOT contain it.
        list_b = c.get("/conversations", headers=headers_b).json()["conversations"]
        assert not any(row["id"] == cid for row in list_b)

        # And the master-token owner's list must not contain it either — it
        # was created by a real account, not the owner.
        list_owner = c.get("/conversations", headers=GOOD).json()["conversations"]
        assert not any(row["id"] == cid for row in list_owner)
    finally:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM conversations WHERE id = %s", (cid,))
            conn.commit()


@requires_db
def test_projects_scoping_store_level():
    """The pattern generalizes beyond memories/conversations — projects.py
    was wired the same way; one light check here, not a full duplicate
    suite."""
    from orchestrator import projects, user_scope

    user_a = uuid.uuid4()
    name = f"authtest-project-{uuid.uuid4().hex[:8]}"
    tok = user_scope.set_current_user_id(user_a)
    try:
        pid, err = projects.add(name, os.path.dirname(__file__))
        assert err is None, err
        names_a = {p["name"] for p in projects.all_projects()}
    finally:
        user_scope.reset_current_user_id(tok)
    assert name in names_a

    tok = user_scope.set_current_user_id(uuid.uuid4())
    try:
        names_b = {p["name"] for p in projects.all_projects()}
    finally:
        user_scope.reset_current_user_id(tok)
    assert name not in names_b

    projects.remove(name)
