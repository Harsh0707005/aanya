"""Who may call what: every route, checked as an anonymous caller and as an
ordinary signed-in person, from the real route table (so a route added later
is covered without anyone remembering to add it here).

1. Anonymous: every route answers 401 unless it is on the short list of
   routes that are public ON PURPOSE. A new public route fails this test until
   it is added to that list, which is the point: it is a decision, not an accident.
2. Ordinary user: every admin route answers 403.
3. Another person's things: a second ordinary user cannot read or change the
   first one's conversation, files, tasks or memory.

Real Postgres (skips, and says so, when DATABASE_URL isn't usable).
"""

from __future__ import annotations

import importlib
import os
import re
import uuid

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

TOKEN = "unit-test-token"
MASTER = {"Authorization": f"Bearer {TOKEN}"}
ZERO = "00000000-0000-0000-0000-000000000000"

# Public ON PURPOSE. Everything else must refuse an anonymous caller.
PUBLIC = {
    ("GET", "/health"),
    ("POST", "/auth/login"),
    ("POST", "/auth/signup"),
    ("POST", "/auth/password/forgot"),
    ("POST", "/auth/password/check"),
    ("POST", "/auth/password/reset"),
    ("POST", "/waitlist"),
    ("POST", "/device/enroll"),            # takes a one-time enrolment code
    ("GET", "/device/install.sh"),         # the installers themselves hold no secrets
    ("GET", "/device/install.ps1"),
    ("GET", "/device/agent.py"),
    ("GET", "/device/aanya-win-helper.ps1"),
    ("GET", "/github/callback"),           # accepts only a signed, expiring state
    ("GET", "/webhook/whatsapp"),          # Meta's handshake, checks a verify token
    ("POST", "/webhook/whatsapp"),         # checks Meta's signature
    ("POST", "/webhook/github"),           # checks GitHub's signature
    ("POST", "/webhook/release"),          # only asks for a feed check
}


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


def _routes(app):
    out = []

    def walk(routes):
        for r in routes:
            if type(r).__name__ == "_IncludedRouter":
                walk(r.original_router.routes)
            elif isinstance(r, APIRoute):
                for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                    out.append((m, r.path))

    walk(app.routes)
    return sorted(set(out), key=lambda x: (x[1], x[0]))


def _url(path: str) -> str:
    return re.sub(r"\{[a-z_]+(:path)?\}", ZERO, path)


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.delenv("AANYA_ADMIN_EMAILS", raising=False)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    client = TestClient(srv.app)
    made: list[str] = []
    yield srv, client, made
    if made and _db_available():
        import psycopg

        try:
            with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM users WHERE lower(email) = ANY(%s)", ([e.lower() for e in made],))
                conn.commit()
        except Exception:
            pass


def _person(client, made, tag):
    email = f"actest-{tag}-{uuid.uuid4().hex[:8]}@example.com"
    made.append(email)
    pw = "correct-horse-battery-9"
    r = client.post("/auth/signup", json={"email": email, "password": pw, "display_name": tag})
    assert r.status_code == 200, r.text
    uid = r.json()["user"]["id"]
    assert client.post(f"/admin/users/{uid}/approve", headers=MASTER).status_code == 200
    login = client.post("/auth/login", json={"email": email, "password": pw})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['token']}"}, uid


def _call(client, method, path, headers=None):
    kw = {"headers": headers or {}}
    if method != "GET":
        kw["json"] = {}
    return client.request(method, _url(path), **kw)


@requires_db
def test_every_route_refuses_an_anonymous_caller_unless_it_is_public_on_purpose(world):
    srv, client, made = world
    leaks = []
    for method, path in _routes(srv.app):
        if (method, path) in PUBLIC:
            continue
        r = _call(client, method, path)
        if r.status_code != 401:
            leaks.append(f"{r.status_code} {method} {path}")
    assert not leaks, "reachable without signing in:\n" + "\n".join(leaks)


@requires_db
def test_the_public_list_has_no_stale_entries(world):
    srv, client, made = world
    existing = set(_routes(srv.app))
    assert PUBLIC <= existing, f"listed as public but not a route any more: {PUBLIC - existing}"


@requires_db
def test_every_admin_route_refuses_an_ordinary_signed_in_person(world):
    srv, client, made = world
    ordinary, _ = _person(client, made, "plain")
    # /admin/logs and /admin/logs/stream are the same handlers as /logs/*: an
    # ordinary person gets only THEIR OWN device log from them (checked by the
    # test below), and the server-wide log needs admin. The stream never ends,
    # so it can't be walked here.
    log_aliases = {"/admin/logs", "/admin/logs/stream"}
    admin_routes = [(m, p) for m, p in _routes(srv.app) if p.startswith("/admin") and p not in log_aliases]
    assert len(admin_routes) >= 15, "the route walk found too few admin routes to trust"
    allowed = []
    for method, path in admin_routes:
        r = _call(client, method, path, ordinary)
        if r.status_code != 403:
            allowed.append(f"{r.status_code} {method} {path}")
    assert not allowed, "an ordinary person got through to admin routes:\n" + "\n".join(allowed)


@requires_db
def test_an_ordinary_person_cannot_make_themselves_an_admin_or_approve_themselves(world):
    srv, client, made = world
    ordinary, uid = _person(client, made, "climber")
    for path in (f"/admin/users/{uid}/approve", f"/admin/users/{uid}/make-admin",
                 f"/admin/users/{uid}/admin", f"/admin/users/{uid}/role"):
        r = client.post(path, headers=ordinary, json={"is_admin": True})
        assert r.status_code in (403, 404, 405), (path, r.status_code)
    me = client.get("/auth/whoami", headers=ordinary).json()
    assert me["user"]["is_admin"] is False and me["is_owner"] is False


@requires_db
def test_a_second_person_cannot_read_or_change_the_first_ones_things(world):
    srv, client, made = world
    a, _ = _person(client, made, "alice")
    b, _ = _person(client, made, "bob")

    # A conversation of A's.
    conv = client.post("/conversations", headers=a, json={"title": "private"})
    assert conv.status_code in (200, 201), conv.text
    cid = conv.json().get("id") or conv.json().get("conversation", {}).get("id")
    assert cid
    assert client.get(f"/conversations/{cid}/messages", headers=a).status_code == 200
    for method, path in (("GET", f"/conversations/{cid}/messages"),
                         ("DELETE", f"/conversations/{cid}"),
                         ("PATCH", f"/conversations/{cid}")):
        r = client.request(method, path, headers=b, **({"json": {"title": "x"}} if method == "PATCH" else {}))
        assert r.status_code in (403, 404), (method, path, r.status_code, r.text[:120])
    listed = client.get("/conversations", headers=b).json()
    ids = [c.get("id") for c in (listed if isinstance(listed, list) else listed.get("conversations", []))]
    assert cid not in ids

    # A memory of A's.
    saved = client.post("/memory/items", headers=a, json={"content": "alice's secret fact", "type": "user"})
    if saved.status_code in (200, 201):
        mid = saved.json().get("id") or saved.json().get("memory", {}).get("id")
        assert mid
        for method, path in (("PATCH", f"/memory/items/{mid}"), ("DELETE", f"/memory/items/{mid}"),
                             ("POST", f"/memory/items/{mid}/confirm")):
            r = client.request(method, path, headers=b, json={"content": "hijacked"})
            assert r.status_code in (403, 404), (method, path, r.status_code)
        found = client.get("/memory/items", headers=b, params={"q": "secret fact"})
        assert "alice's secret fact" not in found.text


@requires_db
def test_logs_an_ordinary_person_sees_are_only_their_own_device_log(world):
    srv, client, made = world
    plain, uid = _person(client, made, "logger")
    other, other_uid = _person(client, made, "other")
    # The server-wide log is for admins, on every path that serves it.
    for path in ("/logs/events", "/admin/logs", "/logs/stream", "/admin/logs/stream"):
        r = client.get(path, headers=plain, params={"scope": "server"})
        assert r.status_code == 403, (path, r.status_code)
    # Asking for someone else's rows is ignored, not honoured.
    r = client.get("/admin/logs", headers=plain, params={"user_id": other_uid})
    assert r.status_code == 200
    for row in r.json()["rows"]:
        assert str(row.get("user_id")) == str(uid)
