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


def test_lockout_after_repeated_bad_tokens(client, monkeypatch):
    """Guessing wrong bearer tokens is still rate limited (429 + Retry-After)."""
    monkeypatch.setenv("AANYA_AUTH_LOCKOUT", "1")  # lockout is opt-in
    c, srv = client
    ip = _ip(6)
    for _ in range(srv._MAX_AUTH_FAILURES):
        assert c.post("/ask", json={"text": "x"}, headers={"Authorization": "Bearer bad", **ip}).status_code == 401
    r = c.post("/ask", json={"text": "x"}, headers={"Authorization": "Bearer bad", **ip})
    assert r.status_code == 429
    assert "rate limited" in r.json()["error"]
    assert "retry in" in r.json()["error"]
    assert 0 < int(r.headers["Retry-After"]) <= srv._AUTH_LOCKOUT_SECONDS


def test_valid_master_token_is_never_locked_out(client, monkeypatch):
    """A valid credential is validated BEFORE the lockout is consulted, so
    strangers guessing from the same IP cannot lock the real caller out."""
    monkeypatch.setenv("AANYA_AUTH_LOCKOUT", "1")  # lockout is opt-in
    c, srv = client
    ip = _ip(8)
    for _ in range(srv._MAX_AUTH_FAILURES * 2):
        c.post("/ask", json={"text": "x"}, headers={"Authorization": "Bearer bad", **ip})
    assert srv._locked_until  # the IP really is locked for bad tokens
    assert c.post("/ask", json={"text": "x"}, headers={**GOOD, **ip}).status_code == 200
    assert c.get("/tasks", headers={**GOOD, **ip}).status_code == 200


def test_missing_token_never_counts_toward_lockout(client):
    """No Authorization header is not a brute-force attempt: always a plain
    401, never a 429 — the live bug was 5 anonymous requests locking an IP."""
    c, srv = client
    ip = _ip(9)
    codes = [c.get("/tasks", headers=ip).status_code for _ in range(15)]
    assert codes == [401] * 15
    assert c.post("/ask", json={"text": "x"}, headers=ip).status_code == 401
    assert not srv._auth_failures.get("10.0.0.9")
    assert not srv._locked_until
    assert c.get("/tasks", headers=ip).json()["error"] == "authentication required"
    # ...and the real token still works from that IP afterwards.
    assert c.get("/tasks", headers={**GOOD, **ip}).status_code == 200


def test_missing_token_from_a_locked_ip_is_still_401(client, monkeypatch):
    monkeypatch.setenv("AANYA_AUTH_LOCKOUT", "1")  # lockout is opt-in
    c, srv = client
    ip = _ip(10)
    for _ in range(srv._MAX_AUTH_FAILURES):
        c.get("/tasks", headers={"Authorization": "Bearer bad", **ip})
    assert c.get("/tasks", headers={"Authorization": "Bearer bad", **ip}).status_code == 429
    assert c.get("/tasks", headers=ip).status_code == 401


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
    # No fixed limit by default: live machine capacity decides.
    assert body["limit"] is None or (isinstance(body["limit"], int) and body["limit"] >= 1)
    assert body["mode"] in {"capacity", "capacity+ceiling"}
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
    # 0 removes the ceiling again (the default: capacity only).
    r = c.post("/settings/coding-concurrency", json={"limit": 0}, headers={**GOOD, **_ip(22)})
    assert r.status_code == 200 and r.json()["limit"] is None


def test_set_coding_concurrency_rejects_invalid_limit(client):
    c, _ = client
    assert (
        c.post(
            "/settings/coding-concurrency",
            json={"limit": -1},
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


# ---------------------------------------------------------------------
# AANYA_AUTH_LOCKOUT — default OFF. These pin that default so the lockout
# can't be silently re-enabled (see docs/auth_lockout.md).
# ---------------------------------------------------------------------

_BAD = {"Authorization": "Bearer wrong"}


def _assert_never_locks(responses, srv):
    assert [r.status_code for r in responses] == [401] * len(responses)
    assert all("Retry-After" not in r.headers for r in responses)
    assert not srv._locked_until
    assert not srv._auth_failures


def test_default_off_bad_tokens_never_429(client, monkeypatch):
    monkeypatch.delenv("AANYA_AUTH_LOCKOUT", raising=False)
    c, srv = client
    ip = _ip(40)
    n = srv._MAX_AUTH_FAILURES * 3
    rs = [c.get("/tasks", headers={**_BAD, **ip}) for _ in range(n)]
    rs += [c.post("/ask", json={"text": "x"}, headers={**_BAD, **ip}) for _ in range(n)]
    _assert_never_locks(rs, srv)


def test_default_off_device_endpoints_never_429(client, monkeypatch):
    monkeypatch.delenv("AANYA_AUTH_LOCKOUT", raising=False)
    c, srv = client
    ip = _ip(41)
    n = srv._MAX_AUTH_FAILURES * 3
    rs = [
        c.post(
            "/device/register",
            json={"device_id": "d1", "bridge_port": 43210, "name": "x"},
            headers={**_BAD, **ip},
        )
        for _ in range(n)
    ]
    rs += [c.post("/device/unregister", json={"device_id": "d1"}, headers={**_BAD, **ip}) for _ in range(n)]
    _assert_never_locks(rs, srv)


def test_lockout_flag_default_and_parsing(client, monkeypatch):
    _, srv = client
    monkeypatch.delenv("AANYA_AUTH_LOCKOUT", raising=False)
    importlib.reload(srv)
    assert srv._auth_lockout_enabled() is False
    for v in ("1", "true", "TRUE", "yes", "on", " 1 "):
        monkeypatch.setenv("AANYA_AUTH_LOCKOUT", v)
        assert srv._auth_lockout_enabled() is True, v
    for v in ("0", "false", "no", "off", "", "  "):
        monkeypatch.setenv("AANYA_AUTH_LOCKOUT", v)
        assert srv._auth_lockout_enabled() is False, v


def test_default_off_stale_session_token_is_clean_401(client, monkeypatch):
    """A syntactically session-like but unknown/stale token: 401, no 429."""
    monkeypatch.delenv("AANYA_AUTH_LOCKOUT", raising=False)
    c, srv = client
    ip = _ip(42)
    stale = {"Authorization": "Bearer " + "a" * 56 + "deadbeef"}
    rs = [c.get("/tasks", headers={**stale, **ip}) for _ in range(srv._MAX_AUTH_FAILURES * 3)]
    _assert_never_locks(rs, srv)
