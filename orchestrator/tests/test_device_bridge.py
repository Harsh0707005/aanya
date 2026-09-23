"""Tests for the device bridge (local HTTP), registry, server endpoints, and
the device_remote tool.
"""

from __future__ import annotations

import threading
import time
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

from orchestrator import device_bridge
from orchestrator.device_bridge import _BridgeHandler, _run_command
from orchestrator.device_registry import DeviceRegistry, registry as global_registry
from orchestrator.server import app
from orchestrator.tools import device_remote
from orchestrator.tools.registry import execute


@pytest.fixture(autouse=True)
def _reset_global_registry():
    global_registry.clear()
    yield
    global_registry.clear()


# ------------------------------------------------------------------ local bridge HTTP


@pytest.fixture
def local_bridge(monkeypatch):
    """Start a real localhost bridge (no SSH / no register) for HTTP tests."""
    monkeypatch.setenv("AANYA_API_TOKEN", "test-bridge-token")
    monkeypatch.setenv("AANYA_BRIDGE", "1")
    # Isolate from any previous start() in this process.
    device_bridge.stop()
    port = device_bridge.start(skip_tunnel=True, skip_register=True)
    assert port is not None and port > 0
    yield port
    device_bridge.stop()


def test_bridge_rejects_missing_token(local_bridge):
    resp = requests.get(f"http://127.0.0.1:{local_bridge}/ping", timeout=5)
    assert resp.status_code == 401


def test_bridge_rejects_wrong_token(local_bridge):
    resp = requests.get(
        f"http://127.0.0.1:{local_bridge}/ping",
        headers={"Authorization": "Bearer wrong"},
        timeout=5,
    )
    assert resp.status_code == 401


def test_bridge_ping_ok_with_token(local_bridge):
    resp = requests.get(
        f"http://127.0.0.1:{local_bridge}/ping",
        headers={"Authorization": "Bearer test-bridge-token"},
        timeout=5,
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_bridge_run_echo(local_bridge):
    resp = requests.post(
        f"http://127.0.0.1:{local_bridge}/run",
        headers={
            "Authorization": "Bearer test-bridge-token",
            "Content-Type": "application/json",
        },
        json={"command": "echo hello-bridge"},
        timeout=10,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["exit_code"] == 0
    assert data["timed_out"] is False
    assert "hello-bridge" in data["stdout"]


def test_bridge_run_times_out(local_bridge):
    resp = requests.post(
        f"http://127.0.0.1:{local_bridge}/run",
        headers={
            "Authorization": "Bearer test-bridge-token",
            "Content-Type": "application/json",
        },
        json={"command": "sleep 5", "timeout": 1},
        timeout=10,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["timed_out"] is True
    assert data["exit_code"] == -1


def test_bridge_run_timeout_keeps_partial_output_and_ignores_orphans():
    import time

    from orchestrator.device_bridge import _run_command

    started = time.monotonic()
    data = _run_command("echo partial; sleep 299 & sleep 299", 1)
    assert time.monotonic() - started < 5
    assert data["timed_out"] is True
    assert data["exit_code"] == -1
    assert "partial" in data["stdout"]
    assert "timed out after 1s" in data["stderr"]


def test_run_command_helper_reads_token_from_env(monkeypatch):
    """Auth helper must re-read env each request (tests mutate it)."""
    monkeypatch.setenv("AANYA_API_TOKEN", "tok-a")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _BridgeHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ok = requests.get(
            f"http://127.0.0.1:{port}/ping",
            headers={"Authorization": "Bearer tok-a"},
            timeout=5,
        )
        assert ok.status_code == 200
        monkeypatch.setenv("AANYA_API_TOKEN", "tok-b")
        stale = requests.get(
            f"http://127.0.0.1:{port}/ping",
            headers={"Authorization": "Bearer tok-a"},
            timeout=5,
        )
        assert stale.status_code == 401
        fresh = requests.get(
            f"http://127.0.0.1:{port}/ping",
            headers={"Authorization": "Bearer tok-b"},
            timeout=5,
        )
        assert fresh.status_code == 200
    finally:
        server.shutdown()
        server.server_close()


def test_run_command_direct():
    result = _run_command("echo direct-ok", 5)
    assert result["exit_code"] == 0
    assert "direct-ok" in result["stdout"]
    assert result["timed_out"] is False


# ------------------------------------------------------------------ registry expiry


def test_registry_expiry(monkeypatch):
    reg = DeviceRegistry(expire_after=60.0)
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    info = reg.register("dev1", 43210, "laptop")
    assert reg.get("dev1") is not None
    assert len(reg.list_live()) == 1
    # Still inside window.
    now[0] = 1050.0
    assert reg.get("dev1") is not None
    # Past expiry.
    now[0] = 1000.0 + 60.0 + 0.1
    assert reg.get("dev1") is None
    assert reg.list_live() == []
    # Stale last_seen via direct mutation (same effect).
    reg.register("dev2", 43211, "phone")
    live = reg.get("dev2")
    assert live is not None
    live.last_seen = now[0] - 120.0
    assert reg.list_live() == []


# ------------------------------------------------------------------ server endpoints


@pytest.fixture
def api_client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", "server-test-token")
    # Clear auth lockout state between tests.
    from orchestrator import server as server_mod

    with server_mod._lock:
        server_mod._auth_failures.clear()
        server_mod._locked_until.clear()
    return TestClient(app)


def test_device_register_requires_auth(api_client):
    resp = api_client.post(
        "/device/register",
        json={"device_id": "d1", "bridge_port": 43210, "name": "x"},
    )
    assert resp.status_code == 401


def test_device_register_list_heartbeat(api_client):
    headers = {"Authorization": "Bearer server-test-token"}
    reg = api_client.post(
        "/device/register",
        headers=headers,
        json={"device_id": "mac-1", "bridge_port": 43210, "name": "Harsh's Mac"},
    )
    assert reg.status_code == 200
    body = reg.json()
    assert body["ok"] is True
    assert body["device"]["device_id"] == "mac-1"
    assert body["device"]["bridge_port"] == 43210

    listed = api_client.get("/device/list", headers=headers)
    assert listed.status_code == 200
    devices = listed.json()["devices"]
    assert len(devices) == 1
    assert devices[0]["device_id"] == "mac-1"
    assert devices[0]["name"] == "Harsh's Mac"

    hb = api_client.post(
        "/device/heartbeat",
        headers=headers,
        json={"device_id": "mac-1", "bridge_port": 43210},
    )
    assert hb.status_code == 200
    assert hb.json()["ok"] is True


def test_device_heartbeat_unknown_404(api_client):
    headers = {"Authorization": "Bearer server-test-token"}
    resp = api_client.post(
        "/device/heartbeat",
        headers=headers,
        json={"device_id": "never-registered"},
    )
    assert resp.status_code == 404
    assert "error" in resp.json()


# ------------------------------------------------------------------ device_remote tool


def test_device_remote_run_no_device():
    result = execute("device_remote", {"action": "run", "command": "echo hi"})
    assert result == (
        "No device is currently connected — the user is not running a local "
        "aanya client, so I can only operate on the server."
    )


def test_device_remote_list_empty():
    result = execute("device_remote", {"action": "list"})
    assert "No devices" in result


def test_device_remote_run_posts_to_bridge(monkeypatch, local_bridge):
    monkeypatch.setenv("AANYA_API_TOKEN", "test-bridge-token")
    global_registry.register("test-dev", local_bridge, "Test Device")

    result = execute(
        "device_remote",
        {"action": "run", "command": "echo from-tool", "device": "Test Device"},
    )
    assert "exit_code=0" in result
    assert "from-tool" in result
    assert "timed_out=False" in result


def test_device_remote_run_unreachable_bridge(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    # Port nothing is listening on.
    global_registry.register("gone", 1, "Gone Device")

    result = execute(
        "device_remote",
        {"action": "run", "command": "echo x", "device": "gone"},
    )
    assert result.startswith("error: device bridge")
    assert "unreachable" in result


def test_device_remote_run_with_mocked_post(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    global_registry.register("mock-dev", 43210, "Mock")

    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        resp = MagicMock(spec=requests.Response)
        resp.status_code = 200
        resp.ok = True
        resp.json.return_value = {
            "stdout": "mocked-out\n",
            "stderr": "",
            "exit_code": 0,
            "timed_out": False,
        }
        resp.text = ""
        return resp

    monkeypatch.setattr(device_remote.requests, "post", fake_post)
    result = execute("device_remote", {"action": "run", "command": "uname"})
    assert captured["url"] == "http://127.0.0.1:43210/run"
    assert captured["json"]["command"] == "uname"
    assert captured["headers"]["Authorization"] == "Bearer tok"
    assert "mocked-out" in result
    assert "exit_code=0" in result


def test_ensure_device_bridge_noop_when_local(monkeypatch):
    from orchestrator import remote_client

    monkeypatch.delenv("AANYA_MODE", raising=False)
    monkeypatch.setenv("AANYA_BRIDGE", "1")
    remote_client._bridge_ensure_attempted = False
    # Must not start anything in local mode.
    remote_client.ensure_device_bridge()
    assert device_bridge.is_running() is False


def test_ensure_device_bridge_noop_when_disabled(monkeypatch):
    from orchestrator import remote_client

    monkeypatch.setenv("AANYA_MODE", "server")
    monkeypatch.setenv("AANYA_BRIDGE", "0")
    remote_client._bridge_ensure_attempted = False
    remote_client.ensure_device_bridge()
    assert device_bridge.is_running() is False


def test_bridge_disabled_env(monkeypatch):
    monkeypatch.setenv("AANYA_BRIDGE", "0")
    device_bridge.stop()
    assert device_bridge.start(skip_tunnel=True, skip_register=True) is None
    assert device_bridge.is_running() is False
