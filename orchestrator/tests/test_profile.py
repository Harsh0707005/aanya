"""Optional account details (Settings > Account): only your own, all optional,
and aanya is told about them."""
import importlib
import os
import uuid

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
TOKEN = "unit-test-token"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    made = []
    yield TestClient(srv.app), made
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
        for email in made:
            c.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE email = %s)", (email,))
            c.execute("DELETE FROM users WHERE email = %s", (email,))


def _user(made, name="Maya Rao"):
    from orchestrator import auth_store

    email = f"profile-{uuid.uuid4().hex[:10]}@example.test"
    made.append(email)
    user = auth_store.create_user(email, "hunter2222", display_name=name)
    auth_store.set_user_status(user["id"], "active")
    raw, _ = auth_store.create_session(user["id"])
    return user["id"], {"Authorization": f"Bearer {raw}"}


def test_read_edit_and_clear_your_own_details(client):
    c, made = client
    uid, me = _user(made)
    got = c.get("/auth/profile", headers=me).json()
    assert got["display_name"] == "Maya Rao" and got["gender"] == "" and got["editable"] is True

    r = c.patch("/auth/profile", headers=me, json={"gender": "Female", "country": "India", "city": "  Pune ", "timezone": "Asia/Kolkata"})
    assert r.status_code == 200
    assert r.json() | {} == got | {"gender": "Female", "country": "India", "city": "Pune", "timezone": "Asia/Kolkata"}

    # only what is sent changes; an empty value clears one field
    r = c.patch("/auth/profile", headers=me, json={"display_name": "Maya R.", "city": ""}).json()
    assert r["display_name"] == "Maya R." and r["city"] == "" and r["country"] == "India"

    assert c.patch("/auth/profile", headers=me, json={"display_name": "   "}).status_code == 422
    assert c.patch("/auth/profile", headers=me, json={"country": "x" * 200}).status_code == 422
    assert c.get("/auth/profile").status_code == 401


def test_one_person_cannot_see_or_change_another(client):
    c, made = client
    _a, alice = _user(made, "Alice")
    _b, bala = _user(made, "Bala")
    c.patch("/auth/profile", headers=alice, json={"country": "Kenya"})
    assert c.get("/auth/profile", headers=bala).json()["country"] == ""
    assert c.get("/auth/profile", headers=alice).json()["country"] == "Kenya"


def test_the_master_token_has_nothing_to_edit(client):
    c, _made = client
    owner = {"Authorization": f"Bearer {TOKEN}"}
    assert c.get("/auth/profile", headers=owner).json()["editable"] is False
    assert c.patch("/auth/profile", headers=owner, json={"country": "India"}).status_code == 409


def test_aanya_is_told_the_details_and_sees_a_change_at_once(client):
    c, made = client
    uid, me = _user(made)
    from orchestrator import core, user_scope

    with user_scope.acting_as(uid):
        assert "They told us" not in core._person_block()
    c.patch("/auth/profile", headers=me, json={"city": "Pune", "country": "India", "language": "Hindi"})
    with user_scope.acting_as(uid):
        line = core._person_block()
    assert "lives in Pune, India" in line and "Write your replies in Hindi" in line and "Maya Rao" in line
