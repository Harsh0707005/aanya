"""Connection settings for reaching a remote aanya-server (used by state sync)."""

import pytest

from orchestrator import server_connection as sc


def test_server_url_is_required(monkeypatch):
    monkeypatch.delenv("AANYA_SERVER_URL", raising=False)
    with pytest.raises(sc.ServerConnectionError, match="AANYA_SERVER_URL"):
        sc.server_url()


def test_server_url_drops_trailing_slash(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_URL", "https://aanya.example.com/")
    assert sc.server_url() == "https://aanya.example.com"


def test_token_is_required(monkeypatch):
    monkeypatch.delenv("AANYA_API_TOKEN", raising=False)
    with pytest.raises(sc.ServerConnectionError, match="AANYA_API_TOKEN"):
        sc.token()


def test_auth_headers_carry_the_bearer_token(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", "secret-token")
    assert sc.auth_headers()["Authorization"] == "Bearer secret-token"


def test_tls_verify_defaults_to_true(monkeypatch):
    monkeypatch.delenv("AANYA_SERVER_CA_CERT", raising=False)
    assert sc.tls_verify() is True


def test_tls_verify_uses_the_pinned_cert_path_when_set(monkeypatch, tmp_path):
    pem = tmp_path / "server.pem"
    pem.write_text("not a real cert")
    monkeypatch.setenv("AANYA_SERVER_CA_CERT", str(pem))
    assert sc.tls_verify() == str(pem)


def test_tls_verify_expands_home(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_CA_CERT", "~/.aanya/x.pem")
    assert not sc.tls_verify().startswith("~")
