"""Contract tests for the connectors API.

Tool calls that would touch the network or token files are stubbed.
Credential writes go to a temp env file, never the repo ``.env``.
``TestClient`` is used without a ``with`` block so the server lifespan
(deploy watcher, scheduler) does not start.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import time

import pytest
from fastapi.testclient import TestClient

import orchestrator.connectors as connectors

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}

CONNECTOR_KEYS = {
    "id",
    "name",
    "blurb",
    "category",
    "auth",
    "status",
    "status_detail",
    "accounts",
    "fields",
    "actions",
    "docs",
}
FIELD_KEYS = {"env", "label", "kind", "required", "is_set", "hint", "placeholder"}
ACCOUNT_KEYS = {"name", "identity", "state", "detail"}
ACTION_KEYS = {"start_auth", "complete_auth", "set_credentials", "disconnect"}
CATEGORIES = {
    "Email & Calendar",
    "Workspace",
    "Code & Deploy",
    "Money",
    "AI & Models",
    "Research",
    "On this Mac",
}
AUTHS = {"oauth", "token", "local", "browser"}
STATUSES = {"connected", "partial", "disconnected", "error", "unavailable"}

# Same markers the scrubber uses, so the leak guard and the scrubber agree.
_SECRET_MARKERS = (
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "ACCESS_KEY",
    "DATABASE_URL",
)


def _stub_call(module: str, func: str, **kwargs):
    action = kwargs.get("action")
    if module.endswith("google_integration"):
        if action == "start_headless_login":
            return json.dumps(
                {
                    "success": True,
                    "data": {
                        "status": "awaiting_authorization",
                        "account_name": kwargs.get("account_name"),
                        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth?client_id=unit-test-client",
                        "client_secret": "super-secret-value-should-not-leak",
                    },
                }
            )
        if action == "delink_account":
            return json.dumps({"success": True, "data": {"removed": True}})
        if action == "complete_headless_login":
            return json.dumps({"success": True, "data": {"account_name": kwargs.get("account_name")}})
        return json.dumps(
            {
                "success": True,
                "data": {
                    "count": 0,
                    "accounts": [],
                    "oauth_client_configured": False,
                },
            }
        )
    if module.endswith("outlook_integration"):
        if action == "logout":
            return json.dumps({"account": kwargs.get("account_name"), "status": "logged_out"})
        return json.dumps({"count": 0, "accounts": []})
    if module.endswith("notion_integration"):
        if action == "logout":
            return "Cleared cached OAuth token for Notion account 'aanya'."
        return "Notion accounts: 0 configured.\n"
    if module.endswith("github_integration"):
        return json.dumps({"ok": True, "action": action, "data": {"accounts": [], "count": 0}})
    if module.endswith("render_integration"):
        return json.dumps(
            {"success": True, "action": action, "data": {"accounts": []}, "error": None}
        )
    if module.endswith("godaddy_dns"):
        return json.dumps({"ok": True, "action": action, "data": {"accounts": []}})
    if module.endswith("aws_integration"):
        return json.dumps(
            {
                "ok": True,
                "action": action,
                "data": {
                    "env_accounts": [],
                    "profiles": [],
                    "default_chain_credentials_present": False,
                },
            }
        )
    if module.endswith("zerodha_integration"):
        if action == "list_accounts":
            return json.dumps({"accounts": [], "count": 0})
        if action == "login_url":
            return json.dumps(
                {
                    "login_url": "https://kite.trade/connect/login?api_key=unit-test-kite&v=3",
                    "api_key": "unit-test-kite-secret-value",
                    "account_name": kwargs.get("account_name") or "aanya",
                }
            )
        return json.dumps({"exchanged": True, "account_name": kwargs.get("account_name")})
    if module.endswith("entity_research"):
        return json.dumps(
            {
                "api_keys": {
                    "SERPAPI_API_KEY_or_SERP_API_KEY": {"configured": False},
                    "HIBP_API_KEY": {"configured": False},
                    "INTELX_API_KEY": {"configured": False},
                }
            }
        )
    raise AssertionError(f"unexpected tool call {module}.{func} action={action}")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    calls: list[tuple] = []

    def recording(module, func, **kwargs):
        calls.append((module, func, kwargs))
        return _stub_call(module, func, **kwargs)

    monkeypatch.setattr(connectors, "_call_tool", recording)
    monkeypatch.setattr(connectors, "_postgres_reachable", lambda: (False, None))

    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    # Reload rebinds server.connectors_api to the same module object, so the
    # stub installed above is what the routes call.
    yield TestClient(srv.app), srv, calls


def _secret_values() -> list[str]:
    found = []
    for key, value in os.environ.items():
        if not value or len(value) < 12:
            continue
        upper = key.upper()
        if upper == "DATABASE_URL" or any(marker in upper for marker in _SECRET_MARKERS):
            found.append(value)
    return found


def test_list_shape(client):
    api, _, _ = client
    response = api.get("/connectors", headers=GOOD)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"connectors", "generated_at"}
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00", body["generated_at"])
    rows = body["connectors"]
    assert rows
    assert len(rows) == len(connectors._catalog())
    ids = [row["id"] for row in rows]
    assert len(ids) == len(set(ids))
    for row in rows:
        assert set(row) == CONNECTOR_KEYS
        assert re.fullmatch(r"[a-z0-9_]+", row["id"])
        assert len(row["blurb"]) <= 48
        assert row["category"] in CATEGORIES
        assert row["auth"] in AUTHS
        assert row["status"] in STATUSES
        if row["status"] == "connected":
            assert row["status_detail"] is None
        else:
            assert isinstance(row["status_detail"], str) and row["status_detail"]
            assert "\n" not in row["status_detail"]
        assert set(row["actions"]) == ACTION_KEYS
        assert all(isinstance(row["actions"][key], bool) for key in ACTION_KEYS)
        assert isinstance(row["accounts"], list)
        for account in row["accounts"]:
            assert set(account) == ACCOUNT_KEYS
            assert account["state"] in {"ok", "expired", "error"}
        assert isinstance(row["fields"], list)
        for field in row["fields"]:
            assert set(field) == FIELD_KEYS
            assert field["kind"] in {"secret", "text"}
            assert isinstance(field["is_set"], bool)
            assert isinstance(field["required"], bool)


def test_list_requires_auth(client):
    api, _, _ = client
    assert api.get("/connectors").status_code == 401
    bad = api.get("/connectors", headers={"Authorization": "Bearer wrong-token"})
    assert bad.status_code == 401
    assert "error" in bad.json()


def test_list_does_not_leak_secret_env_values(client):
    api, _, _ = client
    text = api.get("/connectors", headers=GOOD).text
    for secret in _secret_values():
        assert secret not in text


def test_credentials_unknown_connector_is_404(client, tmp_path, monkeypatch):
    api, _, _ = client
    env = tmp_path / ".env"
    env.write_text("OTHER=1\n")
    monkeypatch.setenv("AANYA_CONNECTORS_ENV_FILE", str(env))
    response = api.post(
        "/connectors/not_a_connector/credentials",
        headers=GOOD,
        json={"values": {"TRELLO_API_KEY": "should-not-be-written"}},
    )
    assert response.status_code == 404
    assert "error" in response.json()
    assert env.read_text() == "OTHER=1\n"
    assert "should-not-be-written" not in response.text


def test_credentials_undeclared_key_is_400(client, tmp_path, monkeypatch):
    api, _, _ = client
    env = tmp_path / ".env"
    env.write_text("OTHER=1\n")
    monkeypatch.setenv("AANYA_CONNECTORS_ENV_FILE", str(env))
    response = api.post(
        "/connectors/trello/credentials",
        headers=GOOD,
        json={"values": {"NOT_A_REAL_ENV": "should-not-be-written"}},
    )
    assert response.status_code == 400
    assert "error" in response.json()
    assert env.read_text() == "OTHER=1\n"
    assert "should-not-be-written" not in response.text


def test_credentials_malformed_body_is_400(client):
    api, _, _ = client
    response = api.post(
        "/connectors/trello/credentials",
        headers={**GOOD, "Content-Type": "application/json"},
        content=b"not-json",
    )
    assert response.status_code == 400
    assert response.json()["error"]


def test_credentials_write_updates_env_and_process(client, tmp_path, monkeypatch):
    api, _, _ = client
    env = tmp_path / ".env"
    env.write_text('# keep me\nOTHER=1\nexport TRELLO_API_KEY="old-value"\n\n')
    monkeypatch.setenv("AANYA_CONNECTORS_ENV_FILE", str(env))
    key_value = "unit-test-trello-key-9f3a"
    token_value = "unit-test-trello-token-9f3a"
    saved = {name: os.environ.get(name) for name in ("TRELLO_API_KEY", "TRELLO_API_TOKEN")}
    try:
        response = api.post(
            "/connectors/trello/credentials",
            headers=GOOD,
            json={"values": {"TRELLO_API_KEY": key_value, "TRELLO_API_TOKEN": token_value}},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["set"] == ["TRELLO_API_KEY", "TRELLO_API_TOKEN"]
        assert body["status"]["id"] == "trello"
        assert key_value not in response.text
        assert token_value not in response.text
        assert "old-value" not in response.text
        text = env.read_text()
        assert text.startswith("# keep me\nOTHER=1\n")
        assert 'export TRELLO_API_KEY="unit-test-trello-key-9f3a"\n' in text
        assert text.count("TRELLO_API_KEY=") == 1
        assert text.count("TRELLO_API_TOKEN=") == 1
        assert os.environ["TRELLO_API_KEY"] == key_value
        assert os.environ["TRELLO_API_TOKEN"] == token_value
        assert (tmp_path / ".env.bak").read_text().startswith("# keep me\n")
    finally:
        for name, previous in saved.items():
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous


def test_auth_start_rejected_for_token_and_local(client):
    api, _, _ = client
    for connector_id in ("trello", "notion"):
        response = api.post(f"/connectors/{connector_id}/auth/start", headers=GOOD, json={})
        assert response.status_code == 409
        assert "error" in response.json()


def test_only_api_integrations_are_connectors(client):
    """The tab lists services a user signs into; local-machine tools, research
    helpers and the platform's model keys are tools, not connectors."""
    api, _, _ = client
    ids = [c["id"] for c in api.get("/connectors", headers=GOOD).json()["connectors"]]
    assert ids == ["google", "outlook", "notion", "trello", "github", "render", "godaddy", "aws", "models"]
    for hidden in ("whatsapp", "teams", "contacts", "meetings", "instagram", "image_harvester",
                   "entity_research", "web_search", "zerodha", "google_classroom"):
        assert api.get(f"/connectors/{hidden}", headers=GOOD).status_code == 404, hidden


def test_google_auth_start_is_paste_back_and_drops_secrets(client):
    api, _, calls = client
    response = api.post(
        "/connectors/google/auth/start",
        headers=GOOD,
        json={"account_name": "aanya"},
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"mode", "auth_url", "instructions", "account_name"}
    assert body["mode"] == "paste_back"
    assert body["auth_url"].startswith("https://accounts.google.com/")
    assert body["account_name"] == "aanya"
    assert "super-secret-value-should-not-leak" not in response.text
    assert any(
        kwargs.get("action") == "start_headless_login" and kwargs.get("account_name") == "aanya"
        for _module, _func, kwargs in calls
    )


def test_disconnect_without_delink_says_so(client):
    api, _, _ = client
    response = api.post(
        "/connectors/trello/disconnect",
        headers=GOOD,
        json={"account_name": "default"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "no per-account" in body["error"]


def test_disconnect_oauth_routes_to_delink(client):
    api, _, calls = client
    response = api.post(
        "/connectors/google/disconnect",
        headers=GOOD,
        json={"account_name": "aanya"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["status"]["id"] == "google"
    assert any(
        module.endswith("google_integration")
        and kwargs.get("action") == "delink_account"
        and kwargs.get("account_name") == "aanya"
        for module, _func, kwargs in calls
    )


def test_unknown_id_on_auth_and_disconnect_is_404(client):
    api, _, _ = client
    start = api.post("/connectors/no_such/auth/start", headers=GOOD, json={})
    complete = api.post(
        "/connectors/no_such/auth/complete",
        headers=GOOD,
        json={"callback": "http://localhost/callback?code=abc", "account_name": "a"},
    )
    disconnect = api.post(
        "/connectors/no_such/disconnect",
        headers=GOOD,
        json={"account_name": "a"},
    )
    assert start.status_code == 404
    assert complete.status_code == 404
    assert disconnect.status_code == 404
    assert "error" in start.json()


def test_auth_complete_missing_callback_is_400_and_token_connector_is_409(client):
    api, _, _ = client
    missing = api.post(
        "/connectors/google/auth/complete",
        headers=GOOD,
        json={"account_name": "aanya"},
    )
    assert missing.status_code == 400
    rejected = api.post(
        "/connectors/trello/auth/complete",
        headers=GOOD,
        json={"callback": "http://localhost/callback?code=abc"},
    )
    assert rejected.status_code == 409


def test_one_failing_probe_does_not_sink_the_list(client, monkeypatch):
    def boom(_spec):
        raise RuntimeError("disk fell over")

    monkeypatch.setattr(connectors, "_PROBES", {**connectors._PROBES, "trello": boom})
    api, _, _ = client
    response = api.get("/connectors", headers=GOOD)
    assert response.status_code == 200
    trello = next(row for row in response.json()["connectors"] if row["id"] == "trello")
    assert trello["status"] == "error"
    assert "disk fell over" in trello["status_detail"]


_FAKE_GOOGLE_CREDS = {
    "client_id": "unit-test-client",
    "client_secret": "unit-test-secret",
    "redirect_uri": "http://localhost/callback",
}


def test_account_email_is_identity():
    accounts = connectors._safe_accounts_from_list(
        [{"account_name": "personal", "email": "ada@example.com", "authenticated": True}],
        authed_key="authenticated",
    )
    assert accounts == [
        {
            "name": "personal",
            "identity": "ada@example.com",
            "state": "ok",
            "detail": None,
        }
    ]


def test_account_login_is_identity():
    accounts = connectors._safe_accounts_from_list(
        [{"account_name": "work", "login": "Harsh0707005"}]
    )
    assert accounts[0]["identity"] == "Harsh0707005"
    assert accounts[0]["name"] == "work"


def test_long_identity_fallbacks_are_dropped():
    long = "x" * 81
    for key in ("email", "login", "username"):
        accounts = connectors._safe_accounts_from_list(
            [{"account_name": "a", key: long}]
        )
        assert accounts[0]["identity"] is None, key


def test_google_list_accounts_uses_cached_email_without_network(monkeypatch):
    import orchestrator.tools.google_integration as gi

    monkeypatch.setattr(gi, "_discover_logged_in_accounts", lambda: ["personal"])
    monkeypatch.setattr(
        gi,
        "_load_cached_tokens",
        lambda _name: {
            "access_token": "tok",
            "refresh_token": "ref",
            "expires_at": time.time() + 3600,
            "email": "ada@example.com",
        },
    )

    def _network(*_a, **_k):
        raise AssertionError("network call")

    monkeypatch.setattr(gi, "_http_json", _network)
    monkeypatch.setattr(gi, "_get_access_token", _network)
    result = gi._list_accounts(_FAKE_GOOGLE_CREDS)
    assert result["accounts"][0]["email"] == "ada@example.com"
    assert result["accounts"][0]["account_name"] == "personal"


def test_google_list_accounts_lookup_failure_leaves_email_none(monkeypatch):
    import orchestrator.tools.google_integration as gi

    monkeypatch.setattr(gi, "_discover_logged_in_accounts", lambda: ["personal"])
    monkeypatch.setattr(
        gi,
        "_load_cached_tokens",
        lambda _name: {
            "access_token": "tok",
            "expires_at": time.time() + 3600,
        },
    )

    def _fail(*_a, **_k):
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(gi, "_get_access_token", lambda *_a, **_k: "tok")
    monkeypatch.setattr(gi, "_http_json", _fail)
    result = gi._list_accounts(_FAKE_GOOGLE_CREDS)
    assert result["count"] == 1
    assert result["accounts"][0]["email"] is None


def test_github_list_accounts_user_failure_omits_identity(monkeypatch):
    import orchestrator.tools.github_integration as gh

    monkeypatch.setattr(gh, "_discover_accounts", lambda environ=None: ["work"])
    monkeypatch.setenv("GITHUB_WORK_TOKEN", "ghp_unit_test_token")

    def _fail(*_a, **_k):
        raise gh.requests.RequestException("down")

    monkeypatch.setattr(gh.requests, "get", _fail)
    result = gh._list_accounts()
    assert result["count"] == 1
    assert result["accounts"][0]["account_name"] == "work"
    assert "identity" not in result["accounts"][0]
    assert "ghp_unit_test_token" not in json.dumps(result)


def test_slow_probe_is_bounded(client, monkeypatch):
    def slow(_spec):
        time.sleep(2)
        return {"id": "trello", "status": "connected", "status_detail": None}

    monkeypatch.setattr(connectors, "_PROBES", {**connectors._PROBES, "trello": slow})
    monkeypatch.setattr(connectors, "_PROBE_TIMEOUT_S", 0.4)
    api, _, _ = client
    started = time.monotonic()
    response = api.get("/connectors", headers=GOOD)
    elapsed = time.monotonic() - started
    assert elapsed < 3
    assert response.status_code == 200
    trello = next(row for row in response.json()["connectors"] if row["id"] == "trello")
    assert trello["status"] == "error"
    assert "timed out" in trello["status_detail"]
