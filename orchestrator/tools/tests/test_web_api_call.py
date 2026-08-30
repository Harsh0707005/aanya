"""Tests for web_api_call — replaying a captured API with the live browser
session. All boundaries (CDP alive, cookie read, the HTTP call) are mocked;
never touches a real browser or network."""

from __future__ import annotations

import json

import pytest

from orchestrator.tools import web_api_call as wac
from orchestrator.tools.registry import all_schemas, parallel_safe


class _FakeResp:
    def __init__(self, status=200, text="", headers=None, json_obj=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}
        self._json = json_obj

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


@pytest.fixture
def patched(monkeypatch):
    """Browser alive, a fixed live session, and a capturing fake requests.request.
    Returns the dict the request was made with so tests can assert headers/body."""
    monkeypatch.setattr(wac.browser_mcp, "cdp_alive", lambda *a, **k: True)
    monkeypatch.setattr(
        wac.browser_mcp,
        "session_cookies",
        lambda host, *a, **k: {"li_at": "SECRET_AUTH_VALUE", "JSESSIONID": '"ajax:9988"'},
    )
    captured = {}

    def _fake_request(method, url, headers=None, data=None, timeout=None, allow_redirects=None):
        captured.update(method=method, url=url, headers=headers, data=data)
        resp = captured.get("_resp")
        if resp is None:
            return _FakeResp(200, text="ok")
        if isinstance(resp, Exception):
            raise resp
        return resp

    monkeypatch.setattr(wac.requests, "request", _fake_request)
    return captured


def test_rejects_non_http_url(patched):
    assert wac._web_api_call("ftp://x/y").startswith("error:")
    assert "url" in wac._web_api_call("not a url").lower()


def test_rejects_bad_method(patched):
    out = wac._web_api_call("https://x.com/a", method="FROBNICATE")
    assert out.startswith("error:") and "method" in out.lower()


def test_errors_when_browser_not_running(monkeypatch):
    monkeypatch.setattr(wac.browser_mcp, "cdp_alive", lambda *a, **k: False)
    out = wac._web_api_call("https://x.com/a")
    assert out.startswith("error:") and "browser" in out.lower()


def test_errors_when_no_session_and_not_allowed(monkeypatch):
    monkeypatch.setattr(wac.browser_mcp, "cdp_alive", lambda *a, **k: True)
    monkeypatch.setattr(wac.browser_mcp, "session_cookies", lambda *a, **k: {})
    out = wac._web_api_call("https://www.linkedin.com/voyager/api/x")
    assert out.startswith("error:") and "signed in" in out.lower()


def test_public_endpoint_allowed_with_no_session(monkeypatch):
    monkeypatch.setattr(wac.browser_mcp, "cdp_alive", lambda *a, **k: True)
    monkeypatch.setattr(wac.browser_mcp, "session_cookies", lambda *a, **k: {})
    cap = {}

    def _fake(method, url, headers=None, data=None, timeout=None, allow_redirects=None):
        cap.update(headers=headers)
        return _FakeResp(200, text="pong")

    monkeypatch.setattr(wac.requests, "request", _fake)
    out = wac._web_api_call("https://api.pub/x", allow_no_session=True)
    assert "200" in out
    assert "Cookie" not in (cap["headers"] or {})  # nothing to attach


def test_get_200_json_is_pretty_printed(patched):
    patched["_resp"] = _FakeResp(
        200, headers={"Content-Type": "application/json"}, json_obj={"count": 3, "items": []}
    )
    out = wac._web_api_call("https://www.linkedin.com/voyager/api/messaging")
    assert "200" in out
    assert '"count": 3' in out  # indented JSON


def test_live_cookies_are_attached_and_uneditable(patched):
    # caller tries to override Cookie AND add a content-type
    wac._web_api_call(
        "https://www.linkedin.com/voyager/api/x",
        headers={"Cookie": "FORGED=1", "content-type": "application/json"},
    )
    sent = patched["headers"]
    assert "li_at=SECRET_AUTH_VALUE" in sent["Cookie"]  # real session used
    assert "FORGED=1" not in sent["Cookie"]  # caller could not override it
    assert sent["content-type"] == "application/json"  # other headers merged


def test_csrf_from_cookie_is_attached_quotes_stripped(patched):
    wac._web_api_call(
        "https://www.linkedin.com/voyager/api/x", csrf_from_cookie="JSESSIONID"
    )
    assert patched["headers"]["csrf-token"] == "ajax:9988"  # quotes stripped


def test_secret_values_never_appear_in_output(patched):
    patched["_resp"] = _FakeResp(200, text="fine")
    out = wac._web_api_call(
        "https://www.linkedin.com/voyager/api/x", csrf_from_cookie="JSESSIONID"
    )
    assert "SECRET_AUTH_VALUE" not in out
    assert "ajax:9988" not in out
    # only the count/host is surfaced
    assert "cookie(s) attached" in out


def test_redirect_to_login_flags_expired_session(patched):
    patched["_resp"] = _FakeResp(302, headers={"Location": "https://www.linkedin.com/uas/login"})
    out = wac._web_api_call("https://www.linkedin.com/voyager/api/x")
    assert "session expired" in out.lower() or "expired" in out.lower()
    assert "sign in" in out.lower()


def test_redirect_elsewhere_is_not_followed(patched):
    patched["_resp"] = _FakeResp(302, headers={"Location": "https://x.com/next"})
    out = wac._web_api_call("https://x.com/a")
    assert "not followed" in out.lower()
    assert "x.com/next" in out


def test_401_gives_recovery_guidance(patched):
    patched["_resp"] = _FakeResp(401, text="no")
    out = wac._web_api_call("https://x.com/a")
    assert "401" in out
    assert "fall back" in out.lower()


def test_429_says_do_not_loop(patched):
    patched["_resp"] = _FakeResp(429, text="slow down")
    out = wac._web_api_call("https://x.com/a")
    assert "429" in out
    assert "not retry" in out.lower() or "back off" in out.lower()


def test_post_body_sent_and_verify_prompted(patched):
    patched["_resp"] = _FakeResp(200, text="created")
    out = wac._web_api_call(
        "https://x.com/a", method="POST", body='{"text":"hi"}'
    )
    assert patched["data"] == b'{"text":"hi"}'
    assert patched["method"] == "POST"
    assert "verify" in out.lower()


def test_get_ignores_body(patched):
    wac._web_api_call("https://x.com/a", method="GET", body="ignored")
    assert patched["data"] is None


def test_timeout_is_clean_error(patched):
    patched["_resp"] = wac.requests.Timeout()
    out = wac._web_api_call("https://x.com/a")
    assert out.startswith("error:") and "timed out" in out.lower()


def test_registered_shape():
    schema = next(s for s in all_schemas() if s["name"] == "web_api_call")
    assert schema["parameters"]["required"] == ["url"]
    assert parallel_safe("web_api_call") is False
