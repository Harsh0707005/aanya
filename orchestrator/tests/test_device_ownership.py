"""Per-user device ownership — the bug this feature exists to prevent.

Earlier /device/* endpoints authenticated the caller via ``_require_auth``
and then threw the identity away, so every device landed in one global
pool. Any authenticated user could have listed or run shell commands on
another user's Mac — the same class of bug that was found (and fixed) for
/sync, /schedules and /conversations. These tests drive the HTTP API and
the device_remote tool with TWO real users and prove isolation end to end.

Requires DATABASE_URL (auth_store.create_user / create_session). Skips
cleanly when the DB isn't usable, same shape as test_auth.py.
"""

from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import auth_store, user_scope
from orchestrator.device_registry import registry as global_registry
from orchestrator.tools.registry import execute

TOKEN = "device-ownership-master-token"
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


requires_db = pytest.mark.skipif(
    not _db_available(), reason="DATABASE_URL not usable"
)

if not _db_available():
    print(
        "[test_device_ownership] DATABASE_URL is not usable — "
        "ownership isolation tests below will SKIP rather than silently pass.",
    )


@pytest.fixture(autouse=True)
def _reset_registry():
    global_registry.clear()
    yield
    global_registry.clear()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    # Clear auth lockout state between tests.
    from orchestrator import server as srv

    with srv._lock:
        srv._auth_failures.clear()
        srv._locked_until.clear()
    return TestClient(srv.app)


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


def _fresh_email(tag: str = "") -> str:
    return f"devown-{tag}{uuid.uuid4().hex[:10]}@example.com"


def _make_user(emails: list[str], tag: str) -> tuple[str, str]:
    """create_user + approve + create_session → (user_id_str, bearer_token)."""
    email = _fresh_email(tag)
    emails.append(email)
    user = auth_store.create_user(email, "hunter2222", display_name=f"User {tag}")
    uid = user["id"]
    # New accounts are pending unless admin — activate so resolve_session works.
    assert auth_store.set_user_status(uid, "active") is not None
    session = auth_store.create_session(uid)
    assert session is not None
    raw_token, _ = session
    return str(uid), raw_token


@requires_db
def test_user_a_device_invisible_to_user_b(client, created_emails):
    """1. A's device is visible to A and INVISIBLE to B."""
    _uid_a, tok_a = _make_user(created_emails, "a")
    _uid_b, tok_b = _make_user(created_emails, "b")
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    headers_b = {"Authorization": f"Bearer {tok_b}"}

    reg = client.post(
        "/device/register",
        headers=headers_a,
        json={
            "device_id": "mac-a",
            "bridge_port": 43210,
            "name": "A's Mac",
            "bridge_secret": "secret-a-never-leak",
            "platform": "darwin",
        },
    )
    assert reg.status_code == 200, reg.text
    assert reg.json()["device"]["device_id"] == "mac-a"

    listed_a = client.get("/device/list", headers=headers_a)
    assert listed_a.status_code == 200
    assert len(listed_a.json()["devices"]) == 1
    assert listed_a.json()["devices"][0]["name"] == "A's Mac"

    listed_b = client.get("/device/list", headers=headers_b)
    assert listed_b.status_code == 200
    assert listed_b.json()["devices"] == []


@requires_db
def test_device_remote_as_b_cannot_reach_a(client, created_emails, monkeypatch):
    """2. device_remote(action='run') as B, while A's device is live, returns
    the exact no-device message."""
    uid_a, tok_a = _make_user(created_emails, "a")
    uid_b, _tok_b = _make_user(created_emails, "b")
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    client.post(
        "/device/register",
        headers=headers_a,
        json={"device_id": "mac-a", "bridge_port": 43210, "name": "A's Mac"},
    )
    # Confirm A has a live device in the registry under A's user_id.
    assert global_registry.list_live(uid_a)
    assert not global_registry.list_live(uid_b)

    with user_scope.acting_as(uuid.UUID(uid_b)):
        result = execute("device_remote", {"action": "run", "command": "echo hi"})
    assert result == (
        "No device is currently connected — the user is not running a local "
        "aanya client, so I can only operate on the server."
    )


@requires_db
def test_master_token_sees_only_owner_devices(client, created_emails):
    """3. Legacy master token sees only the owner's devices — a device
    registered by A is NOT visible to it."""
    _uid_a, tok_a = _make_user(created_emails, "a")
    client.post(
        "/device/register",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"device_id": "mac-a", "bridge_port": 43210, "name": "A's Mac"},
    )
    # Master token → owner identity.
    listed = client.get("/device/list", headers=GOOD)
    assert listed.status_code == 200
    assert listed.json()["devices"] == []


@requires_db
def test_b_cannot_heartbeat_or_unregister_a(client, created_emails):
    """4. B cannot heartbeat A's device (404) and cannot unregister it
    (removed=false, still live for A)."""
    _uid_a, tok_a = _make_user(created_emails, "a")
    _uid_b, tok_b = _make_user(created_emails, "b")
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    headers_b = {"Authorization": f"Bearer {tok_b}"}

    client.post(
        "/device/register",
        headers=headers_a,
        json={"device_id": "mac-a", "bridge_port": 43210, "name": "A's Mac"},
    )

    hb = client.post(
        "/device/heartbeat",
        headers=headers_b,
        json={"device_id": "mac-a"},
    )
    assert hb.status_code == 404
    assert "error" in hb.json()

    un = client.post(
        "/device/unregister",
        headers=headers_b,
        json={"device_id": "mac-a"},
    )
    assert un.status_code == 200
    assert un.json() == {"ok": True, "removed": False}

    # Still live for A.
    listed_a = client.get("/device/list", headers=headers_a)
    assert len(listed_a.json()["devices"]) == 1


@requires_db
def test_same_device_id_two_users_stay_separate(client, created_emails):
    """5. Same device_id registered by two users → two separate records."""
    _uid_a, tok_a = _make_user(created_emails, "a")
    _uid_b, tok_b = _make_user(created_emails, "b")
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    headers_b = {"Authorization": f"Bearer {tok_b}"}

    client.post(
        "/device/register",
        headers=headers_a,
        json={"device_id": "shared-name", "bridge_port": 43210, "name": "A"},
    )
    client.post(
        "/device/register",
        headers=headers_b,
        json={"device_id": "shared-name", "bridge_port": 43211, "name": "B"},
    )
    a_devs = client.get("/device/list", headers=headers_a).json()["devices"]
    b_devs = client.get("/device/list", headers=headers_b).json()["devices"]
    assert len(a_devs) == 1 and a_devs[0]["name"] == "A"
    assert len(b_devs) == 1 and b_devs[0]["name"] == "B"
    assert a_devs[0]["bridge_port"] == 43210
    assert b_devs[0]["bridge_port"] == 43211


@requires_db
def test_bridge_secret_never_leaks(client, created_emails):
    """6. /device/register and /device/list never contain bridge_secret."""
    _uid_a, tok_a = _make_user(created_emails, "a")
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    reg = client.post(
        "/device/register",
        headers=headers_a,
        json={
            "device_id": "mac-a",
            "bridge_port": 43210,
            "name": "A's Mac",
            "bridge_secret": "super-secret-value-do-not-leak",
        },
    )
    assert reg.status_code == 200
    body = reg.json()
    assert "bridge_secret" not in body["device"]
    assert "super-secret-value-do-not-leak" not in reg.text

    listed = client.get("/device/list", headers=headers_a)
    assert "bridge_secret" not in listed.json()["devices"][0]
    assert "super-secret-value-do-not-leak" not in listed.text


@requires_db
def test_port_conflict_surfaces_in_list(client, created_emails):
    """7. A bridge_port collision across two users surfaces in conflicts."""
    _uid_a, tok_a = _make_user(created_emails, "a")
    _uid_b, tok_b = _make_user(created_emails, "b")
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    headers_b = {"Authorization": f"Bearer {tok_b}"}

    client.post(
        "/device/register",
        headers=headers_a,
        json={"device_id": "mac-a", "bridge_port": 43210, "name": "A"},
    )
    # Same port, different user — the tunnel can only hold one.
    reg_b = client.post(
        "/device/register",
        headers=headers_b,
        json={"device_id": "mac-b", "bridge_port": 43210, "name": "B"},
    )
    assert reg_b.status_code == 200
    assert "warning" in reg_b.json()
    assert "43210" in reg_b.json()["warning"]

    listed = client.get("/device/list", headers=headers_a)
    conflicts = listed.json()["conflicts"]
    assert conflicts
    assert any("43210" in c and "2 live devices" in c for c in conflicts)
