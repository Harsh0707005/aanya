"""Hermetic tests for render_integration (HTTP mocked; no live network)."""

from __future__ import annotations

import json
import urllib.parse
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools.render_integration import (
    _discover_accounts,
    _render_integration,
    _resolve_api_key,
)


def _parse(result: str) -> dict:
    data = json.loads(result)
    assert isinstance(data, dict)
    return data


def _mock_urlopen(responses: list[tuple[str, object, int, dict | None]] | dict[str, object]):
    """Stand-in for urlopen.

    If given a dict, match by URL substring → JSON payload (status 200).
    If given a list of (needle, payload, status, headers), consume in order
    matching the first needle found in the request URL.
    """

    if isinstance(responses, dict):
        queue = [(k, v, 200, None) for k, v in responses.items()]
        sequential = False
    else:
        queue = list(responses)
        sequential = True
    state = {"i": 0}

    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = getattr(req, "get_method", lambda: "GET")()

        if sequential:
            if state["i"] >= len(queue):
                raise AssertionError(f"unexpected extra {method} {url}")
            needle, payload, status, headers = queue[state["i"]]
            if needle not in url:
                raise AssertionError(
                    f"expected URL containing {needle!r}, got {method} {url}"
                )
            state["i"] += 1
        else:
            match = None
            for needle, payload, status, headers in queue:
                if needle in url:
                    match = (needle, payload, status, headers)
                    break
            if match is None:
                raise AssertionError(f"unexpected {method} URL in test: {url}")
            needle, payload, status, headers = match

        body = (
            payload
            if isinstance(payload, (bytes, bytearray))
            else json.dumps(payload).encode("utf-8")
        )

        if status >= 400:
            import urllib.error

            err = urllib.error.HTTPError(
                url, status, "error", hdrs=headers or {}, fp=None
            )
            err.read = lambda: body  # type: ignore[method-assign]
            raise err

        resp = MagicMock()
        resp.read.return_value = body
        resp.status = status
        resp.getcode.return_value = status
        hdrs = MagicMock()
        hdr_map = {k.lower(): v for k, v in (headers or {}).items()}
        hdrs.items.return_value = list(hdr_map.items())
        hdrs.get = lambda k, default=None: hdr_map.get(k.lower(), default)
        resp.headers = hdrs
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    return _urlopen


# ---------------------------------------------------------------------------
# Account discovery / not_configured (concrete + required unit cases)
# ---------------------------------------------------------------------------


def test_list_accounts_from_env(monkeypatch):
    monkeypatch.setenv("RENDER_DEFAULT_API_KEY", "secret-default")
    monkeypatch.setenv("RENDER_WORK_API_KEY", "secret-work")
    monkeypatch.setenv("UNRELATED_KEY", "nope")
    monkeypatch.delenv("RENDER_EMPTY_API_KEY", raising=False)

    out = _parse(_render_integration(action="list_accounts"))
    assert out["success"] is True
    assert out["action"] == "list_accounts"
    assert out["data"]["accounts"] == ["default", "work"]
    # Never leak secrets
    blob = json.dumps(out)
    assert "secret-default" not in blob
    assert "secret-work" not in blob


def test_discover_accounts_helper(monkeypatch):
    monkeypatch.setenv("RENDER_PERSONAL_API_KEY", "x")
    monkeypatch.setenv("RENDER_DEFAULT_API_KEY", "y")
    assert _discover_accounts() == ["default", "personal"]


def test_missing_key_not_configured(monkeypatch):
    monkeypatch.delenv("RENDER_DEFAULT_API_KEY", raising=False)
    for k in list(__import__("os").environ):
        if k.upper().startswith("RENDER_") and k.upper().endswith("_API_KEY"):
            monkeypatch.delenv(k, raising=False)

    out = _parse(_render_integration(action="list_teams", account_name="missing"))
    assert out["success"] is False
    assert "not_configured" in (out["error"] or "")
    assert "RENDER_MISSING_API_KEY" in (out["error"] or "")


def test_resolve_default_key(monkeypatch):
    monkeypatch.setenv("RENDER_DEFAULT_API_KEY", "dk")
    account, key = _resolve_api_key(None)
    assert account == "default"
    assert key == "dk"


# ---------------------------------------------------------------------------
# Concrete request 1: list teams (integration present)
# ---------------------------------------------------------------------------


def test_concrete_list_teams(monkeypatch):
    """Concrete #1: Do we have a Render integration? List my teams."""
    monkeypatch.setenv("RENDER_DEFAULT_API_KEY", "test-key")
    owners = [
        {"cursor": "c1", "owner": {"id": "tea-1", "name": "Acme", "email": "a@x", "type": "team"}},
        {"cursor": "c2", "owner": {"id": "usr-1", "name": "Me", "email": "m@x", "type": "user"}},
    ]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/owners": owners}),
    ):
        # Presence check
        accounts = _parse(_render_integration(action="list_accounts"))
        assert "default" in accounts["data"]["accounts"]

        out = _parse(_render_integration(action="list_teams"))
    assert out["success"] is True
    assert out["action"] == "list_teams"
    assert out["account"] == "default"
    assert len(out["data"]) == 2
    assert out["data"][0]["id"] == "tea-1"
    assert out["data"][0]["type"] == "team"


# ---------------------------------------------------------------------------
# Concrete request 2: list all services across teams on default account
# ---------------------------------------------------------------------------


def test_concrete_list_all_services(monkeypatch):
    monkeypatch.setenv("RENDER_DEFAULT_API_KEY", "test-key")
    page1 = [
        {
            "cursor": "c1",
            "service": {
                "id": "srv-a",
                "name": "api",
                "type": "web_service",
                "ownerId": "tea-1",
            },
        }
    ]
    page2 = [
        {
            "cursor": "c2",
            "service": {
                "id": "srv-b",
                "name": "worker",
                "type": "background_worker",
                "ownerId": "tea-2",
            },
        }
    ]
    responses = [
        ("/services", page1, 200, None),
        ("/services", page2, 200, None),
        ("/services", [], 200, None),  # end of pagination
    ]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen(responses),
    ):
        out = _parse(
            _render_integration(action="list_services", all=True, page_size=1, max_pages=5)
        )
    assert out["success"] is True
    assert out["action"] == "list_services"
    assert out["account"] == "default"
    ids = {s["id"] for s in out["data"]}
    assert ids == {"srv-a", "srv-b"}


# ---------------------------------------------------------------------------
# Concrete request 3: deployments + health for srv-abc123
# ---------------------------------------------------------------------------


def test_concrete_deployments_and_health(monkeypatch):
    monkeypatch.setenv("RENDER_DEFAULT_API_KEY", "test-key")
    service = {
        "id": "srv-abc123",
        "name": "demo",
        "type": "web_service",
        "suspended": "not_suspended",
        "ownerId": "tea-1",
    }
    deploys = [
        {
            "cursor": "d1",
            "deploy": {
                "id": "dep-1",
                "status": "live",
                "createdAt": "2026-07-01T00:00:00Z",
            },
        }
    ]
    instances = [
        {"cursor": "i1", "instance": {"id": "inst-1", "status": "running"}},
    ]

    # list_deployments
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/services/srv-abc123/deploys": deploys}),
    ):
        deps = _parse(
            _render_integration(
                action="list_deployments", service_id="srv-abc123"
            )
        )
    assert deps["success"] is True
    assert deps["data"][0]["id"] == "dep-1"
    assert deps["data"][0]["status"] == "live"

    # service_health aggregates service + latest deploy + instances
    health_calls = [
        ("/services/srv-abc123", service, 200, None),
        ("/services/srv-abc123/deploys", deploys, 200, None),
        ("/services/srv-abc123/instances", instances, 200, None),
    ]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen(health_calls),
    ):
        health = _parse(
            _render_integration(action="service_health", service_id="srv-abc123")
        )
    assert health["success"] is True
    data = health["data"]
    assert data["serviceId"] == "srv-abc123"
    assert data["name"] == "demo"
    assert data["latestDeploy"]["id"] == "dep-1"
    assert data["instancesHealthy"] is True
    assert data["issues"] == []


# ---------------------------------------------------------------------------
# Core mutating / lifecycle actions
# ---------------------------------------------------------------------------


@pytest.fixture
def render_env(monkeypatch):
    monkeypatch.setenv("RENDER_DEFAULT_API_KEY", "test-key")


def test_get_service(render_env):
    svc = {"id": "srv-1", "name": "api", "type": "web_service"}
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/services/srv-1": svc}),
    ):
        out = _parse(_render_integration(action="get_service", service_id="srv-1"))
    assert out["success"] and out["data"]["id"] == "srv-1"


def test_trigger_deploy_clear_cache(render_env):
    captured = {}

    def capture_urlopen(req, timeout=30):
        captured["method"] = req.get_method()
        captured["url"] = req.full_url
        captured["body"] = req.data
        return _mock_urlopen({"/deploys": {"id": "dep-new", "status": "build_in_progress"}})(
            req, timeout=timeout
        )

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        capture_urlopen,
    ):
        out = _parse(
            _render_integration(
                action="trigger_deploy",
                service_id="srv-1",
                clear_cache=True,
            )
        )
    assert out["success"] is True
    assert captured["method"] == "POST"
    body = json.loads(captured["body"].decode())
    assert body["clearCache"] == "clear"


def test_restart_suspend_resume(render_env):
    for action, needle in [
        ("restart_service", "/restart"),
        ("suspend_service", "/suspend"),
        ("resume_service", "/resume"),
    ]:
        with patch(
            "orchestrator.tools.render_integration.urllib.request.urlopen",
            _mock_urlopen({needle: {"ok": True}}),
        ):
            out = _parse(
                _render_integration(action=action, service_id="srv-1")
            )
        assert out["success"] is True, action
        assert out["action"] == action


def test_list_instances(render_env):
    payload = [{"cursor": "i1", "instance": {"id": "inst-1", "status": "running"}}]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/instances": payload}),
    ):
        out = _parse(
            _render_integration(action="list_instances", service_id="srv-1")
        )
    assert out["success"] and out["data"][0]["id"] == "inst-1"


def test_missing_service_id_validation(render_env):
    out = _parse(_render_integration(action="get_service"))
    assert out["success"] is False
    assert "service_id is required" in (out["error"] or "")


# ---------------------------------------------------------------------------
# Comprehensive coverage actions
# ---------------------------------------------------------------------------


def test_get_deploy(render_env):
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/deploys/dep-9": {"id": "dep-9", "status": "live"}}),
    ):
        out = _parse(
            _render_integration(
                action="get_deploy", service_id="srv-1", deploy_id="dep-9"
            )
        )
    assert out["success"] and out["data"]["id"] == "dep-9"


def test_cancel_deploy(render_env):
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/cancel": {"id": "dep-9", "status": "canceled"}}),
    ):
        out = _parse(
            _render_integration(
                action="cancel_deploy", service_id="srv-1", deploy_id="dep-9"
            )
        )
    assert out["success"] is True


def test_rollback_deploy(render_env):
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/rollback": {"id": "dep-roll", "status": "build_in_progress"}}),
    ):
        out = _parse(
            _render_integration(
                action="rollback_deploy", service_id="srv-1", deploy_id="dep-old"
            )
        )
    assert out["success"] is True


def test_update_service(render_env):
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/services/srv-1": {"id": "srv-1", "name": "renamed"}}),
    ):
        out = _parse(
            _render_integration(
                action="update_service",
                service_id="srv-1",
                patch={"name": "renamed"},
            )
        )
    assert out["success"] and out["data"]["name"] == "renamed"


def test_delete_service(render_env):
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/services/srv-1": {}}),
    ):
        out = _parse(
            _render_integration(action="delete_service", service_id="srv-1")
        )
    assert out["success"] is True


def test_scale_service(render_env):
    captured = {}

    def capture(req, timeout=30):
        captured["body"] = req.data
        return _mock_urlopen({"/scale": {"ok": True}})(req, timeout=timeout)

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen", capture
    ):
        out = _parse(
            _render_integration(
                action="scale_service", service_id="srv-1", num_instances=3
            )
        )
    assert out["success"]
    assert json.loads(captured["body"].decode())["numInstances"] == 3


def test_list_env_vars(render_env):
    payload = [
        {"cursor": "e1", "envVar": {"key": "FOO", "value": "bar"}},
    ]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/env-vars": payload}),
    ):
        out = _parse(
            _render_integration(action="list_env_vars", service_id="srv-1")
        )
    assert out["success"] and out["data"][0]["key"] == "FOO"


def test_update_env_vars(render_env):
    captured = {}

    def capture(req, timeout=30):
        captured["method"] = req.get_method()
        captured["body"] = req.data
        return _mock_urlopen({"/env-vars": [{"key": "A", "value": "1"}]})(
            req, timeout=timeout
        )

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen", capture
    ):
        out = _parse(
            _render_integration(
                action="update_env_vars",
                service_id="srv-1",
                env_vars={"A": "1"},
            )
        )
    assert out["success"]
    assert captured["method"] == "PUT"
    assert json.loads(captured["body"].decode()) == [{"key": "A", "value": "1"}]


def test_list_custom_domains(render_env):
    payload = [
        {"cursor": "d1", "customDomain": {"id": "cd-1", "name": "app.example.com"}},
    ]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/custom-domains": payload}),
    ):
        out = _parse(
            _render_integration(action="list_custom_domains", service_id="srv-1")
        )
    assert out["success"] and out["data"][0]["name"] == "app.example.com"


def test_list_and_get_postgres(render_env):
    listing = [{"cursor": "p1", "postgres": {"id": "pg-1", "name": "db"}}]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/postgres": listing}),
    ):
        listed = _parse(_render_integration(action="list_postgres"))
    assert listed["success"] and listed["data"][0]["id"] == "pg-1"

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/postgres/pg-1": {"id": "pg-1", "name": "db"}}),
    ):
        got = _parse(
            _render_integration(action="get_postgres", postgres_id="pg-1")
        )
    assert got["success"] and got["data"]["id"] == "pg-1"


def test_list_and_get_redis(render_env):
    listing = [{"cursor": "r1", "redis": {"id": "red-1", "name": "cache"}}]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/redis": listing}),
    ):
        listed = _parse(_render_integration(action="list_redis"))
    assert listed["success"] and listed["data"][0]["id"] == "red-1"

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/redis/red-1": {"id": "red-1", "name": "cache"}}),
    ):
        got = _parse(_render_integration(action="get_redis", redis_id="red-1"))
    assert got["success"] and got["data"]["id"] == "red-1"


def test_list_jobs_and_run_job(render_env):
    jobs = [{"cursor": "j1", "job": {"id": "job-1", "status": "succeeded"}}]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/jobs": jobs}),
    ):
        listed = _parse(
            _render_integration(action="list_jobs", service_id="srv-1")
        )
    assert listed["success"] and listed["data"][0]["id"] == "job-1"

    captured = {}

    def capture(req, timeout=30):
        captured["body"] = req.data
        return _mock_urlopen({"/jobs": {"id": "job-2", "status": "pending"}})(
            req, timeout=timeout
        )

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen", capture
    ):
        ran = _parse(
            _render_integration(
                action="run_job",
                service_id="srv-1",
                start_command="python migrate.py",
            )
        )
    assert ran["success"]
    assert json.loads(captured["body"].decode())["startCommand"] == "python migrate.py"


def test_get_logs(render_env):
    logs = [{"id": "l1", "message": "hello"}]
    captured = {}

    def capture(req, timeout=30):
        captured["url"] = req.full_url
        return _mock_urlopen({"/logs": logs})(req, timeout=timeout)

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen", capture
    ):
        out = _parse(
            _render_integration(
                action="get_logs",
                service_id="srv-1",
                team_id="tea-1",
                limit=10,
            )
        )
    assert out["success"] and out["data"][0]["message"] == "hello"
    # service_id → resource; team_id → ownerId (Render List Logs API)
    assert "resource=srv-1" in captured["url"]
    assert "ownerId=tea-1" in captured["url"]
    assert "limit=10" in captured["url"]


def test_get_logs_resource_id_overrides_service_id(render_env):
    captured = {}

    def capture(req, timeout=30):
        captured["url"] = req.full_url
        return _mock_urlopen({"/logs": []})(req, timeout=timeout)

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen", capture
    ):
        out = _parse(
            _render_integration(
                action="get_logs",
                service_id="srv-ignored",
                resource_id="srv-real",
                limit=5,
            )
        )
    assert out["success"]
    assert "resource=srv-real" in captured["url"]
    assert "resource=srv-ignored" not in captured["url"]
    assert "ownerId=" not in captured["url"]  # no team_id → omit ownerId


def _query_dict(url: str) -> dict[str, list[str]]:
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)


def test_get_build_logs_looks_up_owner_and_scopes_to_deploy_window(render_env):
    service = {"id": "srv-1", "ownerId": "tea-1"}
    deploy = {
        "id": "dep-9",
        "createdAt": "2026-07-23T15:43:19.237233Z",
        "finishedAt": "2026-07-23T15:45:46.100679876Z",
    }
    logs_payload = {
        "logs": [{"timestamp": "2026-07-23T15:45:44Z", "message": "Build failed"}],
        "hasMore": False,
    }
    captured_urls: list[str] = []

    def capture(req, timeout=30):
        url = req.full_url
        captured_urls.append(url)
        if "/deploys/dep-9" in url:
            return _mock_urlopen({"/deploys/dep-9": deploy})(req, timeout=timeout)
        if "/logs" in url:
            return _mock_urlopen({"/logs": logs_payload})(req, timeout=timeout)
        return _mock_urlopen({"/services/srv-1": service})(req, timeout=timeout)

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen", capture
    ):
        out = _parse(
            _render_integration(
                action="get_build_logs",
                service_id="srv-1",
                deploy_id="dep-9",
                limit=50,
            )
        )

    assert out["success"] is True
    assert out["data"]["ownerId"] == "tea-1"
    assert out["data"]["logs"] == ["2026-07-23T15:45:44Z  Build failed"]

    logs_url = next(u for u in captured_urls if "/logs" in u)
    q = _query_dict(logs_url)
    assert q["resource"] == ["srv-1"]  # resource must be the service, not deploy_id
    assert q["type"] == ["build"]
    assert q["ownerId"] == ["tea-1"]
    assert q["direction"] == ["backward"]
    # startTime/endTime derived from the deploy's own window (padded), RFC3339 not epoch.
    assert q["startTime"][0].startswith("2026-07-23T15:4")
    assert q["endTime"][0].startswith("2026-07-23T15:4")


def test_get_build_logs_explicit_team_and_times_skips_lookups(render_env):
    logs_payload = {"logs": []}
    captured_urls: list[str] = []

    def capture(req, timeout=30):
        captured_urls.append(req.full_url)
        return _mock_urlopen({"/logs": logs_payload})(req, timeout=timeout)

    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen", capture
    ):
        out = _parse(
            _render_integration(
                action="get_build_logs",
                service_id="srv-1",
                deploy_id="dep-9",
                team_id="tea-explicit",
                start_time=1700000000,
                end_time=1700003600,
            )
        )

    assert out["success"] is True
    # Explicit team_id + start/end times → no service or deploy lookup needed.
    assert len(captured_urls) == 1
    q = _query_dict(captured_urls[0])
    assert q["ownerId"] == ["tea-explicit"]
    assert q["startTime"][0] == "2023-11-14T22:13:20Z"
    assert q["endTime"][0] == "2023-11-14T23:13:20Z"


def test_get_build_logs_missing_deploy_id(render_env):
    out = _parse(_render_integration(action="get_build_logs", service_id="srv-1"))
    assert out["success"] is False
    assert "deploy_id is required" in out["error"]


def test_api_error_includes_status(render_env):
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen([("/services/srv-x", {"message": "nope"}, 404, None)]),
    ):
        out = _parse(
            _render_integration(action="get_service", service_id="srv-x")
        )
    assert out["success"] is False
    assert out["status_code"] == 404
    assert out["error"]


def test_service_type_client_filter(render_env):
    payload = [
        {"cursor": "a", "service": {"id": "1", "type": "web_service", "name": "w"}},
        {"cursor": "b", "service": {"id": "2", "type": "cron_job", "name": "c"}},
    ]
    with patch(
        "orchestrator.tools.render_integration.urllib.request.urlopen",
        _mock_urlopen({"/services": payload}),
    ):
        out = _parse(
            _render_integration(
                action="list_services", service_type="cron_job"
            )
        )
    assert out["success"]
    assert len(out["data"]) == 1
    assert out["data"][0]["id"] == "2"
