"""Tests for the thin-client remote_client module.

Mocks at the `requests.post` boundary — never hits a real network. Covers
mode detection, missing-env errors, auth/status mapping, SSE streaming of
live activity, and fallback to plain /ask when the stream endpoint is absent.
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
    # Disable auto state-sync so mocked requests.post only sees /ask calls.
    monkeypatch.setenv("AANYA_SYNC", "0")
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


def _sse_body(*events: dict) -> str:
    import json

    parts = []
    for event in events:
        parts.append(f"data: {json.dumps(event)}\n\n")
    return "".join(parts)


def _stream_response(*events: dict, status: int = 200) -> MagicMock:
    """A streaming Response whose iter_content yields the given SSE events."""
    body = _sse_body(*events)
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status
    resp.ok = status < 400
    resp.close = MagicMock()

    def iter_content(chunk_size=1024, decode_unicode=False):
        # Yield in a couple of chunks so the parser has to reassemble.
        mid = max(1, len(body) // 2)
        yield body[:mid]
        yield body[mid:]

    resp.iter_content = iter_content
    return resp


def _json_response(answer: str = "hello", status: int = 200) -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status
    resp.ok = status < 400
    resp.json.return_value = {"answer": answer}
    resp.text = '{"answer": "%s"}' % answer
    resp.close = MagicMock()
    return resp


def test_ask_uses_stream_endpoint(monkeypatch):
    monkeypatch.setenv("AANYA_MODE", "server")
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example/")
    monkeypatch.setenv("AANYA_API_TOKEN", "secret-token")

    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None, verify=None, stream=False):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        captured["timeout"] = timeout
        captured["verify"] = verify
        captured["stream"] = stream
        return _stream_response(
            {"type": "activity", "text": "→ thinking..."},
            {"type": "answer", "answer": "pong"},
            {"type": "done"},
        )

    monkeypatch.setattr(remote_client.requests, "post", fake_post)
    assert remote_client.ask("ping") == "pong"
    assert captured["url"] == "https://aanya.example/ask/stream"
    assert captured["json"] == {"text": "ping"}
    assert captured["stream"] is True
    assert captured["headers"]["Authorization"] == "Bearer secret-token"
    assert "secret-token" not in captured["url"]
    assert captured["verify"] is True


def test_ask_prints_activity_lines(monkeypatch):
    monkeypatch.setenv("AANYA_MODE", "server")
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    seen: list[str] = []

    def fake_post(url, json=None, headers=None, timeout=None, verify=None, stream=False):
        return _stream_response(
            {"type": "activity", "text": "→ using tool: run_shell(...)"},
            {"type": "activity", "text": "→ tool run_shell done"},
            {"type": "answer", "answer": "42"},
            {"type": "done"},
        )

    monkeypatch.setattr(remote_client.requests, "post", fake_post)
    assert remote_client.ask("how many?", on_activity=seen.append) == "42"
    assert seen == [
        "→ using tool: run_shell(...)",
        "→ tool run_shell done",
    ]


def test_ask_falls_back_to_json_when_stream_missing(monkeypatch):
    """Older servers without /ask/stream must still work via plain /ask."""
    monkeypatch.setenv("AANYA_MODE", "server")
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    calls: list[str] = []

    def fake_post(url, json=None, headers=None, timeout=None, verify=None, stream=False):
        calls.append(url)
        if url.endswith("/ask/stream"):
            resp = MagicMock(spec=requests.Response)
            resp.status_code = 404
            resp.ok = False
            resp.close = MagicMock()
            return resp
        return _json_response("fallback-ok")

    monkeypatch.setattr(remote_client.requests, "post", fake_post)
    assert remote_client.ask("hi") == "fallback-ok"
    assert calls == [
        "https://aanya.example/ask/stream",
        "https://aanya.example/ask",
    ]


def test_ask_sends_voice_flag_when_requested(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None, verify=None, stream=False):
        captured["json"] = json
        return _stream_response({"type": "answer", "answer": "ok"}, {"type": "done"})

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
    resp.close = MagicMock()
    monkeypatch.setattr(remote_client.requests, "post", lambda *a, **k: resp)

    with pytest.raises(remote_client.RemoteAskError, match="AANYA_API_TOKEN") as ei:
        remote_client.ask("hi")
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
        resp.close = MagicMock()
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
    resp.close = MagicMock()
    monkeypatch.setattr(remote_client.requests, "post", lambda *a, **k: resp)

    with pytest.raises(remote_client.RemoteAskError, match="model exploded"):
        remote_client.ask("hi")


def test_ask_stream_error_event(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    def fake_post(url, json=None, headers=None, timeout=None, verify=None, stream=False):
        return _stream_response(
            {"type": "error", "error": "agent error: model exploded"},
            {"type": "done"},
        )

    monkeypatch.setattr(remote_client.requests, "post", fake_post)
    with pytest.raises(remote_client.RemoteAskError, match="model exploded"):
        remote_client.ask("hi")


def test_ask_missing_answer_field(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    def fake_post(url, json=None, headers=None, timeout=None, verify=None, stream=False):
        return _stream_response({"type": "done"})

    monkeypatch.setattr(remote_client.requests, "post", fake_post)
    with pytest.raises(remote_client.RemoteAskError, match="without an answer"):
        remote_client.ask("hi")


def test_parse_sse_chunk_reassembles_partial_frames():
    events, rest = remote_client._parse_sse_chunk(
        'data: {"type":"activity","text":"hi"}\n\ndata: {"type":"ans'
    )
    assert events == [{"type": "activity", "text": "hi"}]
    assert rest.startswith('data: {"type":"ans')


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

    def fake_post(url, json=None, headers=None, timeout=None, verify=None, stream=False):
        captured["verify"] = verify
        return _stream_response({"type": "answer", "answer": "ok"}, {"type": "done"})

    monkeypatch.setattr(remote_client.requests, "post", fake_post)
    remote_client.ask("hi")
    assert captured["verify"] == "/tmp/aanya_server_ca.pem"
