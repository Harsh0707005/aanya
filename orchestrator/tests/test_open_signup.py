"""Open sign-up (the default): a new account is active at once, gets a session,
a welcome email with the download link, and the operator gets a note. No admin
approval step."""

import importlib
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import auth_store, notify
from orchestrator.tests.test_auth import _db_available, created_emails  # noqa: F401

pytestmark = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("AANYA_SIGNUP_APPROVAL", raising=False)
    monkeypatch.setenv("AANYA_API_TOKEN", "unit-test-token")
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    return TestClient(srv.app)


def test_signup_is_active_at_once_with_a_session(client, created_emails, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "emit", lambda event, **kw: sent.append((event, kw)))
    email = f"opensignup-{uuid.uuid4().hex[:10]}@example.com"
    created_emails.append(email)
    r = client.post("/auth/signup", json={"email": email, "password": "hunter2222", "display_name": "Asha"},
                    headers={"X-Forwarded-For": "10.0.7.1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "active" and body["token"] and not body.get("requires_approval")
    assert [e for e, _ in sent] == ["user.signup_auto_approved"]
    u = auth_store.find_user_by_email(email)
    assert u["status"] == "active" and not u.get("is_admin")
    me = client.get("/auth/whoami", headers={"Authorization": f"Bearer {body['token']}"})
    assert me.status_code == 200


def test_signup_needs_approval_only_when_switched_on(monkeypatch):
    monkeypatch.delenv("AANYA_SIGNUP_APPROVAL", raising=False)
    assert auth_store.signup_needs_approval() is False
    monkeypatch.setenv("AANYA_SIGNUP_APPROVAL", "1")
    assert auth_store.signup_needs_approval() is True


def test_welcome_email_and_operator_note(monkeypatch):
    out = []
    monkeypatch.setattr(notify, "send_email", lambda to, subject, html, text=None, **kw: out.append((to, subject, text)) or {"ok": True})
    monkeypatch.setenv("AANYA_ONBOARDING_NOTIFY_TO", "ops@example.test")
    notify.EVENTS["user.signup_auto_approved"](user={"email": "asha@example.test", "display_name": "Asha"})
    assert out[0][0] == "asha@example.test" and out[0][1] == "welcome to aanya"
    assert "doitaanya.com/download" in out[0][2] and "approved" not in out[0][2]
    assert out[1][0] == "ops@example.test" and "Asha" in out[1][1]
