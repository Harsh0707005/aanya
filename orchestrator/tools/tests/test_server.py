"""Tests for the HTTP server layer (orchestrator/server.py).

Focus is the security boundary and the plumbing, not the agent itself:
core_run is stubbed so these are fast and deterministic. The endpoint can run
shell commands and holds cloud credentials, so auth/lockout behaviour is the
part that most needs regression coverage.
"""

import importlib

import pytest
from fastapi.testclient import TestClient

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: f"answered:{text}")
    # Fresh per-IP auth state so one test's lockout can't leak into another.
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _ip(n: int) -> dict:
    """Unique caller IP per test, so the per-IP buckets stay independent."""
    return {"X-Forwarded-For": f"10.0.0.{n}"}


def test_health_needs_no_auth(client):
    c, _ = client
    body = c.get("/health").json()
    assert body["status"] == "ok"
    # Must not leak whether a token is configured, or its value.
    assert "AANYA_API_TOKEN" not in str(body) and TOKEN not in str(body)


def test_ask_with_valid_token(client):
    c, _ = client
    r = c.post("/ask", json={"text": "hi"}, headers={**GOOD, **_ip(1)})
    assert r.status_code == 200
    assert r.json() == {"answer": "answered:hi"}


def test_ask_without_token_is_rejected(client):
    c, _ = client
    assert c.post("/ask", json={"text": "hi"}, headers=_ip(2)).status_code == 401


def test_ask_with_wrong_token_is_rejected(client):
    c, _ = client
    r = c.post("/ask", json={"text": "hi"}, headers={"Authorization": "Bearer wrong", **_ip(3)})
    assert r.status_code == 401


def test_empty_text_is_rejected(client):
    c, _ = client
    assert c.post("/ask", json={"text": ""}, headers={**GOOD, **_ip(4)}).status_code == 422


def test_unset_token_fails_closed(client, monkeypatch):
    """An unset token must NOT mean open access — it must refuse to serve."""
    c, _ = client
    monkeypatch.delenv("AANYA_API_TOKEN", raising=False)
    r = c.post("/ask", json={"text": "hi"}, headers={**GOOD, **_ip(5)})
    assert r.status_code == 503


def test_lockout_after_repeated_bad_tokens(client):
    c, srv = client
    ip = _ip(6)
    for _ in range(srv._MAX_AUTH_FAILURES):
        assert c.post("/ask", json={"text": "x"}, headers={"Authorization": "Bearer bad", **ip}).status_code == 401
    # Locked now — and the CORRECT token must not bypass the lockout.
    assert c.post("/ask", json={"text": "x"}, headers={**GOOD, **ip}).status_code == 429


def test_authenticated_requests_are_not_rate_limited(client):
    """Per-IP request quotas were removed; only auth lockout remains."""
    c, _ = client
    ip = _ip(7)
    codes = [
        c.post("/ask", json={"text": "x"}, headers={**GOOD, **ip}).status_code
        for _ in range(40)
    ]
    assert codes == [200] * 40


def test_get_coding_concurrency(client):
    c, _ = client
    r = c.get("/settings/coding-concurrency", headers={**GOOD, **_ip(20)})
    assert r.status_code == 200
    body = r.json()
    assert set(body) >= {"limit", "active", "queued"}
    assert isinstance(body["limit"], int) and body["limit"] >= 1
    assert body["active"] >= 0 and body["queued"] >= 0


def test_get_coding_concurrency_requires_auth(client):
    c, _ = client
    assert c.get("/settings/coding-concurrency", headers=_ip(21)).status_code == 401


def test_set_coding_concurrency(client):
    c, _ = client
    r = c.post(
        "/settings/coding-concurrency",
        json={"limit": 3},
        headers={**GOOD, **_ip(22)},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["limit"] == 3
    assert c.get("/settings/coding-concurrency", headers={**GOOD, **_ip(22)}).json()["limit"] == 3
    # Restore default so other tests aren't affected by module-global state.
    c.post(
        "/settings/coding-concurrency",
        json={"limit": 1},
        headers={**GOOD, **_ip(22)},
    )


def test_set_coding_concurrency_rejects_invalid_limit(client):
    c, _ = client
    assert (
        c.post(
            "/settings/coding-concurrency",
            json={"limit": 0},
            headers={**GOOD, **_ip(23)},
        ).status_code
        == 422
    )


def test_headless_excludes_screen_capture(client, monkeypatch):
    _c, srv = client
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    assert "screen_capture" in srv.headless_excluded_tools()
    monkeypatch.setenv("AANYA_HEADLESS", "0")
    assert srv.headless_excluded_tools() == set()


def test_excluded_tools_are_passed_into_the_agent(client, monkeypatch):
    """The headless exclusion must actually reach core.run, not just exist."""
    c, srv = client
    seen = {}
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: seen.update(kw) or "ok")
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    c.post("/ask", json={"text": "hi"}, headers={**GOOD, **_ip(9)})
    assert seen["exclude_tools"] == {"screen_capture"}
    assert seen["manager"] is True
    assert seen["source"] == "api"
    assert seen["voice"] is False


def test_ask_forwards_voice_flag(client, monkeypatch):
    """Thin-client voice mode must reach core.run(voice=True) on the server."""
    c, srv = client
    seen = {}
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: seen.update(kw) or "ok")
    r = c.post(
        "/ask",
        json={"text": "hi", "voice": True},
        headers={**GOOD, **_ip(12)},
    )
    assert r.status_code == 200
    assert seen["voice"] is True
    assert seen["manager"] is True


def test_task_endpoints(client):
    c, srv = client
    listed = c.get("/tasks", headers={**GOOD, **_ip(10)}).json()
    assert "tasks" in listed
    assert c.get("/tasks/nope", headers={**GOOD, **_ip(10)}).status_code == 404

    task = srv.task_runner.registry().create(title="t", request="r")
    srv.task_runner.registry().add_activity(task.id, "using run shell...")
    body = c.get(f"/tasks/{task.id}", headers={**GOOD, **_ip(10)}).json()
    assert body["id"] == task.id and body["title"] == "t"
    assert body["current_step"] == "using run shell..."
    assert body["recent_activity"]
    assert body["recent_activity"][-1]["message"] == "using run shell..."
    ids = [t["id"] for t in c.get("/tasks", headers={**GOOD, **_ip(10)}).json()["tasks"]]
    assert task.id in ids

    cancelled = c.post(f"/tasks/{task.id}/cancel", headers={**GOOD, **_ip(10)}).json()
    assert cancelled["cancelled"] is True
    assert task.cancel_event.is_set()


def test_agent_error_becomes_500_not_a_crash(client, monkeypatch):
    c, srv = client

    def boom(text, **kw):
        raise RuntimeError("model exploded")

    monkeypatch.setattr(srv, "core_run", boom)
    r = c.post("/ask", json={"text": "hi"}, headers={**GOOD, **_ip(11)})
    assert r.status_code == 500 and "model exploded" in r.json()["error"]


def test_ui_is_served_without_embedding_the_token(client):
    c, _ = client
    html = c.get("/").text
    assert "<title>aanya" in html
    assert TOKEN not in html  # token is entered client-side, never served
