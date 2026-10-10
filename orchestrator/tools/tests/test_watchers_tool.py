"""Tests for the aanya-facing manage_watchers tool (orchestrator/tools/
watchers.py) — a pure HTTP client to the watcher daemon, so these mock
`requests` at the module boundary rather than running a real daemon.
"""

import json

import pytest

from orchestrator.tools import watchers as wt


class _FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text or json.dumps(self._payload)

    def json(self):
        return self._payload


def test_unknown_action_is_rejected():
    result = wt._manage_watchers(action="do_something_weird")
    assert result.startswith("error: unknown action")


def test_daemon_status_when_up(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    monkeypatch.setattr(wt, "_request", lambda method, path, **k: {"status": "ok", "watchers": 3})
    result = wt._manage_watchers(action="daemon_status")
    assert "up" in result
    assert "3" in result


def test_daemon_status_when_down(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: False)
    result = wt._manage_watchers(action="daemon_status")
    assert "not running" in result


def test_daemon_start_spawns_process_and_waits_for_health(monkeypatch):
    spawned = {}

    class _FakePopen:
        def __init__(self, *a, **k):
            spawned["called"] = True

    alive_calls = {"n": 0}

    def fake_alive(timeout=1.5):
        alive_calls["n"] += 1
        return alive_calls["n"] > 1  # not alive on first check, alive after "starting"

    monkeypatch.setattr(wt.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(wt, "_daemon_alive", fake_alive)
    monkeypatch.setattr(wt.time, "sleep", lambda s: None)
    result = wt._manage_watchers(action="daemon_start")
    assert spawned.get("called") is True
    assert "up" in result.lower()


def test_daemon_start_failure_to_launch(monkeypatch):
    def boom(*a, **k):
        raise OSError("no python")

    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: False)
    monkeypatch.setattr(wt.subprocess, "Popen", boom)
    result = wt._manage_watchers(action="daemon_start")
    assert result.startswith("error:")
    assert "no python" in result


def test_create_requires_type_and_name(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    result = wt._manage_watchers(action="create", watcher_type="web_page")
    assert result.startswith("error:")
    assert "name" in result


def test_create_success(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)

    def fake_request(method, path, json_body=None, params=None):
        assert method == "POST"
        assert path == "/watchers"
        assert json_body["type"] == "web_page"
        assert json_body["name"] == "my page"
        return {"watcher": {"id": 5, "name": "my page", "type": "web_page"}}

    monkeypatch.setattr(wt, "_request", fake_request)
    result = wt._manage_watchers(
        action="create", watcher_type="web_page", name="my page", config={"url": "https://x"}
    )
    assert "#5" in result
    assert "my page" in result


def test_create_auto_starts_daemon_when_down(monkeypatch):
    started = {"called": False}

    def fake_start():
        started["called"] = True
        return None

    alive = {"v": False}
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: alive["v"])
    monkeypatch.setattr(wt, "_start_daemon", fake_start)
    monkeypatch.setattr(
        wt, "_request", lambda method, path, json_body=None, params=None: {"watcher": {"id": 1, "name": "x", "type": "web_page"}}
    )
    wt._manage_watchers(action="create", watcher_type="web_page", name="x", config={"url": "https://x"})
    assert started["called"] is True


def test_create_reports_daemon_start_failure(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: False)
    monkeypatch.setattr(wt, "_start_daemon", lambda: "error: could not start the watcher daemon: boom")
    result = wt._manage_watchers(action="create", watcher_type="web_page", name="x", config={})
    assert result.startswith("error:")
    assert "boom" in result


def test_list_types_formats_output(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    monkeypatch.setattr(
        wt,
        "_request",
        lambda method, path, **k: {
            "types": [
                {"name": "web_page", "description": "watches a page", "config_schema": {"required": ["url"]}},
            ]
        },
    )
    result = wt._manage_watchers(action="list_types")
    assert "web_page" in result
    assert "url" in result


def test_watcher_id_actions_require_watcher_id(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    for action in ("start", "stop", "remove", "status", "recent_events"):
        result = wt._manage_watchers(action=action)
        assert result.startswith("error:"), action
        assert "watcher_id" in result


def test_watcher_id_must_be_numeric(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    result = wt._manage_watchers(action="stop", watcher_id="not-a-number")
    assert result.startswith("error:")


def test_start_stop_remove_hit_the_right_endpoints(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    calls = []

    def fake_request(method, path, json_body=None, params=None):
        calls.append((method, path))
        return {}

    monkeypatch.setattr(wt, "_request", fake_request)
    assert "Started" in wt._manage_watchers(action="start", watcher_id=3)
    assert "Stopped" in wt._manage_watchers(action="stop", watcher_id=3)
    assert "Removed" in wt._manage_watchers(action="remove", watcher_id=3)
    assert ("POST", "/watchers/3/start") in calls
    assert ("POST", "/watchers/3/stop") in calls
    assert ("DELETE", "/watchers/3") in calls


def test_status_returns_json(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    monkeypatch.setattr(wt, "_request", lambda method, path, **k: {"id": 3, "status": "running"})
    result = wt._manage_watchers(action="status", watcher_id=3)
    assert json.loads(result) == {"id": 3, "status": "running"}


def test_recent_events_no_events(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    monkeypatch.setattr(wt, "_request", lambda method, path, **k: {"events": []})
    result = wt._manage_watchers(action="recent_events", watcher_id=3)
    assert "No events yet" in result


def test_recent_events_formats_rows(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    monkeypatch.setattr(
        wt, "_request", lambda method, path, **k: {"events": [{"created_at": "t1", "payload": {"a": 1}}]}
    )
    result = wt._manage_watchers(action="recent_events", watcher_id=3, limit=5)
    assert "t1" in result and '"a": 1' in result


def test_list_no_watchers(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    monkeypatch.setattr(wt, "_request", lambda method, path, **k: {"watchers": []})
    assert "No watchers" in wt._manage_watchers(action="list")


def test_list_formats_rows_with_error_and_last_event(monkeypatch):
    monkeypatch.setattr(wt, "_daemon_alive", lambda timeout=1.5: True)
    monkeypatch.setattr(
        wt,
        "_request",
        lambda method, path, **k: {
            "watchers": [
                {"id": 1, "name": "a", "type": "web_page", "alive": True, "status": "running"},
                {
                    "id": 2, "name": "b", "type": "browser_dom", "alive": False, "status": "error",
                    "last_error": "boom", "last_event_at": "t1",
                },
            ]
        },
    )
    result = wt._manage_watchers(action="list")
    assert "#1 'a'" in result and "running" in result
    assert "#2 'b'" in result and "boom" in result and "t1" in result


def test_request_raises_on_connection_error(monkeypatch):
    def fake_request_method(method, url, json=None, params=None, timeout=None):
        raise wt.requests.RequestException("connection refused")

    monkeypatch.setattr(wt.requests, "request", fake_request_method)
    with pytest.raises(RuntimeError, match="could not reach the watcher daemon"):
        wt._request("GET", "/health")


def test_request_raises_with_server_detail_on_http_error(monkeypatch):
    monkeypatch.setattr(
        wt.requests, "request", lambda *a, **k: _FakeResp(status_code=400, payload={"detail": "bad config"})
    )
    with pytest.raises(RuntimeError, match="bad config"):
        wt._request("POST", "/watchers")


def test_manage_watchers_tool_is_registered():
    from orchestrator.tools import registry

    assert "manage_watchers" in registry.registered_names()
    schema = registry.get_schemas(["manage_watchers"])[0]
    assert schema["parameters"]["required"] == ["action"]
