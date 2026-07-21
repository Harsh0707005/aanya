"""Hermetic tests for outlook_integration (HTTP/browser mocked; no live network)."""

from __future__ import annotations

import json
import os
import time
import urllib.error
from pathlib import Path
from typing import Any, Callable
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools import outlook_integration as oi
from orchestrator.tools.outlook_integration import (
    _clear_token_cache,
    _outlook_integration,
    _persist_tokens,
)
from orchestrator.tools.registry import registered_names


_TOKEN_RESPONSE = {
    "token_type": "Bearer",
    "expires_in": 3600,
    "access_token": "fake-access-token",
    "refresh_token": "fake-refresh-token",
    "scope": "openid offline_access User.Read Mail.Read Calendars.Read",
}

_ZENTRA_EMAILS = {
    "value": [
        {
            "id": "msg1",
            "subject": "Welcome to ZENTRA",
            "from": {"emailAddress": {"address": "boss@zentra.example", "name": "Boss"}},
            "receivedDateTime": "2026-07-21T10:00:00Z",
            "isRead": False,
            "bodyPreview": "Hello from ZENTRA",
            "webLink": "https://outlook.office.com/mail/msg1",
        },
        {
            "id": "msg2",
            "subject": "Project update",
            "from": {"emailAddress": {"address": "peer@zentra.example", "name": "Peer"}},
            "receivedDateTime": "2026-07-20T09:00:00Z",
            "isRead": True,
            "bodyPreview": "Status on project",
            "webLink": "https://outlook.office.com/mail/msg2",
        },
    ]
}

_PERSONAL_EMAILS = {
    "value": [
        {
            "id": "p1",
            "subject": "Personal note",
            "from": {"emailAddress": {"address": "friend@example.com"}},
            "receivedDateTime": "2026-07-21T08:00:00Z",
            "isRead": True,
            "bodyPreview": "Hey",
            "webLink": "https://outlook.office.com/mail/p1",
        }
    ]
}

_CALENDAR_RESPONSE = {
    "value": [
        {
            "id": "evt1",
            "subject": "Team standup",
            "start": {"dateTime": "2026-07-22T09:00:00.0000000", "timeZone": "UTC"},
            "end": {"dateTime": "2026-07-22T09:30:00.0000000", "timeZone": "UTC"},
            "location": {"displayName": "Zoom"},
            "organizer": {"emailAddress": {"address": "lead@zentra.example"}},
            "isAllDay": False,
            "webLink": "https://outlook.office.com/calendar/evt1",
        }
    ]
}

_PROFILE_RESPONSE = {
    "id": "user-guid-1",
    "displayName": "ZENTRA User",
    "mail": "user@zentra.example",
    "userPrincipalName": "user@zentra.example",
    "jobTitle": "Engineer",
    "officeLocation": "HQ",
    "mobilePhone": None,
}

_SEARCH_BOSS = {
    "value": [
        {
            "id": "msg-boss",
            "subject": "From the boss",
            "from": {
                "emailAddress": {"address": "boss@personal.example", "name": "Boss"}
            },
            "receivedDateTime": "2026-07-19T12:00:00Z",
            "isRead": False,
            "bodyPreview": "Please review this by EOD",
            "webLink": "https://outlook.office.com/mail/msg-boss",
            "parentFolderId": "inbox-id",
        }
    ]
}


def _env_for(account: str, *, with_secret: bool = True) -> dict[str, str]:
    prefix = f"OUTLOOK_{account.upper()}"
    env = {
        f"{prefix}_TENANT_ID": f"tenant-{account}",
        f"{prefix}_CLIENT_ID": f"client-{account}",
    }
    if with_secret:
        env[f"{prefix}_CLIENT_SECRET"] = f"secret-{account}"
    return env


def _seed_tokens(account: str, **extra: Any) -> None:
    entry = {
        "access_token": f"token-{account}",
        "refresh_token": f"refresh-{account}",
        "expires_at": time.time() + 3600,
    }
    entry.update(extra)
    _persist_tokens(account, entry)


def _mock_urlopen(route: Callable[..., Any]):
    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = getattr(req, "get_method", lambda: "GET")()
        payload = route(method, url, req)
        if isinstance(payload, Exception):
            raise payload
        body = json.dumps(payload).encode("utf-8")
        resp = MagicMock()
        resp.read.return_value = body
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    return _urlopen


@pytest.fixture(autouse=True)
def _reset_tokens(tmp_path: Path):
    _clear_token_cache()
    # Isolate on-disk token cache so tests never touch ~/.aanya.
    with patch.object(oi, "_TOKEN_DIR", tmp_path / "outlook_tokens"):
        yield
    _clear_token_cache()


def test_only_one_outlook_tool_registered():
    names = registered_names()
    outlook = [n for n in names if "outlook" in n]
    assert outlook == ["outlook_integration"]
    assert "outlook_zentra" not in names


def test_list_configured_outlook_accounts():
    """List all configured Outlook accounts (zentra + personal)."""
    env = {**_env_for("zentra"), **_env_for("personal", with_secret=False)}
    _seed_tokens("zentra")
    with patch.dict("os.environ", env, clear=False):
        result = _outlook_integration(action="list_accounts")

    assert not result.startswith("error:"), result
    data = json.loads(result)
    by_name = {a["account_name"]: a for a in data["accounts"]}
    assert "zentra" in by_name
    assert "personal" in by_name
    assert by_name["zentra"]["authenticated"] is True
    assert by_name["personal"]["authenticated"] is False
    assert by_name["zentra"]["has_client_secret"] is True
    assert by_name["personal"]["has_client_secret"] is False
    assert data["count"] >= 2


def test_get_inbox_emails_for_zentra_account():
    """Get inbox emails for the zentra account via account_name (uses /me)."""
    env = _env_for("zentra")
    _seed_tokens("zentra")

    def route(method, url, req):
        if "oauth2/v2.0/token" in url:
            raise AssertionError("should use cached access token, not request a new one")
        if "/me/mailFolders/inbox/messages" in url:
            return _ZENTRA_EMAILS
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _outlook_integration(
            action="get_emails", account_name="zentra", folder="inbox"
        )

    assert not result.startswith("error:"), result
    data = json.loads(result)
    assert data["account"] == "zentra"
    assert data["folder"] == "inbox"
    assert data["count"] == 2
    assert data["emails"][0]["subject"] == "Welcome to ZENTRA"
    assert data["emails"][1]["from"] == "peer@zentra.example"


def test_switch_accounts_via_account_name():
    """Same action against two different accounts uses the right cached tokens."""
    env = {**_env_for("zentra"), **_env_for("personal")}
    _seed_tokens("zentra")
    _seed_tokens("personal")
    seen_auth: list[str] = []

    def route(method, url, req):
        if "oauth2/v2.0/token" in url:
            raise AssertionError("should not hit token endpoint with valid caches")
        if "/me/mailFolders/inbox/messages" in url:
            auth = req.headers.get("Authorization") or req.get_header("Authorization")
            seen_auth.append(str(auth))
            if "token-zentra" in str(auth):
                return _ZENTRA_EMAILS
            if "token-personal" in str(auth):
                return _PERSONAL_EMAILS
            raise AssertionError(f"unexpected auth: {auth}")
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        zentra = json.loads(
            _outlook_integration(action="get_emails", account_name="zentra")
        )
        personal = json.loads(
            _outlook_integration(action="get_emails", account_name="PERSONAL")
        )

    assert zentra["account"] == "zentra"
    assert zentra["count"] == 2
    assert personal["account"] == "personal"
    assert personal["count"] == 1
    assert personal["emails"][0]["subject"] == "Personal note"
    assert any("token-zentra" in a for a in seen_auth)
    assert any("token-personal" in a for a in seen_auth)


def test_default_account_when_account_name_omitted():
    """Omitting account_name uses the first discovered account (sorted)."""
    env = {**_env_for("zentra"), **_env_for("personal")}
    _seed_tokens("personal")

    def route(method, url, req):
        if "/me/mailFolders/inbox/messages" in url:
            auth = req.headers.get("Authorization") or req.get_header("Authorization")
            assert "token-personal" in str(auth)
            return _PERSONAL_EMAILS
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _outlook_integration(action="get_emails")

    data = json.loads(result)
    assert data["account"] == "personal"


def test_search_emails_from_boss_in_personal_account():
    env = _env_for("personal")
    _seed_tokens("personal")

    def route(method, url, req):
        if "/me/messages" in url and ("$search" in url or "%24search" in url):
            header_val = (
                req.headers.get("ConsistencyLevel")
                or req.headers.get("Consistencylevel")
                or req.get_header("Consistencylevel")
            )
            assert header_val == "eventual"
            return _SEARCH_BOSS
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _outlook_integration(
            action="search_emails",
            account_name="personal",
            query="from:boss",
        )

    assert not result.startswith("error:"), result
    data = json.loads(result)
    assert data["account"] == "personal"
    assert data["query"] == "from:boss"
    assert data["count"] == 1
    assert "boss" in (data["emails"][0]["from"] or "").lower()


def test_show_calendar_events_for_zentra_account():
    env = _env_for("zentra")
    _seed_tokens("zentra")

    def route(method, url, req):
        if "/me/calendar/events" in url:
            return _CALENDAR_RESPONSE
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _outlook_integration(action="get_calendar", account_name="zentra")

    assert not result.startswith("error:"), result
    data = json.loads(result)
    assert data["account"] == "zentra"
    assert data["count"] == 1
    assert data["events"][0]["subject"] == "Team standup"
    assert data["events"][0]["location"] == "Zoom"


def test_get_profile_for_zentra_account():
    env = _env_for("zentra")
    _seed_tokens("zentra")

    def route(method, url, req):
        # Profile is GET /me with $select — not mail/calendar paths.
        if url.rstrip("/").endswith("/me") or "/me?" in url or "/me%3F" in url.lower():
            if "/mailFolders" in url or "/calendar" in url or "/messages" in url:
                raise AssertionError(f"unexpected: {url}")
            return _PROFILE_RESPONSE
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _outlook_integration(action="get_profile", account_name="zentra")

    assert not result.startswith("error:"), result
    data = json.loads(result)
    assert data["account"] == "zentra"
    assert data["profile"]["displayName"] == "ZENTRA User"
    assert data["profile"]["mail"] == "user@zentra.example"


def test_no_accounts_configured():
    cleared = {
        k: ""
        for k in list(os.environ)
        if k.startswith("OUTLOOK_") and k.endswith("_TENANT_ID")
    }
    with patch.dict("os.environ", cleared, clear=False):
        result = _outlook_integration(action="get_emails")
    assert result.startswith("error:")
    assert "no Outlook accounts configured" in result


def test_unknown_account_name():
    env = _env_for("zentra")
    with patch.dict("os.environ", env, clear=False):
        result = _outlook_integration(action="get_emails", account_name="missing")
    assert result.startswith("error:")
    assert "not found" in result
    assert "zentra" in result


def test_search_requires_query():
    env = _env_for("zentra")
    with patch.dict("os.environ", env, clear=False):
        result = _outlook_integration(action="search_emails", account_name="zentra")
    assert result.startswith("error:")
    assert "query is required" in result


def test_missing_folder_returns_empty_emails():
    env = _env_for("zentra")
    _seed_tokens("zentra")

    def route(method, url, req):
        if "/me/mailFolders/" in url:
            err = urllib.error.HTTPError(
                url, 404, "Not Found", hdrs=None, fp=MagicMock()
            )
            err.fp.read.return_value = b'{"error":{"code":"ErrorItemNotFound"}}'
            raise err
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _outlook_integration(
            action="get_emails", account_name="zentra", folder="does-not-exist"
        )

    assert not result.startswith("error:"), result
    data = json.loads(result)
    assert data["count"] == 0
    assert data["emails"] == []


def test_token_refresh_on_401():
    """Expired access token triggers refresh_token grant, then retries Graph."""
    env = _env_for("zentra")
    _seed_tokens("zentra", access_token="expired-token")
    calls = {"refresh": 0, "graph": 0}

    def route(method, url, req):
        if "oauth2/v2.0/token" in url:
            body = req.data.decode("utf-8") if req.data else ""
            assert "grant_type=refresh_token" in body
            assert "grant_type=client_credentials" not in body
            assert "grant_type=authorization_code" not in body
            calls["refresh"] += 1
            return {
                "access_token": "refreshed-token",
                "expires_in": 3600,
                "refresh_token": "fake-refresh-token",
            }
        if "/me/mailFolders/inbox/messages" in url:
            calls["graph"] += 1
            auth = req.headers.get("Authorization") or req.get_header("Authorization")
            if auth and "refreshed-token" in str(auth):
                return _ZENTRA_EMAILS
            if calls["graph"] == 1:
                err = urllib.error.HTTPError(
                    url, 401, "Unauthorized", hdrs=None, fp=MagicMock()
                )
                err.fp.read.return_value = b'{"error":"InvalidAuthenticationToken"}'
                raise err
            return _ZENTRA_EMAILS
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _outlook_integration(action="get_emails", account_name="zentra")

    assert not result.startswith("error:"), result
    assert calls["refresh"] >= 1
    data = json.loads(result)
    assert data["count"] == 2


def test_login_opens_browser_and_exchanges_code():
    """action=login runs auth-code flow: browser + code exchange + cache."""
    env = _env_for("zentra")
    authorize_urls: list[str] = []

    def fake_auth_flow(creds):
        assert creds["account_name"] == "zentra"
        assert creds["client_id"] == "client-zentra"
        return _TOKEN_RESPONSE

    with patch.dict("os.environ", env, clear=False), patch.object(
        oi, "_run_auth_code_flow", side_effect=fake_auth_flow
    ) as mock_flow, patch.object(oi, "webbrowser") as _wb:
        result = _outlook_integration(action="login", account_name="zentra")

    assert not result.startswith("error:"), result
    data = json.loads(result)
    assert data["status"] == "authenticated"
    assert data["account"] == "zentra"
    assert data["has_refresh_token"] is True
    mock_flow.assert_called_once()

    cached = oi._load_cached_tokens("zentra")
    assert cached is not None
    assert cached["access_token"] == "fake-access-token"
    assert cached["refresh_token"] == "fake-refresh-token"


def test_login_builds_authorize_url_with_pkce():
    creds = {
        "tenant_id": "tenant-zentra",
        "client_id": "client-zentra",
        "client_secret": "secret-zentra",
        "redirect_uri": "http://localhost:8765/callback",
        "prefix": "OUTLOOK_ZENTRA",
        "account_name": "zentra",
    }
    url = oi._build_authorize_url(
        creds, state="abc", code_challenge="challenge123"
    )
    assert "login.microsoftonline.com/tenant-zentra/oauth2/v2.0/authorize" in url
    assert "response_type=code" in url
    assert "code_challenge=challenge123" in url
    assert "code_challenge_method=S256" in url
    assert "offline_access" in url
    assert "Mail.Read" in url


def test_exchange_code_uses_authorization_code_grant():
    env = _env_for("zentra")
    seen_bodies: list[str] = []

    def route(method, url, req):
        assert "oauth2/v2.0/token" in url
        body = req.data.decode("utf-8") if req.data else ""
        seen_bodies.append(body)
        assert "grant_type=authorization_code" in body
        assert "grant_type=client_credentials" not in body
        assert "code=the-code" in body
        assert "code_verifier=" in body
        assert "client_secret=secret-zentra" in body
        return _TOKEN_RESPONSE

    creds = {
        "tenant_id": "tenant-zentra",
        "client_id": "client-zentra",
        "client_secret": "secret-zentra",
        "redirect_uri": "http://localhost:8765/callback",
        "prefix": "OUTLOOK_ZENTRA",
        "account_name": "zentra",
    }
    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        payload = oi._exchange_code(
            creds, code="the-code", code_verifier="verifier"
        )

    assert payload["access_token"] == "fake-access-token"
    assert seen_bodies


def test_logout_clears_cached_tokens():
    env = _env_for("zentra")
    _seed_tokens("zentra")
    assert oi._load_cached_tokens("zentra") is not None

    with patch.dict("os.environ", env, clear=False):
        result = _outlook_integration(action="logout", account_name="zentra")

    data = json.loads(result)
    assert data["status"] == "logged_out"
    assert oi._load_cached_tokens("zentra") is None


def test_auto_login_when_no_cached_token():
    """Graph call with no cache triggers interactive auth-code flow."""
    env = _env_for("zentra")

    def fake_auth_flow(creds):
        return _TOKEN_RESPONSE

    def route(method, url, req):
        if "oauth2/v2.0/token" in url:
            raise AssertionError("token exchange should happen inside auth flow mock")
        if "/me/mailFolders/inbox/messages" in url:
            auth = req.headers.get("Authorization") or req.get_header("Authorization")
            assert "fake-access-token" in str(auth)
            return _ZENTRA_EMAILS
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch.object(
        oi, "_run_auth_code_flow", side_effect=fake_auth_flow
    ) as mock_flow, patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _outlook_integration(action="get_emails", account_name="zentra")

    assert not result.startswith("error:"), result
    mock_flow.assert_called_once()
    data = json.loads(result)
    assert data["count"] == 2


def test_never_uses_client_credentials_grant():
    """Refresh path must not fall back to client_credentials."""
    env = _env_for("zentra")
    # Seed only a refresh token (expired access).
    _persist_tokens(
        "zentra",
        {
            "access_token": "stale",
            "refresh_token": "refresh-zentra",
            "expires_at": 0,
        },
    )
    grants: list[str] = []

    def route(method, url, req):
        if "oauth2/v2.0/token" in url:
            body = req.data.decode("utf-8") if req.data else ""
            if "grant_type=refresh_token" in body:
                grants.append("refresh_token")
                return {
                    "access_token": "new-access",
                    "expires_in": 3600,
                    "refresh_token": "refresh-zentra",
                }
            if "grant_type=client_credentials" in body:
                grants.append("client_credentials")
                raise AssertionError("client_credentials must not be used")
            grants.append(body)
            raise AssertionError(f"unexpected grant: {body}")
        if "/me/mailFolders/inbox/messages" in url:
            return _ZENTRA_EMAILS
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _outlook_integration(action="get_emails", account_name="zentra")

    assert not result.startswith("error:"), result
    assert grants == ["refresh_token"]
    assert "client_credentials" not in grants


def test_account_discovered_without_client_secret():
    """Delegated public clients only need TENANT_ID + CLIENT_ID."""
    env = _env_for("zentra", with_secret=False)
    # Explicitly blank any real CLIENT_SECRET that may already be in the env.
    env["OUTLOOK_ZENTRA_CLIENT_SECRET"] = ""
    with patch.dict("os.environ", env, clear=False):
        result = _outlook_integration(action="list_accounts")
    data = json.loads(result)
    names = {a["account_name"] for a in data["accounts"]}
    assert "zentra" in names
    zentra = next(a for a in data["accounts"] if a["account_name"] == "zentra")
    assert zentra["has_client_secret"] is False


def test_invalid_action():
    result = _outlook_integration(action="send_email")
    assert result.startswith("error:")
    assert "invalid action" in result


def test_tokens_persisted_to_disk(tmp_path: Path):
    """_persist_tokens writes under the (patched) token dir."""
    _persist_tokens(
        "zentra",
        {
            "access_token": "disk-token",
            "refresh_token": "disk-refresh",
            "expires_at": time.time() + 1000,
        },
    )
    path = oi._TOKEN_DIR / "zentra.json"
    assert path.is_file()
    data = json.loads(path.read_text())
    assert data["access_token"] == "disk-token"

    _clear_token_cache()
    reloaded = oi._load_cached_tokens("zentra")
    assert reloaded is not None
    assert reloaded["access_token"] == "disk-token"
