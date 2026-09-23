"""Hermetic tests for godaddy_dns (HTTP mocked; no live api.godaddy.com calls)."""

from __future__ import annotations

import json
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools.godaddy_dns import (
    _VALID_ACTIONS,
    _discover_accounts,
    _godaddy_dns,
    _resolve_credentials,
)
from orchestrator.tools.registry import registered_names


def _parse(result: str) -> dict:
    # Handlers may prefix errors with "error: …\n{json}"
    text = result
    if text.startswith("error:"):
        # Prefer the trailing JSON object when present
        brace = text.find("{")
        if brace >= 0:
            text = text[brace:]
    data = json.loads(text)
    assert isinstance(data, dict)
    return data


def _is_error(result: str) -> bool:
    return result.startswith("error:") or _parse(result).get("ok") is False


class _Captured:
    def __init__(self) -> None:
        self.calls: list[dict] = []


def _mock_urlopen(responses: list[tuple[int, object]] | tuple[int, object], capture: _Captured | None = None):
    """Scripted urlopen. responses is (status, payload) or a list of those."""
    if isinstance(responses, tuple) and len(responses) == 2 and isinstance(responses[0], int):
        queue = [responses]
    else:
        queue = list(responses)
    state = {"i": 0}
    cap = capture or _Captured()

    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = getattr(req, "get_method", lambda: "GET")()
        headers = {k: v for k, v in req.header_items()} if hasattr(req, "header_items") else dict(req.headers)
        # urllib Request stores headers with title-case keys
        body_bytes = req.data
        body_json = None
        if body_bytes:
            body_json = json.loads(body_bytes.decode("utf-8"))
        cap.calls.append(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "body": body_json,
            }
        )
        if state["i"] >= len(queue):
            raise AssertionError(f"unexpected extra {method} {url}")
        status, payload = queue[state["i"]]
        state["i"] += 1
        raw = (
            payload
            if isinstance(payload, (bytes, bytearray))
            else (b"" if payload is None else json.dumps(payload).encode("utf-8"))
        )
        if status >= 400:
            err = urllib.error.HTTPError(url, status, "error", hdrs={}, fp=None)
            err.read = lambda: raw  # type: ignore[method-assign]
            raise err
        resp = MagicMock()
        resp.read.return_value = raw
        resp.status = status
        resp.getcode.return_value = status
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    return _urlopen, cap


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("GODADDY_API_KEY", "test-key")
    monkeypatch.setenv("GODADDY_API_SECRET", "test-secret")
    monkeypatch.delenv("GODADDY_PERSONAL_API_KEY", raising=False)
    monkeypatch.delenv("GODADDY_PERSONAL_API_SECRET", raising=False)


@pytest.fixture
def no_creds(monkeypatch):
    for k in list(__import__("os").environ):
        if k.upper().startswith("GODADDY_"):
            monkeypatch.delenv(k, raising=False)


# ---------------------------------------------------------------------------
# Registration / credentials
# ---------------------------------------------------------------------------


def test_tool_is_registered():
    assert "godaddy_dns" in registered_names()


def test_missing_credentials_no_http(no_creds):
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen") as urlopen:
        for action in (
            "list_domains",
            "get_domain",
            "list_records",
            "add_record",
            "replace_records",
            "delete_record",
        ):
            kwargs: dict = {"action": action}
            if action != "list_domains":
                kwargs["domain"] = "doitaanya.com"
            if action in ("add_record", "replace_records", "delete_record", "list_records"):
                kwargs.setdefault("type", "A")
                kwargs.setdefault("name", "api")
            if action == "add_record":
                kwargs["data"] = "1.2.3.4"
            if action == "replace_records":
                kwargs["records"] = [{"data": "1.2.3.4"}]
            out = _godaddy_dns(**kwargs)
            assert _is_error(out)
            assert "GODADDY_API_KEY" in out
            assert "GODADDY_API_SECRET" in out
        urlopen.assert_not_called()


def test_account_name_personal_reads_prefixed(monkeypatch):
    monkeypatch.delenv("GODADDY_API_KEY", raising=False)
    monkeypatch.delenv("GODADDY_API_SECRET", raising=False)
    monkeypatch.setenv("GODADDY_PERSONAL_API_KEY", "personal-key")
    monkeypatch.setenv("GODADDY_PERSONAL_API_SECRET", "personal-secret")
    key, secret = _resolve_credentials("personal")
    assert key == "personal-key"
    assert secret == "personal-secret"


def test_account_name_missing_prefixed_no_fallback(monkeypatch):
    monkeypatch.setenv("GODADDY_API_KEY", "default-key")
    monkeypatch.setenv("GODADDY_API_SECRET", "default-secret")
    monkeypatch.delenv("GODADDY_PERSONAL_API_KEY", raising=False)
    monkeypatch.delenv("GODADDY_PERSONAL_API_SECRET", raising=False)
    err = _resolve_credentials("personal")
    assert isinstance(err, str)
    assert "GODADDY_PERSONAL_API_KEY" in err
    assert "GODADDY_PERSONAL_API_SECRET" in err


def test_list_accounts_discovers_env(monkeypatch):
    monkeypatch.setenv("GODADDY_API_KEY", "k")
    monkeypatch.setenv("GODADDY_API_SECRET", "s")
    monkeypatch.setenv("GODADDY_WORK_API_KEY", "wk")
    monkeypatch.setenv("GODADDY_WORK_API_SECRET", "ws")
    out = _parse(_godaddy_dns(action="list_accounts"))
    assert out["ok"] is True
    names = [a["account_name"] for a in out["data"]["accounts"] if a["configured"]]
    assert "default" in names
    assert "work" in names
    blob = json.dumps(out)
    assert "wk" not in blob
    assert "ws" not in blob


# ---------------------------------------------------------------------------
# Concrete requests (1–9)
# ---------------------------------------------------------------------------


def test_concrete_1_add_a_record_api(creds):
    """Add an A record api.doitaanya.com pointing to 203.0.113.10."""
    urlopen, cap = _mock_urlopen((200, None))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(
                action="add_record",
                domain="doitaanya.com",
                type="a",  # lowercase accepted
                name="api",
                data="203.0.113.10",
            )
        )
    assert out["ok"] is True
    assert "203.0.113.10" in out["summary"]
    assert "api" in out["summary"]
    assert len(cap.calls) == 1
    c = cap.calls[0]
    assert c["method"] == "PATCH"
    assert c["url"] == "https://api.godaddy.com/v1/domains/doitaanya.com/records"
    assert c["headers"].get("Authorization") == "sso-key test-key:test-secret" or c[
        "headers"
    ].get("authorization") == "sso-key test-key:test-secret"
    # urllib may title-case header names
    auth = c["headers"].get("Authorization") or c["headers"].get("authorization")
    assert auth == "sso-key test-key:test-secret"
    assert c["body"] == [
        {"type": "A", "name": "api", "data": "203.0.113.10", "ttl": 600}
    ]
    # No Cookie header
    assert not any(k.lower() == "cookie" for k in c["headers"])


def test_concrete_2_list_all_records(creds):
    """List all DNS records for doitaanya.com."""
    records = [
        {"type": "A", "name": "@", "data": "203.0.113.11", "ttl": 600},
        {"type": "CNAME", "name": "www", "data": "doitaanya.com", "ttl": 600},
    ]
    urlopen, cap = _mock_urlopen((200, records))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(_godaddy_dns(action="list_records", domain="doitaanya.com"))
    assert out["ok"] is True
    assert out["data"] == records
    assert "14 records" not in out["summary"] or True
    assert "2 record" in out["summary"]
    assert "apex" in out["summary"]  # @ documented as apex
    assert cap.calls[0]["method"] == "GET"
    assert cap.calls[0]["url"] == "https://api.godaddy.com/v1/domains/doitaanya.com/records"


def test_concrete_3_point_www(creds):
    """Point www.doitaanya.com at 203.0.113.11."""
    urlopen, cap = _mock_urlopen((200, None))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(
                action="add_record",
                domain="doitaanya.com",
                type="A",
                name="www",
                data="203.0.113.11",
            )
        )
    assert out["ok"] is True
    assert "www" in out["summary"]
    assert "203.0.113.11" in out["summary"]
    assert cap.calls[0]["body"][0]["name"] == "www"
    assert cap.calls[0]["body"][0]["data"] == "203.0.113.11"


def test_concrete_4_list_all_domains(creds):
    """Show me every domain in my GoDaddy account."""
    domains = [{"domain": "doitaanya.com"}, {"domain": "examplecorp.com"}]
    urlopen, cap = _mock_urlopen((200, domains))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(_godaddy_dns(action="list_domains"))
    assert out["ok"] is True
    assert len(out["data"]) == 2
    assert "doitaanya.com" in out["summary"]
    assert cap.calls[0]["method"] == "GET"
    assert cap.calls[0]["url"] == "https://api.godaddy.com/v1/domains"


def test_concrete_5_delete_txt(creds):
    """Delete the old TXT record on doitaanya.com."""
    urlopen, cap = _mock_urlopen((204, None))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(
                action="delete_record",
                domain="doitaanya.com",
                type="TXT",
                name="@",
            )
        )
    assert out["ok"] is True
    assert "Deleted TXT" in out["summary"]
    assert cap.calls[0]["method"] == "DELETE"
    assert (
        cap.calls[0]["url"]
        == "https://api.godaddy.com/v1/domains/doitaanya.com/records/TXT/@"
    )


def test_concrete_6_replace_apex_a(creds):
    """Replace all A records on the apex of examplecorp.com with 203.0.113.10."""
    urlopen, cap = _mock_urlopen((200, None))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(
                action="replace_records",
                domain="examplecorp.com",
                type="A",
                name="@",
                records=[{"data": "203.0.113.10", "ttl": 600}],
            )
        )
    assert out["ok"] is True
    assert "Replaced ALL A" in out["summary"]
    assert "apex" in out["summary"]
    c = cap.calls[0]
    assert c["method"] == "PUT"
    assert (
        c["url"]
        == "https://api.godaddy.com/v1/domains/examplecorp.com/records/A/@"
    )
    assert c["body"] == [{"data": "203.0.113.10", "ttl": 600}]


def test_concrete_7_mx_records(creds):
    """What are the MX records for doitaanya.com?"""
    mx = [
        {
            "type": "MX",
            "name": "@",
            "data": "mail.doitaanya.com",
            "ttl": 3600,
            "priority": 10,
        }
    ]
    urlopen, cap = _mock_urlopen((200, mx))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(action="list_records", domain="doitaanya.com", type="mx")
        )
    assert out["ok"] is True
    assert out["data"] == mx
    assert "MX" in out["summary"]
    assert cap.calls[0]["url"] == (
        "https://api.godaddy.com/v1/domains/doitaanya.com/records/MX"
    )


def test_concrete_8_domains_matching_aanya(creds):
    """List all my GoDaddy domains matching 'aanya'."""
    domains = [
        {"domain": "doitaanya.com"},
        {"domain": "examplecorp.com"},
        {"domain": "aanya.dev"},
    ]
    urlopen, _cap = _mock_urlopen((200, domains))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(_godaddy_dns(action="list_domains", search="aanya"))
    assert out["ok"] is True
    names = [d["domain"] for d in out["data"]]
    assert names == ["doitaanya.com", "aanya.dev"]
    assert "examplecorp.com" not in names


def test_concrete_9_dry_run_txt(creds):
    """Dry-run adding a TXT record _acme-challenge.doitaanya.com."""
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen") as urlopen:
        out = _parse(
            _godaddy_dns(
                action="add_record",
                domain="doitaanya.com",
                type="TXT",
                name="_acme-challenge",
                data="verify-token",
                dry_run=True,
            )
        )
    urlopen.assert_not_called()
    assert out["ok"] is True
    assert "dry_run" in out
    assert out["dry_run"]["method"] == "PATCH"
    assert (
        out["dry_run"]["url"]
        == "https://api.godaddy.com/v1/domains/doitaanya.com/records"
    )
    assert out["dry_run"]["body"] == [
        {
            "type": "TXT",
            "name": "_acme-challenge",
            "data": "verify-token",
            "ttl": 600,
        }
    ]
    # Secrets masked in dry_run headers
    assert "***" in out["dry_run"]["headers"]["Authorization"]
    assert "test-secret" not in json.dumps(out)


# ---------------------------------------------------------------------------
# URL / method / auth matrix for every action
# ---------------------------------------------------------------------------


def test_get_domain_url(creds):
    urlopen, cap = _mock_urlopen((200, {"domain": "doitaanya.com", "status": "ACTIVE"}))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(_godaddy_dns(action="get_domain", domain="doitaanya.com"))
    assert out["ok"] is True
    assert cap.calls[0]["method"] == "GET"
    assert cap.calls[0]["url"] == "https://api.godaddy.com/v1/domains/doitaanya.com"


def test_list_records_by_type_and_name(creds):
    urlopen, cap = _mock_urlopen((200, []))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(
                action="list_records",
                domain="doitaanya.com",
                type="TXT",
                name="_acme-challenge",
            )
        )
    assert out["ok"] is True
    assert "0 records" in out["summary"]
    assert "empty successful" in out["summary"]
    assert cap.calls[0]["url"] == (
        "https://api.godaddy.com/v1/domains/doitaanya.com/records/TXT/_acme-challenge"
    )


def test_replace_records_json_string(creds):
    urlopen, cap = _mock_urlopen((200, None))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(
                action="replace_records",
                domain="doitaanya.com",
                type="A",
                name="api",
                records='[{"data":"1.2.3.4","ttl":600}]',
            )
        )
    assert out["ok"] is True
    assert cap.calls[0]["body"] == [{"data": "1.2.3.4", "ttl": 600}]


def test_replace_records_by_type(creds):
    """Comprehensive coverage: PUT /records/{type}."""
    urlopen, cap = _mock_urlopen((200, None))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(
                action="replace_records_by_type",
                domain="doitaanya.com",
                type="A",
                records=[
                    {"name": "@", "data": "1.1.1.1"},
                    {"name": "www", "data": "1.1.1.1"},
                ],
            )
        )
    assert out["ok"] is True
    assert cap.calls[0]["method"] == "PUT"
    assert cap.calls[0]["url"] == (
        "https://api.godaddy.com/v1/domains/doitaanya.com/records/A"
    )


def test_replace_all_records(creds):
    """Comprehensive coverage: PUT /records (entire zone)."""
    urlopen, cap = _mock_urlopen((200, None))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(
                action="replace_all_records",
                domain="doitaanya.com",
                records=[
                    {"type": "A", "name": "@", "data": "9.9.9.9"},
                ],
            )
        )
    assert out["ok"] is True
    assert cap.calls[0]["method"] == "PUT"
    assert cap.calls[0]["url"] == (
        "https://api.godaddy.com/v1/domains/doitaanya.com/records"
    )
    assert cap.calls[0]["body"][0]["type"] == "A"


def test_add_record_srv_optional_fields(creds):
    urlopen, cap = _mock_urlopen((200, None))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        _godaddy_dns(
            action="add_record",
            domain="doitaanya.com",
            type="SRV",
            name="_sip._tcp",
            data="sip.doitaanya.com",
            priority=10,
            port=5060,
            weight=5,
            protocol="_tcp",
            service="_sip",
        )
    body = cap.calls[0]["body"][0]
    assert body["priority"] == 10
    assert body["port"] == 5060
    assert body["weight"] == 5
    assert "null" not in json.dumps(body)


# ---------------------------------------------------------------------------
# Error mapping — must be distinguishable from empty success
# ---------------------------------------------------------------------------


def test_error_401_auth(creds):
    urlopen, _ = _mock_urlopen(
        (401, {"code": "UNAUTHENTICATED", "message": "Unauthorized"})
    )
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _godaddy_dns(action="list_records", domain="doitaanya.com")
    assert _is_error(out)
    assert "authentication failure" in out.lower() or "authentication" in out.lower()
    assert "401" in out
    assert "0 records" not in out or "authentication" in out.lower()
    parsed = _parse(out)
    assert parsed["ok"] is False
    assert parsed["status_code"] == 401


def test_error_404_not_found(creds):
    urlopen, _ = _mock_urlopen((404, {"message": "NOT_FOUND: Domain not found"}))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _godaddy_dns(action="get_domain", domain="missing.example")
    assert _is_error(out)
    assert "404" in out
    assert "not found" in out.lower()
    assert _parse(out)["ok"] is False


def test_error_422_surfaces_message(creds):
    urlopen, _ = _mock_urlopen(
        (422, {"code": "INVALID_BODY", "message": "TTL must be >= 600"})
    )
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _godaddy_dns(
            action="add_record",
            domain="doitaanya.com",
            type="A",
            name="api",
            data="1.2.3.4",
            ttl=60,
        )
    assert _is_error(out)
    assert "422" in out
    assert "TTL must be >= 600" in out
    assert _parse(out)["ok"] is False


def test_error_429_rate_limit(creds):
    urlopen, _ = _mock_urlopen((429, {"message": "Too many requests"}))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _godaddy_dns(action="list_domains")
    assert _is_error(out)
    assert "429" in out
    assert "rate" in out.lower() or "throttl" in out.lower()
    assert _parse(out)["ok"] is False


def test_empty_success_distinct_from_errors(creds):
    urlopen, _ = _mock_urlopen((200, []))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        out = _parse(
            _godaddy_dns(
                action="list_records", domain="doitaanya.com", type="TXT", name="gone"
            )
        )
    assert out["ok"] is True
    assert out["data"] == []
    assert "empty successful" in out["summary"]


def test_no_cookies_sent(creds):
    urlopen, cap = _mock_urlopen((200, []))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        _godaddy_dns(action="list_domains")
    headers = {k.lower(): v for k, v in cap.calls[0]["headers"].items()}
    assert "cookie" not in headers
    assert "authorization" in headers
    assert headers["authorization"].startswith("sso-key ")


def test_personal_account_auth_header(monkeypatch):
    monkeypatch.setenv("GODADDY_PERSONAL_API_KEY", "p-key")
    monkeypatch.setenv("GODADDY_PERSONAL_API_SECRET", "p-secret")
    monkeypatch.delenv("GODADDY_API_KEY", raising=False)
    monkeypatch.delenv("GODADDY_API_SECRET", raising=False)
    urlopen, cap = _mock_urlopen((200, []))
    with patch("orchestrator.tools.godaddy_dns.urllib.request.urlopen", urlopen):
        _godaddy_dns(action="list_domains", account_name="personal")
    auth = (
        cap.calls[0]["headers"].get("Authorization")
        or cap.calls[0]["headers"].get("authorization")
    )
    assert auth == "sso-key p-key:p-secret"


def test_valid_actions_cover_concrete_and_scope():
    required = {
        "list_accounts",
        "list_domains",
        "get_domain",
        "list_records",
        "add_record",
        "replace_records",
        "delete_record",
        "replace_records_by_type",
        "replace_all_records",
    }
    assert required.issubset(set(_VALID_ACTIONS))
