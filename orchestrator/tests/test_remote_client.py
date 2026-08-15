"""Tests for the thin-client remote_client module.

Mocks at the `requests.post` boundary — never hits a real network. Covers
mode detection, missing-env errors, auth/status mapping, and the exact
request shape the live aanya-server expects.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import requests

from orchestrator import remote_client


@pytest.fixture(autouse=True)
def _clean_mode_env(monkeypatch):
    """Each test starts from a known local-mode baseline; opt into server."""
    monkeypatch.delenv("AANYA_MODE", raising=False)
    monkeypatch.delenv("AANYA_SERVER_URL", raising=False)
    monkeypatch.delenv("AANYA_SERVER_CA_CERT", raising=False)
    # Kill-switch so ask() tests that set AANYA_MODE=server never spawn the
    # device-bridge HTTP/SSH machinery (would race with mocked requests.post).
    monkeypatch.setenv("AANYA_BRIDGE", "0")
    # Leave any real AANYA_API_TOKEN alone unless a test sets its own —
    # is_server_mode() doesn't read it, and ask() tests set both.


def test_is_server_mode_defaults_to_local(monkeypatch):
    monkeypatch.delenv("AANYA_MODE", raising=False)
    assert remote_client.is_server_mode() is False


@pytest.mark.parametrize(
    "value, expected",
    [
        ("local", False),
        ("LOCAL", False),
        ("server", True),
        ("SERVER", True),
        (" Server ", True),
        ("something-else", False),
        ("", False),
    ],
)
def test_is_server_mode_values(monkeypatch, value, expected):
    monkeypatch.setenv("AANYA_MODE", value)
    assert remote_client.is_server_mode() is expected


def test_ask_requires_server_url(monkeypatch):
    monkeypatch.setenv("AANYA_MODE", "server")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    monkeypatch.delenv("AANYA_SERVER_URL", raising=False)
    with pytest.raises(remote_client.RemoteAskError, match="AANYA_SERVER_URL"):
        remote_client.ask("hi")


def test_ask_requires_token(monkeypatch):
    monkeypatch.setenv("AANYA_MODE", "server")
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.delenv("AANYA_API_TOKEN", raising=False)
    with pytest.raises(remote_client.RemoteAskError, match="AANYA_API_TOKEN"):
        remote_client.ask("hi")


def test_ask_rejects_empty_text(monkeypatch):
    monkeypatch.setenv("AANYA_MODE", "server")
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    with pytest.raises(remote_client.RemoteAskError, match="empty text"):
        remote_client.ask("   ")


def _ok_response(answer: str = "hello") -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = 200
    resp.ok = True
    resp.json.return_value = {"answer": answer}
    resp.text = '{"answer": "%s"}' % answer
    return resp


def test_ask_posts_expected_shape(monkeypatch):
    monkeypatch.setenv("AANYA_MODE", "server")
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example/")
    monkeypatch.setenv("AANYA_API_TOKEN", "secret-token")

    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None, verify=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        captured["timeout"] = timeout
        captured["verify"] = verify
        return _ok_response("pong")

    monkeypatch.setattr(remote_client.requests, "post", fake_post)
    assert remote_client.ask("ping") == "pong"
    assert captured["url"] == "https://aanya.example/ask"
    assert captured["json"] == {"text": "ping"}
    assert captured["headers"]["Authorization"] == "Bearer secret-token"
    assert captured["headers"]["Content-Type"] == "application/json"
    # Token must never appear in the URL.
    assert "secret-token" not in captured["url"]
    # Default (no AANYA_SERVER_CA_CERT set): normal system-trust-store
    # verification, not a blanket disable.
    assert captured["verify"] is True


def test_ask_sends_voice_flag_when_requested(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None, verify=None):
        captured["json"] = json
        return _ok_response("ok")

    monkeypatch.setattr(remote_client.requests, "post", fake_post)
    remote_client.ask("hi", voice=True)
    assert captured["json"] == {"text": "hi", "voice": True}


def test_ask_401_is_clear_token_error(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "wrong")

    resp = MagicMock(spec=requests.Response)
    resp.status_code = 401
    resp.ok = False
    resp.json.return_value = {"error": "invalid or missing bearer token"}
    resp.text = '{"error": "invalid or missing bearer token"}'
    monkeypatch.setattr(remote_client.requests, "post", lambda *a, **k: resp)

    with pytest.raises(remote_client.RemoteAskError, match="AANYA_API_TOKEN") as ei:
        remote_client.ask("hi")
    # Must not echo the supplied token value into the error.
    assert "wrong" not in str(ei.value)


def test_ask_503_and_429_are_distinct(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    for code, needle in (
        (503, "unavailable"),
        (429, "rate-limited"),
    ):
        resp = MagicMock(spec=requests.Response)
        resp.status_code = code
        resp.ok = False
        resp.json.return_value = {"error": f"server says {code}"}
        resp.text = ""
        monkeypatch.setattr(remote_client.requests, "post", lambda *a, **k: resp)
        with pytest.raises(remote_client.RemoteAskError, match=needle):
            remote_client.ask("hi")


def test_ask_unreachable_server(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    def boom(*a, **k):
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr(remote_client.requests, "post", boom)
    with pytest.raises(remote_client.RemoteAskError, match="could not reach"):
        remote_client.ask("hi")


def test_ask_timeout(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    def boom(*a, **k):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(remote_client.requests, "post", boom)
    with pytest.raises(remote_client.RemoteAskError, match="timed out"):
        remote_client.ask("hi")


def test_ask_server_error_uses_error_field(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    resp = MagicMock(spec=requests.Response)
    resp.status_code = 500
    resp.ok = False
    resp.json.return_value = {"error": "agent error: model exploded"}
    resp.text = ""
    monkeypatch.setattr(remote_client.requests, "post", lambda *a, **k: resp)

    with pytest.raises(remote_client.RemoteAskError, match="model exploded"):
        remote_client.ask("hi")


def test_ask_missing_answer_field(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    resp = MagicMock(spec=requests.Response)
    resp.status_code = 200
    resp.ok = True
    resp.json.return_value = {"not_answer": "x"}
    resp.text = ""
    monkeypatch.setattr(remote_client.requests, "post", lambda *a, **k: resp)

    with pytest.raises(remote_client.RemoteAskError, match="missing 'answer'"):
        remote_client.ask("hi")


def test_error_detail_prefers_error_over_raw_body():
    resp = MagicMock(spec=requests.Response)
    resp.json.return_value = {"error": "clean reason"}
    resp.text = "raw body with secrets"
    assert remote_client._error_detail(resp) == "clean reason"


def test_error_detail_handles_fastapi_validation_list():
    resp = MagicMock(spec=requests.Response)
    resp.json.return_value = {
        "detail": [{"loc": ["body", "text"], "msg": "Field required", "type": "missing"}]
    }
    resp.text = ""
    assert "Field required" in remote_client._error_detail(resp)


# ------------------------------------------------------------ TLS / self-signed cert

def test_ask_ssl_error_names_the_fix_not_just_the_failure(monkeypatch):
    """Real incident: deploy/setup.sh's self-signed fallback made every
    thin-client request fail with a raw SSLCertVerificationError, giving no
    hint of what to actually do about it."""
    monkeypatch.setenv("AANYA_SERVER_URL", "https://203.0.113.10")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    def boom(*a, **k):
        raise requests.exceptions.SSLError("self-signed certificate")

    monkeypatch.setattr(remote_client.requests, "post", boom)
    with pytest.raises(remote_client.RemoteAskError) as ei:
        remote_client.ask("hi")
    msg = str(ei.value)
    assert "not trusted" in msg
    assert "AANYA_SERVER_CA_CERT" in msg


def test_tls_verify_defaults_to_true(monkeypatch):
    monkeypatch.delenv("AANYA_SERVER_CA_CERT", raising=False)
    assert remote_client._tls_verify() is True


def test_tls_verify_uses_the_pinned_cert_path_when_set(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_CA_CERT", "~/.aanya/aanya_server_ca.pem")
    verify = remote_client._tls_verify()
    assert verify != True  # noqa: E712 — must be the expanded path, not the bool
    assert verify.endswith("/.aanya/aanya_server_ca.pem")
    assert "~" not in verify  # expanduser must have run


def test_ask_passes_the_pinned_cert_to_requests(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://203.0.113.10")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    monkeypatch.setenv("AANYA_SERVER_CA_CERT", "/tmp/aanya_server_ca.pem")
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None, verify=None):
        captured["verify"] = verify
        return _ok_response("ok")

    monkeypatch.setattr(remote_client.requests, "post", fake_post)
    remote_client.ask("hi")
    assert captured["verify"] == "/tmp/aanya_server_ca.pem"
