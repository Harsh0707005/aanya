"""Waitlist: public join, emails on first join only, abuse limits, admin list.
Store tests need DATABASE_URL (the scratch agent_test DB)."""

from __future__ import annotations

import importlib
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import notify, waitlist

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}
needs_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    waitlist._hits.clear()
    return TestClient(srv.app)


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(waitlist, "_send_emails", lambda entry: out.append(entry))
    return out


@pytest.fixture
def email():
    addr = f"wl-{uuid.uuid4().hex[:10]}@example.com"
    yield addr
    conn = waitlist._connect()
    if conn is not None:
        with conn, conn.cursor() as cur:
            cur.execute("DELETE FROM waitlist WHERE lower(email) = lower(%s)", (addr,))
        conn.close()


def test_validation(client, sent):
    r = client.post("/waitlist", json={"name": "", "email": "a@b.co", "os": ["mac"]})
    assert r.status_code == 422
    r = client.post("/waitlist", json={"name": "Ana", "email": "nope", "os": ["mac"]})
    assert r.status_code == 422
    r = client.post("/waitlist", json={"name": "Ana", "email": "a@b.co", "os": ["beos"]})
    assert r.status_code == 422
    assert sent == []


def test_hidden_field_is_dropped_quietly(client, sent):
    r = client.post("/waitlist", json={"name": "Bot", "email": "bot@example.com", "os": ["mac"],
                                       "website": "http://spam"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert sent == []


@needs_db
def test_join_once_then_rejoin_sends_nothing(client, sent, email):
    r = client.post("/waitlist", json={"name": "  Ana  Lopez ", "email": email.upper(),
                                       "os": ["linux", "mac", "mac"]})
    assert r.status_code == 200 and {k: v for k, v in r.json().items() if k != "founding"} == {"ok": True, "already": False, "name": "Ana Lopez"}
    assert len(sent) == 1 and sent[0]["os"] == ["mac", "linux"] and sent[0]["email"] == email
    r = client.post("/waitlist", json={"name": "Ana", "email": email, "os": ["windows"]})
    assert r.json()["already"] is True
    assert len(sent) == 1  # no second email
    listing = client.get("/admin/waitlist", params={"search": email}, headers=GOOD).json()
    assert listing["total"] == 1
    row = listing["entries"][0]
    assert row["os"] == ["windows"] and row["joins"] == 2


@needs_db
def test_admin_list_needs_admin(client):
    assert client.get("/admin/waitlist").status_code == 401
    r = client.get("/admin/waitlist", headers=GOOD)
    assert r.status_code == 200
    body = r.json()
    assert set(body["by_os"]) == {"mac", "windows", "linux"}


def test_rate_limit(client, sent, monkeypatch):
    monkeypatch.setattr(waitlist, "add", lambda *a, **k: ({"id": 1, "name": "x", "email": "x@y.z",
                                                          "os": ["mac"]}, False))
    codes = [client.post("/waitlist", json={"name": "x", "email": "x@y.z", "os": ["mac"]}).status_code
             for _ in range(waitlist._RATE_MAX + 1)]
    assert codes[:-1] == [200] * waitlist._RATE_MAX and codes[-1] == 429


def test_email_templates():
    entry = {"name": "Ana\nLopez", "email": "ana@example.com", "os": ["mac", "linux"]}
    subject, html, text = notify._render_waitlist_joined(entry)
    assert "waitlist" in subject and "macOS and Linux" in text and "\n" not in subject
    subject, html, text = notify._render_waitlist_admin(entry, total=12)
    assert subject == "new on the waitlist: Ana Lopez"
    assert "ana@example.com" in text and "macOS and Linux" in text and "12" in text
    assert "<script" not in notify._render_waitlist_admin({"name": "<script>", "email": "a@b.c",
                                                          "os": []})[1]


def test_both_emails_go_out(monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "send_email", lambda to, subject, html, text=None, account_name=None:
                        calls.append((to, subject)) or {"ok": True})
    monkeypatch.setattr(waitlist, "count", lambda: 3)
    monkeypatch.delenv("AANYA_WAITLIST_NOTIFY_TO", raising=False)

    class Sync:
        def __init__(self, target, **_):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(waitlist.threading, "Thread", Sync)
    waitlist._send_emails({"name": "Ana", "email": "ana@example.com", "os": ["windows"]})
    assert [c[0] for c in calls] == ["ana@example.com", "owner@example.com"]


@needs_db
def test_founding_place_and_offer(client, sent, monkeypatch):
    base = waitlist.count() or 0
    monkeypatch.setenv("AANYA_WAITLIST_FOUNDING_LIMIT", str(base + 1))
    first = f"wl-founding-{uuid.uuid4().hex[:8]}@example.com"
    second = f"wl-founding-{uuid.uuid4().hex[:8]}@example.com"
    try:
        r1 = client.post("/waitlist", json={"name": "First", "email": first, "os": ["mac"]})
        assert r1.status_code == 200 and r1.json()["founding"] is True
        assert client.get("/waitlist/offer").json() == {"limit": base + 1, "open": False}
        r2 = client.post("/waitlist", json={"name": "Second", "email": second, "os": ["mac"]})
        assert r2.json()["founding"] is False
    finally:
        conn = waitlist._connect()
        with conn, conn.cursor() as cur:
            cur.execute("DELETE FROM waitlist WHERE email = ANY(%s)", ([first, second],))
        conn.close()


def test_founding_email_mentions_offer():
    _s, _h, text = notify._render_waitlist_joined(
        {"name": "Riya", "email": "r@x.com", "os": ["mac"], "position": 7,
         "founding": True, "founding_limit": 200})
    assert "number 7" in text and "first month free and 30% off for life" in text
    _s, _h, text = notify._render_waitlist_joined({"name": "Bo", "email": "b@x.com", "founding": False})
    assert "30% off" not in text
