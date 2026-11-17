"""Admin panel: who is connected right now (presence + device metadata) and
deleting a user with everything stored under their id. Same conventions as
test_admin_gating.py (requires_db skip, reload server per test, authtest-
emails, teardown deletes exactly what was created)."""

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


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.delenv("AANYA_ADMIN_EMAILS", raising=False)
    import orchestrator.auth_store as auth_store
    import orchestrator.server as srv
    from orchestrator.device_registry import registry

    auth_store._schema_ready = False
    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    registry.clear()
    yield TestClient(srv.app), srv
    registry.clear()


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
                cur.execute("DELETE FROM users WHERE lower(email) = ANY(%s)", ([e.lower() for e in emails],))
            conn.commit()
    except Exception:
        pass


def _fresh_email(tag: str = "") -> str:
    return f"authtest-{tag}{uuid.uuid4().hex[:10]}@example.com"


def _signup(c, email, n=20):
    return c.post(
        "/auth/signup",
        json={"email": email, "password": "hunter2222", "display_name": "Presence Test"},
        headers={"X-Forwarded-For": f"10.0.9.{n}"},
    )


@requires_db
def test_users_list_carries_presence_and_app_version(client, created_emails):
    c, _ = client
    from orchestrator import device_history
    from orchestrator.device_registry import registry

    email = _fresh_email("pres")
    created_emails.append(email)
    uid = _signup(c, email).json()["user"]["id"]

    # Offline, never connected: online false, no version.
    r = c.get("/admin/users?limit=200", headers=GOOD)
    assert r.status_code == 200
    row = next(u for u in r.json()["users"] if u["id"] == uid)
    assert row["online"] is False and row["devices"] == [] and row["app_version"] is None

    # A desktop app connects over the device link: the registry has it live
    # and the history remembers what it said.
    registry.register(uid, "mac-1", 0, "Parva's MacBook", platform="darwin", transport="ws",
                      capabilities=("shell",), version="1.0.51", os_version="macOS 15.6", arch="arm64")
    device_history.note(uid, "mac-1", name="Parva's MacBook", platform="darwin",
                        version="1.0.51", os_version="macOS 15.6", arch="arm64")
    try:
        r = c.get("/admin/users?limit=200", headers=GOOD)
        row = next(u for u in r.json()["users"] if u["id"] == uid)
        assert row["online"] is True
        assert row["app_version"] == "1.0.51" and row["platform"] == "darwin"
        assert row["devices"][0]["name"] == "Parva's MacBook"
        assert row["devices"][0]["os_version"] == "macOS 15.6"
        assert row["devices_seen"][0]["version"] == "1.0.51"

        p = c.get("/admin/presence", headers=GOOD)
        assert p.status_code == 200
        assert p.json()["users"][uid]["online"] is True
        assert p.json()["device_count"] >= 1

        # Detail view carries the same.
        d = c.get(f"/admin/users/{uid}", headers=GOOD)
        assert d.json()["user"]["online"] is True
        assert d.json()["user"]["devices_seen"][0]["arch"] == "arm64"

        # The device goes away: offline, but the version is still known.
        registry.unregister(uid, "mac-1")
        r = c.get("/admin/users?limit=200", headers=GOOD)
        row = next(u for u in r.json()["users"] if u["id"] == uid)
        assert row["online"] is False and row["devices"] == []
        assert row["app_version"] == "1.0.51"
    finally:
        device_history.delete_for_user(uid)

    # Presence is admin-only.
    assert c.get("/admin/presence").status_code == 401


@requires_db
def test_delete_user_removes_account_and_every_scoped_row(client, created_emails):
    c, _ = client
    from orchestrator import conversations, device_history, logging_store, user_scope
    from orchestrator.memory import store as memory_store

    email = _fresh_email("del")
    created_emails.append(email)
    uid = uuid.UUID(_signup(c, email, n=21).json()["user"]["id"])
    marker = f"DELTEST-{uuid.uuid4().hex[:8]}"

    with user_scope.acting_as(uid):
        cid = conversations.create_conversation("to be deleted", source="test")
        eid = logging_store.log_exchange("test", "m", f"q {marker}", f"a {marker}", conversation_id=cid)
        mid = memory_store.insert_memory("project", f"fact {marker}", embedding=[0.0] * 4)
    assert cid and eid and mid
    device_history.note(str(uid), "mac-9", name="old mac", platform="darwin", version="1.0.40")

    # Wrong / missing confirmation does nothing.
    r = c.request("DELETE", f"/admin/users/{uid}", headers=GOOD, json={"confirm": "someone-else@example.com"})
    assert r.status_code == 400
    assert c.get(f"/admin/users/{uid}", headers=GOOD).status_code == 200

    r = c.request("DELETE", f"/admin/users/{uid}", headers=GOOD, json={"confirm": email.upper()})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["event"] == "user.deleted"
    assert body["deleted"]["tables"].get("users") == 1
    assert body["deleted"]["tables"].get("memories", 0) >= 1
    assert body["deleted"]["tables"].get("exchanges", 0) >= 1
    assert body["deleted"]["tables"].get("conversations", 0) >= 1
    assert body["deleted"]["failed"] == []

    assert c.get(f"/admin/users/{uid}", headers=GOOD).status_code == 404
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            for table in ("memories", "exchanges", "conversations", "sessions", "device_seen"):
                cur.execute(f"SELECT count(*) FROM {table} WHERE user_id::text = %s", (str(uid),))
                assert cur.fetchone()[0] == 0, table
            cur.execute("SELECT count(*) FROM actions WHERE exchange_id = %s", (eid,))
            assert cur.fetchone()[0] == 0

    # Non-admins cannot delete; the owner pseudo-user can never be deleted.
    assert c.request("DELETE", f"/admin/users/{uid}", json={"confirm": email}).status_code == 401
    r = c.request("DELETE", f"/admin/users/{user_scope.OWNER_USER_ID}", headers=GOOD, json={"confirm": "x"})
    assert r.status_code == 400
