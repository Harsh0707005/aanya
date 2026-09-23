"""CORS for the doitaanya.com marketing site calling /auth/* cross-origin.

Hermetic — no DATABASE_URL needed. Uses the same reload-per-test client
fixture shape as test_auth.py so lockout state never leaks between tests.
"""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

TOKEN = "unit-test-token"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app)


def test_auth_login_preflight_allows_doitaanya_origin(client):
    r = client.options(
        "/auth/login",
        headers={
            "Origin": "https://doitaanya.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert r.status_code in (200, 204)
    assert r.headers.get("access-control-allow-origin") == "https://doitaanya.com"
    allow_methods = r.headers.get("access-control-allow-methods", "")
    assert "POST" in allow_methods.upper()
    allow_headers = r.headers.get("access-control-allow-headers", "")
    assert "content-type" in allow_headers.lower()


def test_auth_login_preflight_allows_www_doitaanya_origin(client):
    r = client.options(
        "/auth/login",
        headers={
            "Origin": "https://www.doitaanya.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,authorization",
        },
    )
    assert r.status_code in (200, 204)
    assert r.headers.get("access-control-allow-origin") == "https://www.doitaanya.com"


def test_auth_login_preflight_allows_api_doitaanya_origin(client):
    r = client.options(
        "/auth/login",
        headers={
            "Origin": "https://api.doitaanya.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert r.status_code in (200, 204)
    assert r.headers.get("access-control-allow-origin") == "https://api.doitaanya.com"


def test_auth_login_preflight_rejects_unknown_origin(client):
    r = client.options(
        "/auth/login",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    # Starlette still answers the OPTIONS, but must NOT grant the origin.
    assert "access-control-allow-origin" not in r.headers
