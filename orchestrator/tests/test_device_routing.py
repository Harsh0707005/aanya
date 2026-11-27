"""Device-routing layer — local vs bridge vs refuse.

The critical property under test: a Mac-intended tool call must NEVER silently
execute on the server. Either it goes over the bridge, or it refuses loudly
with a message that says nothing was run on the server. Silent server-side
execution of e.g. ``rm -rf ~/Downloads`` on the aanya-server box is the
failure mode being prevented.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from orchestrator import device_routing
from orchestrator.device_registry import registry as global_registry
from orchestrator.tools.base import Tool
from orchestrator.tools.registry import execute, registered_names
from orchestrator.user_scope import OWNER_USER_ID

USER = str(OWNER_USER_ID)

_NO_DEVICE_REFUSAL_SNIPPET = (
    "error: this needs to run on the user's own Mac, and no device is connected "
    "for this user"
)

_EPHEMERAL_TOOLS: set[str] = set()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    global_registry.clear()
    # Default: routing ON, brain remote (so routing actually engages). Each
    # test that wants local-Mac behaviour overrides AANYA_HEADLESS=0.
    monkeypatch.setenv("AANYA_DEVICE_ROUTING", "1")
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    yield
    global_registry.clear()
    # Drop any disposable tools this file registered so they can't leak
    # into later test modules in a full-suite run.
    from orchestrator.tools import registry as reg_mod

    for name in list(_EPHEMERAL_TOOLS):
        reg_mod._REGISTRY.pop(name, None)
    _EPHEMERAL_TOOLS.clear()


class _FakeDeviceHandler(BaseHTTPRequestHandler):
    """A device's local bridge, as the server's router talks to it: bearer
    auth, GET /ping, POST /run {command, timeout} -> {stdout, stderr,
    exit_code, timed_out}. Same protocol the desktop app's SSH bridge serves."""

    def log_message(self, format, *args):  # noqa: A002
        return

    def _send(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        expected = os.environ.get("AANYA_API_TOKEN", "")
        header = self.headers.get("Authorization", "")
        supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
        return bool(expected and supplied) and secrets.compare_digest(supplied, expected)

    def do_GET(self):  # noqa: N802
        if not self._authorized():
            return self._send(401, {"error": "invalid or missing token"})
        if self.path.rstrip("/") == "/ping":
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if not self._authorized():
            return self._send(401, {"error": "invalid or missing token"})
        if self.path.rstrip("/") != "/run":
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(length) or b"{}")
        command = body.get("command")
        if not isinstance(command, str) or not command.strip():
            return self._send(400, {"error": "command is required"})
        timeout = max(1, int(body.get("timeout", 60)))
        try:
            r = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=timeout)
            self._send(200, {"stdout": r.stdout, "stderr": r.stderr,
                             "exit_code": r.returncode, "timed_out": False})
        except subprocess.TimeoutExpired:
            self._send(200, {"stdout": "", "stderr": f"timed out after {timeout}s",
                             "exit_code": -1, "timed_out": True})


@pytest.fixture
def local_bridge(monkeypatch):
    """A stand-in device listening on a free local port; yields that port."""
    monkeypatch.setenv("AANYA_API_TOKEN", "test-bridge-token")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeDeviceHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _register_fake_device_tool(*, bridgeable: bool, name: str = "fake_mac_tool"):
    """Register a disposable tool for this test; returns (tool, calls list).
    The autouse fixture unregisters afterward."""
    calls: list[dict] = []

    def handler(**kwargs):
        calls.append(kwargs)
        return "handler-ran-locally"

    tool = Tool(
        name=name,
        description="test-only mac tool",
        parameters={
            "type": "object",
            "properties": {
                "x": {"type": "string"},
            },
            "required": [],
        },
        handler=handler,
        runs_on="device",
        bridgeable=bridgeable,
    )
    from orchestrator.tools.registry import register

    register(tool)
    _EPHEMERAL_TOOLS.add(name)
    return tool, calls


# ------------------------------------------------------------------ 1. CRITICAL


def test_device_tool_refuses_when_no_device_handler_never_runs(monkeypatch):
    """THE CRITICAL ONE: runs_on=device, no device → refusal, handler NEVER
    invoked, no subprocess spawned."""
    _tool, calls = _register_fake_device_tool(bridgeable=True, name="crit_mac_tool")
    spawned: list = []

    real_run = subprocess.run

    def spy_run(*args, **kwargs):
        spawned.append((args, kwargs))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)
    # Also spy Popen in case anything uses it.
    real_popen = subprocess.Popen

    def spy_popen(*args, **kwargs):
        spawned.append(("Popen", args, kwargs))
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy_popen)

    result = execute("crit_mac_tool", {"x": "anything"})
    assert result.startswith(_NO_DEVICE_REFUSAL_SNIPPET)
    assert "crit_mac_tool" in result
    assert "Nothing was run on the server" in result
    assert calls == []  # handler NEVER invoked
    assert spawned == []  # no subprocess


# ------------------------------------------------------------------ 2. either, no device → local


def test_run_shell_no_device_still_runs_locally(monkeypatch):
    """runs_on=either with no device connected → local handler, unchanged."""
    from orchestrator.tools import run_shell as rs_mod

    calls: list = []
    real_handler = rs_mod._run_shell

    def spy(**kwargs):
        calls.append(kwargs)
        return real_handler(**kwargs)

    from orchestrator.tools import registry as reg_mod

    tool = reg_mod._REGISTRY["run_shell"]
    monkeypatch.setattr(tool, "handler", spy)

    result = execute("run_shell", {"command": "echo local-ok"})
    assert calls, "local handler must have been invoked"
    assert "local-ok" in result


# ------------------------------------------------------------------ 3. either + device → bridge


def test_run_shell_with_device_goes_over_bridge(monkeypatch, local_bridge):
    """With a device connected and brain remote, run_shell hits the bridge
    and the LOCAL handler is NOT called."""
    monkeypatch.setenv("AANYA_API_TOKEN", "test-bridge-token")
    global_registry.register(
        USER, "bridge-dev", local_bridge, "Bridge Mac", platform="darwin"
    )

    from orchestrator.tools import registry as reg_mod

    tool = reg_mod._REGISTRY["run_shell"]
    local_calls: list = []
    real_handler = tool.handler

    def spy(**kwargs):
        local_calls.append(kwargs)
        return real_handler(**kwargs)

    monkeypatch.setattr(tool, "handler", spy)

    result = execute("run_shell", {"command": "echo from-bridge"})
    assert local_calls == [], "local handler must NOT run when routed to device"
    assert "from-bridge" in result
    assert "exit_code=0" in result
    assert "ran on" in result
    assert "not on the server" in result


# ------------------------------------------------------------------ 4. where= force


def test_where_server_forces_local_even_with_device(monkeypatch, local_bridge):
    monkeypatch.setenv("AANYA_API_TOKEN", "test-bridge-token")
    global_registry.register(USER, "d", local_bridge, "Mac")

    from orchestrator.tools import registry as reg_mod

    tool = reg_mod._REGISTRY["run_shell"]
    local_calls: list = []
    real = tool.handler

    def spy(**kwargs):
        local_calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(tool, "handler", spy)

    result = execute(
        "run_shell", {"command": "echo forced-local", "where": "server"}
    )
    assert local_calls, "where=server must force the local handler"
    assert "forced-local" in result


def test_where_device_with_no_device_refuses(monkeypatch):
    result = execute(
        "run_shell", {"command": "echo nope", "where": "device"}
    )
    assert result.startswith(_NO_DEVICE_REFUSAL_SNIPPET)
    assert "run_shell" in result


# ------------------------------------------------------------------ 5. kill switches


def test_routing_disabled_always_local(monkeypatch):
    monkeypatch.setenv("AANYA_DEVICE_ROUTING", "0")
    _tool, calls = _register_fake_device_tool(
        bridgeable=True, name="disabled_route_tool"
    )
    # No device connected, routing off → local (handler runs).
    result = execute("disabled_route_tool", {})
    assert calls, "routing off must run the handler locally"
    assert result == "handler-ran-locally"


def test_brain_on_mac_runs_device_tool_locally(monkeypatch):
    """AANYA_HEADLESS=0 → brain IS the Mac; runs_on=device runs locally."""
    monkeypatch.setenv("AANYA_HEADLESS", "0")
    assert device_routing.brain_is_remote() is False
    _tool, calls = _register_fake_device_tool(
        bridgeable=False, name="local_mac_tool"
    )
    result = execute("local_mac_tool", {})
    assert calls
    assert result == "handler-ran-locally"


# ------------------------------------------------------------------ 6. bridge limitations


def test_run_shell_use_session_refuses_over_bridge(monkeypatch, local_bridge):
    monkeypatch.setenv("AANYA_API_TOKEN", "test-bridge-token")
    global_registry.register(USER, "d", local_bridge, "Mac")
    result = execute(
        "run_shell", {"command": "echo x", "use_session": True}
    )
    assert result.startswith("error:")
    assert "use_session" in result
    assert "Nothing was run" in result or "cannot run" in result


def test_terminal_read_refuses_over_bridge(monkeypatch, local_bridge):
    monkeypatch.setenv("AANYA_API_TOKEN", "test-bridge-token")
    global_registry.register(USER, "d", local_bridge, "Mac")
    result = execute("terminal", {"action": "read"})
    assert result.startswith("error:")
    assert "read" in result.lower() or "action" in result.lower()
    assert "Nothing was run" in result or "cannot run" in result


# ------------------------------------------------------------------ 7. not bridgeable


def test_non_bridgeable_device_tool_refuses(monkeypatch, local_bridge):
    monkeypatch.setenv("AANYA_API_TOKEN", "test-bridge-token")
    global_registry.register(USER, "d", local_bridge, "Mac")
    _tool, calls = _register_fake_device_tool(
        bridgeable=False, name="ax_only_tool"
    )
    result = execute("ax_only_tool", {})
    assert result.startswith("error:")
    assert "Nothing was run on the server" in result
    assert calls == []


# ------------------------------------------------------------------ 8. prompt block


def test_device_prompt_block_empty_when_local(monkeypatch):
    monkeypatch.setenv("AANYA_HEADLESS", "0")
    assert device_routing.device_prompt_block() == ""


def test_device_prompt_block_names_connected_device(monkeypatch):
    global_registry.register(
        USER, "mac-1", 43210, "Harsh's MacBook Air", platform="darwin"
    )
    block = device_routing.device_prompt_block(USER)
    assert "CONNECTED" in block
    assert "Harsh's MacBook Air" in block
    assert "darwin" in block
    assert "where=\"server\"" in block or 'where="server"' in block


def test_device_prompt_block_says_not_connected(monkeypatch):
    block = device_routing.device_prompt_block(USER)
    assert "NOT connected" in block
    assert "server" in block.lower()


# ------------------------------------------------------------------ 9. schema


def test_run_shell_schema_advertises_where():
    from orchestrator.tools import registry as reg_mod

    schema = reg_mod._REGISTRY["run_shell"].schema()
    props = schema["parameters"]["properties"]
    assert "where" in props
    assert set(props["where"]["enum"]) == {"auto", "server", "device"}


def test_terminal_schema_advertises_where():
    from orchestrator.tools import registry as reg_mod

    schema = reg_mod._REGISTRY["terminal"].schema()
    props = schema["parameters"]["properties"]
    assert "where" in props


def test_declared_device_tools_have_runs_on_device():
    """The Mac-only tools from §7 must declare runs_on=device."""
    from orchestrator.tools import registry as reg_mod

    expected = {
        "desktop_control",
        "screen_capture",
        "mac_notification",
        "whatsapp_local",
        "teams_local",
        "contacts_integration",
    }
    for name in expected:
        if name not in registered_names():
            pytest.skip(f"{name} not registered in this environment")
        tool = reg_mod._REGISTRY[name]
        assert tool.runs_on == "device", name
        assert tool.bridgeable is False, name


# ------------------------------------------------------------------ 10. ws capability path (additive)


def test_ws_device_capability_routes_advertised_tool(monkeypatch):
    """A ws device advertising a non-bridgeable tool name can carry it;
    the local handler is NEVER invoked (routed over the link stub)."""
    from orchestrator import device_link

    _tool, calls = _register_fake_device_tool(
        bridgeable=False, name="ws_cap_tool"
    )
    global_registry.register(
        USER,
        "ws-cap",
        0,
        "WS Mac",
        transport="ws",
        capabilities=["ws_cap_tool"],
        platform="darwin",
    )

    def fake_call(user_id, device_id, tool, args=None, timeout_s=60.0):
        assert user_id == USER
        assert device_id == "ws-cap"
        assert tool == "ws_cap_tool"
        return {"ok": True, "payload": {"text": "link-did-it"}}

    monkeypatch.setattr(device_link.hub, "call", fake_call)
    result = execute("ws_cap_tool", {})
    assert result == "link-did-it"
    assert calls == []


def test_ws_device_missing_capability_refuses(monkeypatch):
    _tool, calls = _register_fake_device_tool(
        bridgeable=False, name="ws_missing_cap"
    )
    global_registry.register(
        USER,
        "ws-miss",
        0,
        "WS Mac",
        transport="ws",
        capabilities=["run_shell"],
    )
    result = execute("ws_missing_cap", {})
    assert result.startswith("error:")
    assert "Nothing was run on the server" in result
    # Wording is about the DEVICE not advertising the tool (the old text
    # claimed the link "only carries shell commands", which is no longer true).
    assert "does not advertise support for it" in result
    assert "only carries shell commands today" not in result
    assert "ws_missing_cap" in result
    assert "run_shell" in result  # advertises what it DOES have
    assert calls == []


def test_device_prompt_block_lists_ws_capabilities(monkeypatch):
    global_registry.register(
        USER,
        "ws-prompt",
        0,
        "Link Mac",
        transport="ws",
        capabilities=["run_shell", "mac_notification"],
        platform="darwin",
    )
    block = device_routing.device_prompt_block(USER)
    assert "CONNECTED" in block
    assert "Link Mac" in block
    assert "run_shell" in block
    assert "mac_notification" in block
    assert "desktop_control" in block  # still-unreachable callout
    assert "screen_capture" in block


def test_no_device_refusal_wording_unchanged():
    """Pin the exact no-device refusal text — tests and the agent both
    depend on 'Nothing was run on the server'."""
    _tool, calls = _register_fake_device_tool(
        bridgeable=True, name="wording_pin_tool"
    )
    result = execute("wording_pin_tool", {})
    assert result.startswith(_NO_DEVICE_REFUSAL_SNIPPET)
    assert "Nothing was run on the server" in result
    assert calls == []


def test_coding_agents_stay_on_the_brain_even_when_a_device_could_carry_them(monkeypatch):
    """cursor_agent / claude_code are runs_on='server': they run where the
    brain runs (the owner's Mac in dev, the server in production), never over
    the device link — even when the connected app still advertises
    family:coding (an older build). The link is never called."""
    from orchestrator import device_link
    from orchestrator.tools.registry import _REGISTRY

    for name in ("cursor_agent", "claude_code"):
        assert _REGISTRY[name].family == "coding"
        assert _REGISTRY[name].runs_on == "server"
    global_registry.register(
        USER, "ws-coding", 0, "WS Mac",
        transport="ws", capabilities=["family:coding", "run_shell"], platform="darwin",
    )
    called = []
    monkeypatch.setattr(device_link.hub, "call", lambda *a, **k: called.append(a) or {"ok": True, "payload": {"text": "x"}})
    for name in ("cursor_agent", "claude_code"):
        route = device_routing.plan_route(_REGISTRY[name], user_id=USER)
        assert route.mode == "local", name
    # and with NO device at all a server tool is still local — no refusal
    global_registry.unregister(USER, "ws-coding")
    assert device_routing.plan_route(_REGISTRY["cursor_agent"], user_id=USER).mode == "local"
    assert called == []


def test_file_transfer_tools_route_to_the_device_as_fetch_file_and_save_file():
    """fetch_from_device / save_to_device are device tools carried by the
    fetch_file / save_file capabilities, and wire_call renames them."""
    from orchestrator.tools.registry import _REGISTRY

    assert _REGISTRY["fetch_from_device"].runs_on == "device"
    assert _REGISTRY["save_to_device"].runs_on == "device"
    assert device_routing.wire_call("fetch_from_device", {"path": "~/a.pdf"}) == ("fetch_file", {"path": "~/a.pdf"})
    assert device_routing.wire_call("save_to_device", {"path": "/w/out/a.pdf"})[0] == "save_file"
    global_registry.register(USER, "ws-files", 0, "WS Mac", transport="ws",
                             capabilities=["run_shell", "fetch_file", "save_file"], platform="darwin")
    assert device_routing.plan_route(_REGISTRY["fetch_from_device"], user_id=USER).mode == "device"
    global_registry.unregister(USER, "ws-files")
    global_registry.register(USER, "ws-old", 0, "Old app", transport="ws", capabilities=["run_shell"], platform="darwin")
    route = device_routing.plan_route(_REGISTRY["fetch_from_device"], user_id=USER)
    assert route.mode == "refuse" and "does not advertise support" in route.message
    assert "install" not in route.message.lower() or "don't ask" in route.message.lower()


def test_device_prompt_block_adds_linux_notes(monkeypatch):
    """A connected Linux device gets the Linux-specific guidance (no UI tree,
    OCR/vision for targets, xdotool input, X11 only); a Mac does not."""
    monkeypatch.setenv("AANYA_BRAIN_REMOTE", "1")
    global_registry.register(
        USER, "linux-1", 0, "Dev's PC", transport="ws",
        capabilities=["run_shell", "terminal", "screen_capture", "desktop_control", "family:browser"],
        platform="linux",
    )
    block = device_routing.device_prompt_block(USER)
    assert "LINUX DEVICE NOTES" in block
    assert "NO accessibility tree" in block
    assert "find_text/click_text" in block
    assert "WINDOWS DEVICE NOTES" not in block
    global_registry.unregister(USER, "linux-1")
    global_registry.register(USER, "mac-9", 0, "A Mac", transport="ws", capabilities=["run_shell"], platform="darwin")
    assert "LINUX DEVICE NOTES" not in device_routing.device_prompt_block(USER)


def test_device_prompt_block_says_not_to_call_a_pc_a_mac(monkeypatch):
    """Tool messages say "Mac" for the person's own computer; someone on Windows
    or Linux is told to be called "your PC" / "your computer" instead."""
    monkeypatch.setenv("AANYA_BRAIN_REMOTE", "1")
    global_registry.register(USER, "win-7", 0, "Work laptop", transport="ws",
                             capabilities=["run_shell", "terminal"], platform="Windows 11")
    block = device_routing.device_prompt_block(USER)
    assert 'say "your PC"' in block and 'never "your Mac"' in block
    global_registry.unregister(USER, "win-7")
    global_registry.register(USER, "lin-7", 0, "Box", transport="ws",
                             capabilities=["run_shell"], platform="linux")
    assert 'say "your computer"' in device_routing.device_prompt_block(USER)
    global_registry.unregister(USER, "lin-7")
    global_registry.register(USER, "mac-7", 0, "A Mac", transport="ws",
                             capabilities=["run_shell"], platform="darwin")
    assert "NAMING" not in device_routing.device_prompt_block(USER)
    global_registry.unregister(USER, "mac-7")
