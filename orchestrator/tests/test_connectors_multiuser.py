"""Connectors on a shared (production) server: one-click sign-in through the
operator's shared OAuth app for Google/Outlook, the user's own API token for
the token connectors, and strict isolation between users. Fake values only."""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from orchestrator import connectors, credentials, deployment, user_scope
from orchestrator.tools import outlook_integration as outlook

VAULT_KEY = credentials.generate_key() if hasattr(credentials, "generate_key") else None
pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL") or VAULT_KEY is None, reason="needs the scratch DB and a vault key helper"
)

GOOGLE_APP = {"GOOGLE_CLIENT_ID": "platform-google-id.apps.fake", "GOOGLE_CLIENT_SECRET": "platform-google-secret-fake-123"}
MS_APP = {"OUTLOOK_PLATFORM_CLIENT_ID": "platform-ms-client-id-fake"}


@pytest.fixture
def prod(monkeypatch, tmp_path):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setenv("AANYA_VAULT_KEY", VAULT_KEY)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AANYA_SHARED_KNOWLEDGE", raising=False)
    credentials._invalidate()
    outlook._clear_token_cache()
    return tmp_path


@pytest.fixture
def users():
    a, b = uuid.uuid4(), uuid.uuid4()
    yield a, b
    for u in (a, b):
        try:
            for name in list(credentials.names(user_id=u)):
                credentials.delete(name, user_id=u)
        except Exception:
            pass


def _app(monkeypatch, which):
    for k, v in which.items():
        monkeypatch.setenv(k, v)


def _view(connector_id):
    return connectors.connector_view(connector_id)


# ---------------------------------------------------------------- platform names
def test_platform_oauth_app_names_are_platform_never_integration():
    for names in credentials.PLATFORM_OAUTH_APPS.values():
        for n in (*names[0], *names[1]):
            assert credentials.classify(n) == credentials.PLATFORM, n
    # per-user / per-account credentials in the same families stay integration secrets
    for n in ("GOOGLE_REFRESH_TOKEN", "OUTLOOK_ZENTRA_CLIENT_ID", "OUTLOOK_ZENTRA_CLIENT_SECRET", "OUTLOOK_DEFAULT_TENANT_ID"):
        assert credentials.classify(n) == credentials.INTEGRATION, n


def test_platform_app_is_visible_to_non_owners_but_the_owners_own_secrets_are_not(prod, users, monkeypatch):
    a, _ = users
    _app(monkeypatch, GOOGLE_APP)
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", "owners-personal-token-fake-123")
    assert credentials.install_isolation() is True
    with user_scope.acting_as(a):
        assert os.environ.get("GOOGLE_CLIENT_ID") == GOOGLE_APP["GOOGLE_CLIENT_ID"]
        assert os.environ.get("GOOGLE_CLIENT_SECRET") == GOOGLE_APP["GOOGLE_CLIENT_SECRET"]
        assert os.environ.get("GOOGLE_REFRESH_TOKEN") is None


def test_a_user_can_never_store_or_override_the_platform_app(prod, users, monkeypatch):
    a, _ = users
    with user_scope.acting_as(a):
        for connector, key in (("google", "GOOGLE_CLIENT_ID"), ("google", "GOOGLE_CLIENT_SECRET"),
                               ("outlook", "OUTLOOK_PLATFORM_CLIENT_ID")):
            with pytest.raises(connectors.ConnectorError) as e:
                connectors.set_credentials(connector, {key: "attacker-supplied-fake-value"})
            assert e.value.status == 403, (connector, key)
        with pytest.raises(credentials.VaultError):
            credentials.set("GOOGLE_CLIENT_ID", "x" * 20)


# ---------------------------------------------------------------- the card a user sees
@pytest.mark.parametrize("cid", ["google", "outlook"])
def test_shared_app_card_has_no_credential_fields_and_is_unavailable_until_configured(prod, users, monkeypatch, cid):
    a, _ = users
    for n in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "OUTLOOK_PLATFORM_CLIENT_ID"):
        monkeypatch.delenv(n, raising=False)
    credentials.install_isolation()
    with user_scope.acting_as(a):
        v = _view(cid)
    assert v["fields"] == []
    assert v["actions"]["set_credentials"] is False
    assert v["status"] == "unavailable"
    assert "isn't enabled on this server" in v["status_detail"]


@pytest.mark.parametrize("cid,app", [("google", GOOGLE_APP), ("outlook", MS_APP)])
def test_shared_app_card_is_one_click_when_the_operator_configured_it(prod, users, monkeypatch, cid, app):
    a, _ = users
    _app(monkeypatch, app)
    credentials.install_isolation()
    with user_scope.acting_as(a):
        v = _view(cid)
    assert v["fields"] == []
    assert v["status"] == "disconnected"
    assert "Click Connect" in v["status_detail"]
    assert v["actions"]["start_auth"] and v["actions"]["complete_auth"]
    assert app[next(iter(app))] not in json.dumps(v)  # the app's id never reaches the response


def test_owner_and_dev_still_see_and_set_the_client_fields(monkeypatch, tmp_path):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    v = _view("google")
    assert [f["env"] for f in v["fields"]][:2] == ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"]
    assert v["actions"]["set_credentials"] is True
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    with user_scope.acting_as(user_scope.OWNER_USER_ID):  # the owner in production: unchanged too
        vo = _view("google")
    assert [f["env"] for f in vo["fields"]][:2] == ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"]


# ---------------------------------------------------------------- Google paste-back for a non-owner
def test_google_start_and_complete_use_the_platform_app_and_the_users_token_dir(prod, users, monkeypatch):
    a, b = users
    _app(monkeypatch, GOOGLE_APP)
    credentials.install_isolation()
    from orchestrator.tools import google_integration as g

    monkeypatch.setattr(g, "_exchange_code", lambda creds, code, code_verifier: {
        "access_token": "fake-access", "refresh_token": "fake-refresh", "expires_in": 3600})
    # No network: the profile lookup after linking would call Google with a fake token.
    monkeypatch.setattr(g, "_get_profile", lambda name, creds: {"profile": {"email": "a@example.test"}})
    with user_scope.acting_as(a):
        start = connectors.start_auth("google", "work")
        assert start["mode"] == "paste_back"
        q = parse_qs(urlparse(start["auth_url"]).query)
        assert q["client_id"] == [GOOGLE_APP["GOOGLE_CLIENT_ID"]]       # the PLATFORM app, not a user-supplied one
        state = q["state"][0]
        done = connectors.complete_auth("google", f"http://localhost:8080/callback?code=abc&state={state}", "work")
        assert done["ok"] is True
        token_files = list((prod / ".aanya" / "users" / str(a) / "google_tokens").glob("*.json"))
        assert any(f.stem == "work" for f in token_files)
    with user_scope.acting_as(b):                                       # B sees none of A's accounts
        assert _view("google")["accounts"] == []
        assert not (prod / ".aanya" / "users" / str(b) / "google_tokens").exists()


def test_start_auth_refuses_cleanly_when_the_app_is_not_configured(prod, users, monkeypatch):
    a, _ = users
    for n in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "OUTLOOK_PLATFORM_CLIENT_ID"):
        monkeypatch.delenv(n, raising=False)
    credentials.install_isolation()
    with user_scope.acting_as(a):
        for cid in ("google", "outlook"):
            with pytest.raises(connectors.ConnectorError) as e:
                connectors.start_auth(cid, None)
            assert e.value.status == 503 and "isn't enabled" in e.value.message


# ---------------------------------------------------------------- Outlook link sign-in
def test_outlook_headless_flow_end_to_end_for_a_non_owner(prod, users, monkeypatch):
    a, b = users
    _app(monkeypatch, MS_APP)
    credentials.install_isolation()
    seen = {}

    def fake_exchange(creds, *, code, code_verifier):
        seen.update(creds=creds, code=code, verifier=code_verifier)
        return {"access_token": "fake-ms-access", "refresh_token": "fake-ms-refresh", "expires_in": 3600}

    monkeypatch.setattr(outlook, "_exchange_code", fake_exchange)
    with user_scope.acting_as(a):
        start = connectors.start_auth("outlook", "")
        assert start["account_name"] == "default"
        url = urlparse(start["auth_url"])
        assert "/common/oauth2/v2.0/authorize" in url.path          # multi-tenant: any Microsoft account
        q = parse_qs(url.query)
        assert q["client_id"] == [MS_APP["OUTLOOK_PLATFORM_CLIENT_ID"]] and q["code_challenge_method"] == ["S256"]
        bad = connectors.complete_auth("outlook", "http://localhost:8080/callback?code=zzz&state=WRONG", None)
        assert bad["ok"] is False and "state mismatch" in bad["error"]
        done = connectors.complete_auth("outlook", f"http://localhost:8080/callback?code=good&state={q['state'][0]}", None)
        assert done["ok"] is True
        assert seen["code"] == "good" and seen["verifier"] and seen["creds"]["tenant_id"] == "common"
        tok = prod / ".aanya" / "users" / str(a) / "outlook_tokens" / "default.json"
        assert tok.is_file() and oct(tok.stat().st_mode & 0o777) == "0o600"
        assert not (prod / ".aanya" / "users" / str(a) / "outlook_tokens" / "pending_default.json").exists()  # single use
        assert _view("outlook")["status"] == "connected"
    with user_scope.acting_as(b):
        assert _view("outlook")["accounts"] == [] and _view("outlook")["status"] == "disconnected"
    with user_scope.acting_as(a):
        out = connectors.disconnect("outlook", "default")
        assert out["ok"] is True and not tok.exists()


def test_outlook_owner_named_accounts_are_unchanged(monkeypatch, tmp_path):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    monkeypatch.setenv("OUTLOOK_ZENTRA_TENANT_ID", "tenant-fake")
    monkeypatch.setenv("OUTLOOK_ZENTRA_CLIENT_ID", "client-fake")
    assert outlook._discover_account_names() == ["zentra"]
    creds = outlook._resolve_account("zentra")
    assert creds["tenant_id"] == "tenant-fake" and creds["client_id"] == "client-fake"
    start = json.loads(outlook._outlook_integration("start_headless_login", account_name="zentra"))
    assert "tenant-fake" in start["auth_url"] and start["account_name"] == "zentra"


# ---------------------------------------------------------------- token connectors, two users
TOKEN_CONNECTORS = [
    ("notion", {"NOTION_DEFAULT_TOKEN": "ntn_user_a_fake_token_123"}),
    ("trello", {"TRELLO_API_KEY": "a" * 20, "TRELLO_API_TOKEN": "b" * 20}),
    ("github", {"GITHUB_DEFAULT_TOKEN": "ghp_user_a_fake_token_123456"}),
    ("render", {"RENDER_DEFAULT_API_KEY": "rnd_user_a_fake_key_123456"}),
    ("godaddy", {"GODADDY_DEFAULT_API_KEY": "gd-key-fake-12345", "GODADDY_DEFAULT_API_SECRET": "gd-secret-fake-12345"}),
]


@pytest.mark.parametrize("cid,values", TOKEN_CONNECTORS)
def test_token_connector_connect_status_and_disconnect_are_per_user(prod, users, monkeypatch, cid, values):
    a, b = users
    credentials.install_isolation()
    # The probe would call the real service; return what an unauthenticated listing looks like instead.
    monkeypatch.setattr(connectors, "_call_tool", lambda module, func, **kw: json.dumps({"accounts": [], "count": 0}))
    spec = connectors._require(cid)
    allowed = {k: v for k, v in values.items() if connectors._allowed_env(spec, k)}
    assert allowed, f"{cid}: none of the test names are accepted by the connector"
    with user_scope.acting_as(a):
        out = connectors.set_credentials(cid, allowed)
        assert out["ok"] and set(out["set"]) == set(allowed)
        for k, v in allowed.items():
            assert credentials.get(k) == v and os.environ.get(k) == v      # the tool will see A's value
        assert json.dumps(connectors._scrub(connectors.connector_view(cid))).count(next(iter(allowed.values()))) == 0
    with user_scope.acting_as(b):
        for k in allowed:
            assert os.environ.get(k) is None and credentials.get(k) is None  # B sees none of A's credentials
        assert all(f["is_set"] is False for f in connectors.connector_view(cid)["fields"])
    assert not Path(connectors.env_path()).is_file() or not any(
        v in Path(connectors.env_path()).read_text() for v in allowed.values()
    )                                                                       # never written to the server .env
    with user_scope.acting_as(a):
        connectors.disconnect(cid, None)
        assert all(credentials.get(k) is None for k in allowed)


def test_aws_named_accounts_are_per_user_and_disconnect_only_the_named_one(prod, users, monkeypatch):
    a, b = users
    credentials.install_isolation()
    monkeypatch.setattr(connectors, "_call_tool", lambda module, func, **kw: json.dumps({"accounts": [], "count": 0}))
    with user_scope.acting_as(a):
        connectors.set_credentials("aws", {
            "AWS_WORK_ACCESS_KEY_ID": "AKIAFAKEFAKEFAKE1234", "AWS_WORK_SECRET_ACCESS_KEY": "w" * 30,
            "AWS_LAB_ACCESS_KEY_ID": "AKIAFAKEFAKEFAKE5678", "AWS_LAB_SECRET_ACCESS_KEY": "l" * 30,
        })
        assert os.environ.get("AWS_WORK_ACCESS_KEY_ID") == "AKIAFAKEFAKEFAKE1234"
        connectors.disconnect("aws", "work")
        assert credentials.get("AWS_WORK_ACCESS_KEY_ID") is None
        assert credentials.get("AWS_LAB_ACCESS_KEY_ID") == "AKIAFAKEFAKEFAKE5678"   # only the named account went
    with user_scope.acting_as(b):
        assert os.environ.get("AWS_LAB_ACCESS_KEY_ID") is None
        assert credentials.names() == []
