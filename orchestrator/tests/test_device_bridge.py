"""Tests for the device bridge (local HTTP), registry, server endpoints, and
the device_remote tool.

Registry + tool calls are per-user: every register/heartbeat/get/list_live
takes ``user_id`` first. Tests use a fixed uuid string so they stay hermetic
without needing a real auth round trip (ownership isolation across two
real users is covered in test_device_ownership.py).
"""

from __future__ import annotations

import subprocess
import sys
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
from orchestrator.user_scope import OWNER_USER_ID

# Fixed per-test user — matches the owner the master-token path resolves to,
# so /device/* endpoints hit with AANYA_API_TOKEN and tool calls (which fall
# back to effective_user_id() == OWNER) share the same pool.
USER_A = str(OWNER_USER_ID)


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
    info = reg.register(USER_A, "dev1", 43210, "laptop")
    assert info.user_id == USER_A
    assert reg.get(USER_A, "dev1") is not None
    assert len(reg.list_live(USER_A)) == 1
    # Still inside window.
    now[0] = 1050.0
    assert reg.get(USER_A, "dev1") is not None
    # Past expiry.
    now[0] = 1000.0 + 60.0 + 0.1
    assert reg.get(USER_A, "dev1") is None
    assert reg.list_live(USER_A) == []
    # Stale last_seen via direct mutation (same effect).
    reg.register(USER_A, "dev2", 43211, "phone")
    live = reg.get(USER_A, "dev2")
    assert live is not None
    live.last_seen = now[0] - 120.0
    assert reg.list_live(USER_A) == []


def test_registry_user_isolation():
    """Two users with the same device_id stay as separate records."""
    reg = DeviceRegistry()
    user_b = "11111111-1111-1111-1111-111111111111"
    reg.register(USER_A, "same-id", 43210, "A's Mac")
    reg.register(user_b, "same-id", 43211, "B's Mac")
    a = reg.get(USER_A, "same-id")
    b = reg.get(user_b, "same-id")
    assert a is not None and b is not None
    assert a.bridge_port == 43210
    assert b.bridge_port == 43211
    assert [d.name for d in reg.list_live(USER_A)] == ["A's Mac"]
    assert [d.name for d in reg.list_live(user_b)] == ["B's Mac"]
    assert reg.unregister(USER_A, "same-id") is True
    assert reg.get(USER_A, "same-id") is None
    assert reg.get(user_b, "same-id") is not None  # B untouched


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
    assert body["device"]["user_id"] == USER_A
    assert "bridge_secret" not in body["device"]

    listed = api_client.get("/device/list", headers=headers)
    assert listed.status_code == 200
    payload = listed.json()
    devices = payload["devices"]
    assert len(devices) == 1
    assert devices[0]["device_id"] == "mac-1"
    assert devices[0]["name"] == "Harsh's Mac"
    assert "bridge_secret" not in devices[0]
    assert payload["conflicts"] == []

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


def test_device_unregister(api_client):
    headers = {"Authorization": "Bearer server-test-token"}
    api_client.post(
        "/device/register",
        headers=headers,
        json={"device_id": "mac-gone", "bridge_port": 43210, "name": "Temp"},
    )
    gone = api_client.post(
        "/device/unregister",
        headers=headers,
        json={"device_id": "mac-gone"},
    )
    assert gone.status_code == 200
    assert gone.json() == {"ok": True, "removed": True}
    listed = api_client.get("/device/list", headers=headers)
    assert listed.json()["devices"] == []
    # Second unregister is a soft miss, not an error.
    again = api_client.post(
        "/device/unregister",
        headers=headers,
        json={"device_id": "mac-gone"},
    )
    assert again.json() == {"ok": True, "removed": False}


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
    global_registry.register(USER_A, "test-dev", local_bridge, "Test Device")

    result = execute(
        "device_remote",
        {"action": "run", "command": "echo from-tool", "device": "Test Device"},
    )
    assert "exit_code=0" in result
    assert "from-tool" in result
    assert "timed_out=False" in result
    assert "ran on Test Device" in result


def test_device_remote_run_unreachable_bridge(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    # Port nothing is listening on.
    global_registry.register(USER_A, "gone", 1, "Gone Device")

    result = execute(
        "device_remote",
        {"action": "run", "command": "echo x", "device": "gone"},
    )
    assert result.startswith("error: device bridge")
    assert "unreachable" in result


def test_device_remote_run_with_mocked_post(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    global_registry.register(USER_A, "mock-dev", 43210, "Mock")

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


def test_device_remote_uses_bridge_secret(monkeypatch):
    """Per-device secret wins over AANYA_API_TOKEN when the device registered one."""
    monkeypatch.setenv("AANYA_API_TOKEN", "legacy-tok")
    global_registry.register(
        USER_A,
        "sec-dev",
        43210,
        "Secret Device",
        bridge_secret="per-device-secret",
    )
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["headers"] = headers
        resp = MagicMock(spec=requests.Response)
        resp.status_code = 200
        resp.ok = True
        resp.json.return_value = {
            "stdout": "ok\n",
            "stderr": "",
            "exit_code": 0,
            "timed_out": False,
        }
        resp.text = ""
        return resp

    monkeypatch.setattr(device_remote.requests, "post", fake_post)
    execute("device_remote", {"action": "run", "command": "true"})
    assert captured["headers"]["Authorization"] == "Bearer per-device-secret"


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


# ------------------------------------------------------------------ pure helpers + tunnel lifecycle


def test_candidate_remote_ports_default_and_shifted():
    assert device_bridge._candidate_remote_ports(43210) == list(range(43210, 43220))
    assert device_bridge._candidate_remote_ports(50000, count=10) == list(
        range(50000, 50010)
    )


def test_forward_failed_detects_collision_stderr():
    assert device_bridge._forward_failed(
        "Error: remote port forwarding failed for listen port 43210"
    )
    assert device_bridge._forward_failed("bind: Address already in use")
    assert device_bridge._forward_failed("Warning: Forwarding failed.")
    assert not device_bridge._forward_failed("all good — tunnel up")
    assert not device_bridge._forward_failed("")


def test_decide_host_key_action_all_branches():
    fp_a = "SHA256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    fp_b = "SHA256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    fp_pin = "SHA256:ccccccccccccccccccccccccccccccccccccccccccc"

    action, _ = device_bridge._decide_host_key_action("", fp_a, fp_a, False)
    assert action == "ok"

    action, _ = device_bridge._decide_host_key_action("", "", fp_a, False)
    assert action == "accept-new"

    action, reason = device_bridge._decide_host_key_action("", fp_a, fp_b, False)
    assert action == "rotate"
    assert "spot" in reason.lower() or "no pin" in reason.lower()

    action, _ = device_bridge._decide_host_key_action(fp_pin, fp_a, fp_pin, False)
    assert action == "rotate"

    action, reason = device_bridge._decide_host_key_action(fp_pin, fp_a, fp_b, False)
    assert action == "refuse"
    assert "pinned" in reason.lower() or "MITM" in reason

    action, reason = device_bridge._decide_host_key_action("", fp_a, fp_b, True)
    assert action == "refuse"
    assert "STRICT" in reason or "strict" in reason.lower()

    action, _ = device_bridge._decide_host_key_action("", fp_a, fp_b, "1")
    assert action == "refuse"


def test_build_ssh_argv_uses_dedicated_known_hosts(tmp_path, monkeypatch):
    key = tmp_path / "aanya_bridge"
    key.write_text("dummy-key\n", encoding="utf-8")
    monkeypatch.setenv("AANYA_BRIDGE_SSH_KEY", str(key))
    monkeypatch.setenv("AANYA_BRIDGE_SSH_HOST", "aanya.example")
    monkeypatch.delenv("AANYA_SERVER_URL", raising=False)
    kh = tmp_path / "bridge_known_hosts"
    kh.write_text("", encoding="utf-8")
    argv = device_bridge._build_ssh_argv(12345, 43210, kh)
    assert argv is not None
    assert f"UserKnownHostsFile={kh}" in argv
    assert "StrictHostKeyChecking=no" not in argv
    assert "StrictHostKeyChecking=accept-new" in argv
    joined = " ".join(argv)
    assert "StrictHostKeyChecking=no" not in joined


def test_bridge_secret_and_auth_prefer_bridge_secret(monkeypatch, tmp_path):
    """Register body + HTTP auth both use the same `_bridge_secret()` helper."""
    monkeypatch.setenv("AANYA_API_TOKEN", "legacy-api-token")
    monkeypatch.setenv("AANYA_BRIDGE_SECRET", "dedicated-bridge-secret")
    monkeypatch.setenv("AANYA_BRIDGE", "1")
    assert device_bridge._bridge_secret() == "dedicated-bridge-secret"

    posts: list[tuple[str, dict]] = []

    def capture(path, body):
        posts.append((path, dict(body)))
        return 200, {"ok": True}

    monkeypatch.setattr(device_bridge, "_post_to_server", capture)
    device_bridge.stop()
    port = device_bridge.start(skip_tunnel=True, skip_register=False)
    assert port is not None
    try:
        # Wait briefly for the synchronous register inside start().
        assert any(p == "/device/register" for p, _ in posts)
        reg_body = next(b for p, b in posts if p == "/device/register")
        assert reg_body["platform"] == sys.platform
        assert reg_body["bridge_secret"] == "dedicated-bridge-secret"
        # Never accidentally leak secret into platform/name fields.
        assert reg_body["bridge_secret"] not in (reg_body.get("name") or "")

        ok = requests.get(
            f"http://127.0.0.1:{port}/ping",
            headers={"Authorization": "Bearer dedicated-bridge-secret"},
            timeout=5,
        )
        assert ok.status_code == 200
        bad = requests.get(
            f"http://127.0.0.1:{port}/ping",
            headers={"Authorization": "Bearer legacy-api-token"},
            timeout=5,
        )
        assert bad.status_code == 401
    finally:
        device_bridge.stop()


def test_bridge_secret_falls_back_to_api_token(monkeypatch):
    monkeypatch.delenv("AANYA_BRIDGE_SECRET", raising=False)
    monkeypatch.setenv("AANYA_API_TOKEN", "only-api-token")
    assert device_bridge._bridge_secret() == "only-api-token"

    posts: list[tuple[str, dict]] = []

    def capture(path, body):
        posts.append((path, dict(body)))
        return 200, {"ok": True}

    monkeypatch.setattr(device_bridge, "_post_to_server", capture)
    monkeypatch.setenv("AANYA_BRIDGE", "1")
    device_bridge.stop()
    port = device_bridge.start(skip_tunnel=True, skip_register=False)
    assert port is not None
    try:
        reg_body = next(b for p, b in posts if p == "/device/register")
        assert reg_body["bridge_secret"] == "only-api-token"
        assert reg_body["platform"] == sys.platform
        ok = requests.get(
            f"http://127.0.0.1:{port}/ping",
            headers={"Authorization": "Bearer only-api-token"},
            timeout=5,
        )
        assert ok.status_code == 200
        bad = requests.get(
            f"http://127.0.0.1:{port}/ping",
            headers={"Authorization": "Bearer wrong"},
            timeout=5,
        )
        assert bad.status_code == 401
    finally:
        device_bridge.stop()


class _FakePopen:
    """Minimal Popen stand-in for tunnel supervisor tests (no real ssh)."""

    def __init__(self, argv, *, alive: bool, stderr_text: str = "", **_kwargs):
        self.args = argv
        self._alive = alive
        self.returncode = None if alive else 1
        self.stderr = _FakePipe(stderr_text)
        self.pid = 4242
        self._terminated = False

    def poll(self):
        return None if self._alive else self.returncode

    def wait(self, timeout=None):
        if self._alive:
            # Mimic a long-lived tunnel: block until terminated or timeout.
            if timeout is not None:
                raise subprocess.TimeoutExpired(self.args, timeout)
            while self._alive:
                time.sleep(0.05)
            return self.returncode
        return self.returncode

    def terminate(self):
        self._alive = False
        self.returncode = -15
        self._terminated = True

    def kill(self):
        self._alive = False
        self.returncode = -9


class _FakePipe:
    def __init__(self, text: str):
        self._data = text.encode("utf-8")

    def read(self):
        data, self._data = self._data, b""
        return data


def _prep_tunnel_env(monkeypatch, tmp_path):
    """Shared env + stubs so `_establish_tunnel` reaches Popen without real ssh."""
    key = tmp_path / "id_bridge"
    key.write_text("x", encoding="utf-8")
    kh = tmp_path / "bridge_known_hosts"
    kh.write_text("", encoding="utf-8")
    monkeypatch.setenv("AANYA_BRIDGE", "1")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    monkeypatch.setenv("AANYA_BRIDGE_SSH_KEY", str(key))
    monkeypatch.setenv("AANYA_BRIDGE_SSH_HOST", "bridge.test")
    monkeypatch.setenv("AANYA_BRIDGE_SERVER_PORT", "43210")
    monkeypatch.setattr(device_bridge, "_TUNNEL_GRACE_SECONDS", 0.15)
    monkeypatch.setattr(device_bridge, "_TUNNEL_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(device_bridge, "_TUNNEL_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(device_bridge, "_ensure_host_key", lambda host: kh)
    monkeypatch.setattr(device_bridge, "_BRIDGE_KNOWN_HOSTS", kh)
    return kh


def test_no_register_when_tunnel_exits_immediately(monkeypatch, tmp_path):
    _prep_tunnel_env(monkeypatch, tmp_path)
    posts: list[str] = []

    def capture(path, body):
        posts.append(path)
        return 200, {"ok": True}

    monkeypatch.setattr(device_bridge, "_post_to_server", capture)

    def fake_popen(argv, **kwargs):
        return _FakePopen(argv, alive=False, stderr_text="connection reset")

    monkeypatch.setattr(device_bridge.subprocess, "Popen", fake_popen)
    device_bridge.stop()
    port = device_bridge.start(skip_tunnel=False, skip_register=False)
    assert port is not None
    try:
        # Give the supervisor a moment to try (and fail) the tunnel.
        time.sleep(0.6)
        assert "/device/register" not in posts
        assert device_bridge._heartbeat_thread is None or not device_bridge._tunnel_up
    finally:
        device_bridge.stop()


def test_register_after_tunnel_stays_alive_past_grace(monkeypatch, tmp_path):
    _prep_tunnel_env(monkeypatch, tmp_path)
    posts: list[tuple[str, dict]] = []

    def capture(path, body):
        posts.append((path, dict(body)))
        return 200, {"ok": True}

    monkeypatch.setattr(device_bridge, "_post_to_server", capture)

    def fake_popen(argv, **kwargs):
        return _FakePopen(argv, alive=True)

    monkeypatch.setattr(device_bridge.subprocess, "Popen", fake_popen)
    device_bridge.stop()
    port = device_bridge.start(skip_tunnel=False, skip_register=False)
    assert port is not None
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not any(
            p == "/device/register" for p, _ in posts
        ):
            time.sleep(0.05)
        assert any(p == "/device/register" for p, _ in posts)
        reg = next(b for p, b in posts if p == "/device/register")
        assert reg["bridge_port"] == 43210
        assert reg["platform"] == sys.platform
        assert device_bridge._tunnel_up is True
        assert device_bridge._heartbeat_thread is not None
    finally:
        device_bridge.stop()


def test_port_collision_tries_next_candidate(monkeypatch, tmp_path):
    _prep_tunnel_env(monkeypatch, tmp_path)
    posts: list[tuple[str, dict]] = []
    spawned: list[int] = []

    def capture(path, body):
        posts.append((path, dict(body)))
        return 200, {"ok": True}

    monkeypatch.setattr(device_bridge, "_post_to_server", capture)

    def fake_popen(argv, **kwargs):
        # Extract remote port from `-R <port>:127.0.0.1:<local>`.
        remote = None
        for i, a in enumerate(argv):
            if a == "-R" and i + 1 < len(argv):
                remote = int(argv[i + 1].split(":", 1)[0])
                break
        assert remote is not None
        spawned.append(remote)
        if remote == 43210:
            return _FakePopen(
                argv,
                alive=False,
                stderr_text="Error: remote port forwarding failed for listen port 43210",
            )
        return _FakePopen(argv, alive=True)

    monkeypatch.setattr(device_bridge.subprocess, "Popen", fake_popen)
    device_bridge.stop()
    port = device_bridge.start(skip_tunnel=False, skip_register=False)
    assert port is not None
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not any(
            p == "/device/register" for p, _ in posts
        ):
            time.sleep(0.05)
        assert 43210 in spawned
        assert 43211 in spawned
        reg = next(b for p, b in posts if p == "/device/register")
        assert reg["bridge_port"] == 43211
    finally:
        device_bridge.stop()


def test_stop_unregisters_exactly_once(monkeypatch):
    posts: list[str] = []

    def capture(path, body):
        posts.append(path)
        return 200, {"ok": True}

    monkeypatch.setattr(device_bridge, "_post_to_server", capture)
    monkeypatch.setenv("AANYA_BRIDGE", "1")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    device_bridge.stop()
    port = device_bridge.start(skip_tunnel=True, skip_register=True)
    assert port is not None
    device_bridge.stop()
    unregister_calls = [p for p in posts if p == "/device/unregister"]
    assert len(unregister_calls) == 1
    # Second stop must not POST again.
    device_bridge.stop()
    assert len([p for p in posts if p == "/device/unregister"]) == 1
