"""Mac-purposed tools (screen, image files, browser, desktop control) executed
on the user's Mac over the app-native device link, with only bytes/data going
up to the brain.

The properties under test:
  * a connected Mac that advertises a capability (or a ``family:<name>``) is
    carried; otherwise the call is refused loudly — NEVER run on the server;
  * when routed to a device, the local handler is NEVER invoked;
  * on a Mac brain (brain_is_remote() False) nothing changes — handlers run;
  * a remote brain never launches / attaches to a browser on the server;
  * every executor turns a failed wire call into ``error: ...`` and never raises;
  * the executors REUSE the real tool logic (prompts, parsers, classifiers).
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from orchestrator import device_exec, device_link, device_routing, user_scope
from orchestrator.device_registry import registry as global_registry
from orchestrator.tools import browser_mcp, browser_vision, image_locate, view_image, web_api_call, web_api_probe
from orchestrator.tools import registry as tool_registry
from orchestrator.tools.registry import execute
from orchestrator.user_scope import OWNER_USER_ID

USER = str(OWNER_USER_ID)


def _png_b64(size=(64, 48), color=(200, 30, 30)) -> str:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _image_payload(*, label="img", context="", text="", n=1, **extra) -> dict:
    return {
        "images": [{"mime": "image/png", "data": _png_b64(), "label": label, "width": 64, "height": 48, **extra}
                   for _ in range(n)],
        "text": text,
        "meta": {"host": "mac", "platform": "darwin", "context": context},
    }


class FakeHub:
    """Stands in for ``device_link.hub.call``; records every wire call."""

    def __init__(self, handlers=None):
        self.handlers = handlers or {}
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, user_id, device_id, tool, args=None, timeout_s=60.0):
        assert user_id == USER
        self.calls.append((tool, dict(args or {})))
        handler = self.handlers.get(tool)
        if handler is None:
            return {"ok": False, "error": f"no fake handler for {tool}"}
        return handler(dict(args or {})) if callable(handler) else handler

    def tools(self) -> list[str]:
        return [t for t, _ in self.calls]


def _device(caps=("run_shell",), **kw):
    return SimpleNamespace(user_id=USER, device_id="mac-1", name="Mac", platform="darwin",
                           transport="ws", capabilities=tuple(caps), **kw)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    global_registry.clear()
    device_exec._ensured.clear()
    monkeypatch.setenv("AANYA_DEVICE_ROUTING", "1")
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    monkeypatch.delenv("AANYA_ALLOW_SERVER_BROWSER", raising=False)
    yield
    global_registry.clear()
    device_exec._ensured.clear()


@pytest.fixture
def hub(monkeypatch):
    h = FakeHub()
    monkeypatch.setattr(device_link.hub, "call", h)
    return h


@pytest.fixture(autouse=True)
def _browser_tools_mounted():
    """The browser tools mount only on macOS by default; make the test
    independent of the host platform (mount() is idempotent)."""
    browser_mcp.mount()


def _tool(name):
    return tool_registry._REGISTRY[name]


ALL_CAPS = ("run_shell", "terminal", "mac_notification", "screen_capture", "view_image",
            "image_locate", "browser_vision", "desktop_control", "family:browser")


def _register_mac(caps=ALL_CAPS):
    return global_registry.register(USER, "mac-1", 0, "Mac", transport="ws",
                                    capabilities=list(caps), platform="darwin")


# ------------------------------------------------------------- family capability gating


def test_family_capability_carries_every_tool_in_the_family():
    dev = _device(["family:browser"])
    assert device_routing.device_can_carry(dev, _tool("browser_snapshot"))
    assert device_routing.device_can_carry(dev, _tool("browser_connect"))
    assert device_routing.device_can_carry(dev, _tool("browser_vision"))
    assert device_routing.device_can_carry(dev, _tool("web_api_call"))


def test_family_capability_does_not_leak_to_other_tools():
    dev = _device(["family:browser"])
    for name in ("screen_capture", "view_image", "image_locate", "desktop_control", "run_shell"):
        assert not device_routing.device_can_carry(dev, _tool(name)), name


def test_name_capability_still_works_and_a_family_needs_its_own_string():
    assert device_routing.device_can_carry(_device(["view_image"]), _tool("view_image"))
    # advertising one browser tool by name does not carry the rest of the family
    dev = _device(["browser_snapshot"])
    assert device_routing.device_can_carry(dev, _tool("browser_snapshot"))
    assert not device_routing.device_can_carry(dev, _tool("browser_click"))
    assert not device_routing.device_can_carry(_device(["family:other"]), _tool("browser_click"))


def test_legacy_ssh_device_still_uses_bridgeable():
    legacy = SimpleNamespace(capabilities=())
    assert device_routing.device_can_carry(legacy, _tool("run_shell"))
    assert not device_routing.device_can_carry(legacy, _tool("browser_snapshot"))
    assert not device_routing.device_can_carry(legacy, _tool("screen_capture"))


# ------------------------------------------------------------- the mapping tables


def test_every_registered_executor_resolves():
    for tool_name, fn_name in device_routing.DEVICE_EXECUTORS.items():
        assert callable(getattr(device_exec, fn_name)), (tool_name, fn_name)
        assert tool_name in tool_registry._REGISTRY


def test_executor_for_picks_dedicated_then_generic_browser_then_none():
    assert device_routing.executor_for(_tool("screen_capture")) is device_exec.execute_screen_capture
    assert device_routing.executor_for(_tool("web_api_call")) is device_exec.execute_web_api_call
    assert device_routing.executor_for(_tool("browser_vision")) is device_exec.execute_browser_vision
    assert device_routing.executor_for(_tool("browser_connect")) is device_exec.execute_browser_connect
    assert device_routing.executor_for(_tool("browser_click")) is not None  # generic playwright
    assert device_routing.executor_for(_tool("run_shell")) is None
    assert device_routing.executor_for(_tool("mac_notification")) is None


def test_wire_call_mapping_lives_in_one_place():
    assert device_routing.wire_call("browser_click", {"target": "e1"}) == (
        "browser_mcp", {"name": "browser_click", "arguments": {"target": "e1"}})
    assert device_routing.wire_call("desktop_control", {"action": "list_apps"}) == (
        "local_tool", {"name": "desktop_control", "arguments": {"action": "list_apps"}})
    assert device_routing.wire_call("browser_connect", {"relaunch": True}) == ("browser_ensure", {"relaunch": True})
    assert device_routing.wire_call("browser_connect", {}) == ("browser_ensure", {})
    # wire-only names and single-wire tools pass straight through
    assert device_routing.wire_call("screen_capture", {"region": "full"}) == ("screen_capture", {"region": "full"})
    assert device_routing.wire_call("browser_cookies", {"host": "x"}) == ("browser_cookies", {"host": "x"})
    assert device_routing.wire_call("browser_read_file", {"filename": "a.png"}) == ("browser_read_file", {"filename": "a.png"})
    # browser_vision is a brain tool, not a Playwright tool
    assert device_routing.wire_call("browser_vision", {})[0] == "browser_vision"


def test_not_yet_reachable_no_longer_lists_reachable_tools():
    assert "screen_capture" not in device_routing._NOT_YET_REACHABLE
    assert "desktop_control" not in device_routing._NOT_YET_REACHABLE
    for still in ("contacts_integration", "whatsapp_local", "teams_local"):
        assert still in device_routing._NOT_YET_REACHABLE


def test_prompt_block_reports_only_what_the_connected_device_lacks():
    _register_mac(ALL_CAPS)
    block = device_routing.device_prompt_block(USER)
    tail = block.split("still NOT reachable from here:")[1]
    assert "screen_capture" not in tail and "desktop_control" not in tail and "browser" not in tail
    assert "whatsapp_local" in tail
    global_registry.clear()
    _register_mac(("run_shell", "mac_notification"))
    tail = device_routing.device_prompt_block(USER).split("still NOT reachable from here:")[1]
    assert "screen_capture" in tail and "desktop_control" in tail and "the browser tools" in tail


# ------------------------------------------------------------- brain local => local


LOCAL_ARGS = {
    "browser_navigate": {"url": "https://example.com"},
    "view_image": {"path": "/tmp/x.png"},
    "image_locate": {"target": "a sign", "path": "/tmp/x.png"},
    "screen_capture": {"question": "q"},
    "web_api_call": {"url": "https://example.com/a"},
    "desktop_control": {"action": "permission_status"},
}


@pytest.mark.parametrize("tool_name", [
    "browser_navigate", "browser_snapshot", "browser_connect", "browser_vision", "view_image",
    "image_locate", "screen_capture", "web_api_call", "web_api_probe", "desktop_control",
])
def test_brain_on_mac_plans_local_and_runs_the_handler(monkeypatch, tool_name):
    monkeypatch.setenv("AANYA_HEADLESS", "0")
    assert device_routing.brain_is_remote() is False
    tool = _tool(tool_name)
    assert device_routing.plan_route(tool).mode == "local"
    calls = []
    monkeypatch.setattr(tool, "handler", lambda **kw: calls.append(kw) or "handler-ran")
    args = LOCAL_ARGS.get(tool_name, {})
    assert execute(tool_name, args) == "handler-ran"
    assert calls, "the local handler must run when the brain IS the Mac"


def test_every_mac_purposed_tool_declares_runs_on_device():
    for name in ("view_image", "image_locate", "screen_capture", "desktop_control", "browser_vision",
                 "web_api_call", "web_api_probe", "browser_connect", "browser_navigate", "browser_click",
                 "browser_snapshot", "browser_evaluate", "browser_take_screenshot"):
        assert _tool(name).runs_on == "device", name
    for name, tool in tool_registry._REGISTRY.items():
        # captcha_solve is in the browser family but drives its own CDP
        # connection with no device path yet; it refuses on a remote brain
        # (next test) instead of being routed.
        if tool.family == "browser" and name != "captcha_solve":
            assert tool.runs_on == "device", name


def test_captcha_solve_refuses_on_a_remote_brain_instead_of_probing_the_server(monkeypatch):
    from orchestrator.captcha import solve as captcha_solve_mod

    monkeypatch.setattr(captcha_solve_mod, "status_text", lambda **k: pytest.fail("must not touch CDP"))
    out = execute("captcha_solve", {"action": "detect"})
    assert out.startswith("error:") and "user's own Mac" in out
    monkeypatch.setenv("AANYA_HEADLESS", "0")
    monkeypatch.setattr(captcha_solve_mod, "status_text", lambda **k: "local-status")
    assert execute("captcha_solve", {"action": "detect"}) == "local-status"


# ------------------------------------------------------------- routed => handler NEVER runs


ROUTED_CASES = [
    # (tool, arguments, {wire tool: payload})
    ("browser_navigate", {"url": "https://example.com"},
     {"browser_ensure": {"ok": True, "payload": {"text": "connected: ok"}},
      "browser_mcp": {"ok": True, "payload": {"text": "### Page\n- url: https://example.com", "is_error": False}}}),
    ("view_image", {"path": "/Users/x/a.png", "question": "what"},
     {"view_image": {"ok": True, "payload": _image_payload(label="a.png", context="An image file on disk: a.png (10 bytes).")}}),
    ("screen_capture", {"question": "what is this"},
     {"screen_capture": {"ok": True, "payload": _image_payload(label="full-screen", context="Frontmost app: Safari")}}),
    ("image_locate", {"target": "a sign", "path": "/Users/x/a.png"},
     {"image_locate": {"ok": True, "payload": _image_payload(label="a.png")}}),
    ("desktop_control", {"action": "permission_status"},
     {"local_tool": {"ok": True, "payload": {"text": "{\"ax_trusted\":true}"}}}),
    ("browser_connect", {},
     {"browser_ensure": {"ok": True, "payload": {"text": "connected: fine"}}}),
]


@pytest.mark.parametrize("tool_name,arguments,handlers", ROUTED_CASES, ids=[c[0] for c in ROUTED_CASES])
def test_routed_to_device_never_invokes_the_local_handler(monkeypatch, hub, tool_name, arguments, handlers):
    from orchestrator import site_memory, vision

    monkeypatch.setattr(site_memory, "note_visit", lambda url: None)
    monkeypatch.setattr(site_memory, "render_map", lambda url: "")
    monkeypatch.setattr(vision, "analyze", lambda *a, **k: "vision-answer")
    monkeypatch.setattr(view_image, "_analyze_with_fallback", lambda *a, **k: "vision-answer")
    monkeypatch.setattr(image_locate, "locate_file", lambda *a, **k: "locate-answer")
    hub.handlers.update(handlers)
    _register_mac()

    tool = _tool(tool_name)
    local_calls = []
    monkeypatch.setattr(tool, "handler", lambda **kw: local_calls.append(kw) or "RAN-ON-SERVER")
    spawned = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: spawned.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a))

    result = execute(tool_name, arguments)
    assert local_calls == [], "the local handler must NEVER run when routed to the device"
    assert "RAN-ON-SERVER" not in result
    assert not result.startswith("error:"), result
    assert hub.calls, "the call must have gone over the link"
    assert spawned == [], "nothing may be spawned on the server"


def test_plan_route_sends_mac_purposed_tools_to_a_capable_device():
    dev = _register_mac()
    for name in ("browser_navigate", "browser_vision", "web_api_call", "view_image", "screen_capture",
                 "image_locate", "desktop_control"):
        route = device_routing.plan_route(_tool(name), user_id=USER)
        assert route.mode == "device" and route.device is dev, name


def test_routed_call_without_a_connected_device_refuses_and_runs_nothing(monkeypatch):
    for tool_name in ("browser_navigate", "view_image", "screen_capture", "image_locate",
                      "browser_vision", "web_api_call", "web_api_probe", "desktop_control"):
        tool = _tool(tool_name)
        local_calls = []
        monkeypatch.setattr(tool, "handler", lambda **kw: local_calls.append(kw) or "RAN-ON-SERVER")
        props = tool.schema()["parameters"].get("properties") or {}
        required = tool.schema()["parameters"].get("required") or []
        args = {r: ("https://x.com" if r == "url" else "v") for r in required}
        result = execute(tool_name, args)
        assert result.startswith("error: this needs to run on the user's own Mac"), (tool_name, result)
        assert "Nothing was run on the server" in result
        assert local_calls == []
        assert tool_name in result
        del props


def test_a_device_that_cannot_carry_the_tool_is_refused_with_accurate_wording(monkeypatch):
    _register_mac(("run_shell", "terminal"))
    tool = _tool("browser_navigate")
    local_calls = []
    monkeypatch.setattr(tool, "handler", lambda **kw: local_calls.append(kw) or "RAN-ON-SERVER")
    result = execute("browser_navigate", {"url": "https://example.com"})
    assert result.startswith("error: ")
    assert "browser_navigate" in result
    assert "Nothing was run on the server" in result
    assert "run_shell, terminal" in result
    assert "only carries shell commands today" not in result
    assert local_calls == []


# ------------------------------------------------------------- server-side browser is OFF


def test_remote_brain_launch_instance_refuses_and_spawns_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(browser_mcp.subprocess, "run", lambda *a, **k: calls.append(a))
    assert browser_mcp.brain_is_remote() is True
    with pytest.raises(RuntimeError) as exc:
        browser_mcp.launch_instance()
    assert "user's own Mac" in str(exc.value)
    assert calls == []


def test_remote_brain_ensure_reachable_returns_loud_error_and_never_falls_back(monkeypatch):
    calls = []
    monkeypatch.setattr(browser_mcp.subprocess, "run", lambda *a, **k: calls.append(a))
    # Even a reachable server CDP endpoint must not be adopted.
    monkeypatch.setenv("AANYA_BROWSER_CDP", "http://127.0.0.1:9222")
    monkeypatch.setattr(browser_mcp, "cdp_alive", lambda *a, **k: calls.append("cdp_alive") or True)
    monkeypatch.setattr(browser_mcp, "_server", lambda: calls.append("_server") or pytest.fail("npx must not be spawned"))
    out = browser_mcp.ensure_browser_reachable()
    assert out is not None and out.startswith("error:")
    assert "user's own Mac" in out
    assert calls == []
    # the local handlers surface the same error instead of running
    monkeypatch.setattr(browser_mcp, "session_cookies", lambda *a, **k: calls.append("cookies") or {})
    assert browser_mcp._connect(relaunch=True).startswith("error:")
    assert browser_mcp._connect().startswith("error:")
    assert web_api_call._web_api_call("https://example.com/x").startswith("error:")
    assert calls == []


def test_explicit_opt_in_restores_the_server_browser(monkeypatch):
    monkeypatch.setenv("AANYA_ALLOW_SERVER_BROWSER", "1")
    assert browser_mcp.server_browser_refusal() is None
    ran = []
    monkeypatch.setattr(browser_mcp.subprocess, "run", lambda *a, **k: ran.append(a))
    browser_mcp.launch_instance()
    assert ran, "with the explicit opt-in launch_instance behaves as before"
    monkeypatch.setattr(browser_mcp, "cdp_alive", lambda *a, **k: True)
    assert browser_mcp.ensure_browser_reachable() is None


def test_brain_on_mac_can_launch_a_browser(monkeypatch):
    monkeypatch.setenv("AANYA_HEADLESS", "0")
    assert browser_mcp.server_browser_refusal() is None
    ran = []
    monkeypatch.setattr(browser_mcp.subprocess, "run", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(browser_mcp.Path, "mkdir", lambda *a, **k: None)
    browser_mcp.launch_instance()
    assert ran


# ------------------------------------------------------------- executors: failures


EXECUTOR_CALLS = [
    ("execute_screen_capture", {"question": "q"}),
    ("execute_view_image", {"path": "/x.png"}),
    ("execute_image_locate", {"target": "t", "path": "/x.png"}),
    ("execute_desktop_control", {"action": "list_apps"}),
    ("execute_browser_connect", {}),
    ("execute_browser_vision", {"question": "q"}),
    ("execute_web_api_probe", {}),
    ("execute_web_api_call", {"url": "https://example.com/a"}),
]


@pytest.mark.parametrize("fn_name,args", EXECUTOR_CALLS, ids=[c[0] for c in EXECUTOR_CALLS])
def test_wire_failure_becomes_error_text(monkeypatch, hub, fn_name, args):
    monkeypatch.setattr(hub, "handlers", {})  # every wire call -> {"ok": False, "error": "no fake handler ..."}
    out = getattr(device_exec, fn_name)(_device(ALL_CAPS), args)
    assert isinstance(out, str) and out.startswith("error:"), out


@pytest.mark.parametrize("fn_name,args", EXECUTOR_CALLS, ids=[c[0] for c in EXECUTOR_CALLS])
def test_an_explicit_ok_false_frame_is_reported_verbatim(monkeypatch, hub, fn_name, args):
    class Always:
        def __call__(self, *a, **k):
            return {"ok": False, "error": "device says no"}

    monkeypatch.setattr(device_link.hub, "call", Always())
    out = getattr(device_exec, fn_name)(_device(ALL_CAPS), args)
    assert out == "error: device says no" or out.startswith("error:"), out
    assert "device says no" in out


@pytest.mark.parametrize("fn_name,args", EXECUTOR_CALLS, ids=[c[0] for c in EXECUTOR_CALLS])
def test_an_executor_never_raises(monkeypatch, fn_name, args):
    def boom(*a, **k):
        raise RuntimeError("link exploded")

    monkeypatch.setattr(device_link.hub, "call", boom)
    out = getattr(device_exec, fn_name)(_device(ALL_CAPS), args)
    assert isinstance(out, str) and out.startswith("error:")


def test_a_malformed_payload_is_an_error_not_a_crash(monkeypatch, hub):
    hub.handlers["screen_capture"] = {"ok": True, "payload": {"images": [], "text": ""}}
    out = device_exec.execute_screen_capture(_device(), {"question": "q"})
    assert out.startswith("error:") and "no image" in out
    hub.handlers["screen_capture"] = {"ok": True, "payload": {"images": "nope"}}
    assert device_exec.execute_screen_capture(_device(), {"question": "q"}).startswith("error:")


def test_a_device_error_text_is_not_double_prefixed(hub):
    hub.handlers["screen_capture"] = {"ok": False, "error": "error: screen capture needs permission"}
    assert device_exec.execute_screen_capture(_device(), {"question": "q"}) == "error: screen capture needs permission"


# ------------------------------------------------------------- executors: behaviour


def test_screen_capture_analyses_on_the_brain_with_the_macs_context(monkeypatch, hub):
    from orchestrator import vision

    seen = {}
    monkeypatch.setattr(vision, "analyze", lambda img, q, ctx=None: seen.update(img=img, q=q, ctx=ctx) or "it says hi")
    monkeypatch.setattr(vision, "on_screen_context", lambda: pytest.fail("must not ask the SERVER what is frontmost"))
    hub.handlers["screen_capture"] = {"ok": True, "payload": _image_payload(context="Frontmost app: Mail")}
    out = device_exec.execute_screen_capture(_device(), {"question": "what is this?"})
    assert out == "it says hi"
    assert seen["q"] == "what is this?" and seen["ctx"] == "Frontmost app: Mail" and seen["img"]
    assert hub.calls[0] == ("screen_capture", {"region": "full", "question": "what is this?"})


def test_screen_capture_keeps_the_region_safety_net_in_one_place(hub, monkeypatch):
    from orchestrator import vision

    monkeypatch.setattr(vision, "analyze", lambda *a, **k: "ok")
    hub.handlers["screen_capture"] = {"ok": True, "payload": _image_payload()}
    device_exec.execute_screen_capture(_device(), {"question": "what is this", "region": "region"})
    assert hub.calls[-1][1]["region"] == "full"  # no select intent -> downgraded
    device_exec.execute_screen_capture(_device(), {"question": "let me select an area", "region": "region"})
    assert hub.calls[-1][1]["region"] == "region"
    from orchestrator.tools import screen_capture

    assert screen_capture.effective_region("what is this", "region") == "full"
    assert screen_capture.effective_region("just this part", "region") == "region"


def test_screen_capture_falls_back_to_a_neutral_context_never_the_servers(monkeypatch, hub):
    from orchestrator import vision

    seen = {}
    monkeypatch.setattr(vision, "analyze", lambda img, q, ctx=None: seen.update(ctx=ctx) or "ok")
    hub.handlers["screen_capture"] = {"ok": True, "payload": _image_payload(context="")}
    device_exec.execute_screen_capture(_device(), {"question": "q"})
    assert "Mac" in seen["ctx"]


def test_view_image_still_uses_the_macs_context_and_shared_default_question(monkeypatch, hub):
    seen = []
    monkeypatch.setattr(view_image, "_analyze_with_fallback",
                        lambda b64, q, context=None: seen.append((q, context)) or "answer")
    ctx = view_image.still_context("a.png", 10)
    hub.handlers["view_image"] = {"ok": True, "payload": _image_payload(label="a.png", context=ctx)}
    assert device_exec.execute_view_image(_device(), {"path": "/Users/x/a.png"}) == "answer"
    assert seen == [(view_image.DEFAULT_QUESTION, ctx)]
    assert hub.calls[0] == ("view_image", {"path": "/Users/x/a.png"})


def test_view_image_crop_is_announced_like_the_local_handler(monkeypatch, hub):
    monkeypatch.setattr(view_image, "_analyze_with_fallback", lambda *a, **k: "small text")
    note = "crop [0, 0, 10, 10] of a 100x100 image"
    hub.handlers["view_image"] = {"ok": True, "payload": _image_payload(
        label="crop 0,0-10,10", text=note, context=view_image.crop_context(note, "a.png"))}
    out = device_exec.execute_view_image(_device(), {"path": "/x/a.png", "region": [0, 0, 10, 10], "question": "q"})
    assert out == view_image.crop_prefix(note) + "small text"
    assert hub.calls[0][1]["region"] == [0, 0, 10, 10]


def test_view_image_video_frames_get_frame_prefixes_and_are_joined(monkeypatch, hub):
    seen = []
    monkeypatch.setattr(view_image, "_analyze_with_fallback",
                        lambda b64, q, context=None: seen.append(context) or f"ans{len(seen)}")
    payload = _image_payload(n=2, context="Frames extracted from the video file clip.mp4 (99 bytes).",
                             text="Extracted 2 frame(s) from clip.mp4: frame at 30s; frame at 31.5s.")
    payload["images"][0]["label"] = "frame at 30s"
    payload["images"][1]["label"] = "frame at 31.5s"
    hub.handlers["view_image"] = {"ok": True, "payload": payload}
    out = device_exec.execute_view_image(_device(), {"path": "/x/clip.mp4", "at_seconds": [30, 31.5]})
    assert out == "[frame at 30.00s] ans1\n\n[frame at 31.50s] ans2"
    assert seen[0] == view_image.frame_context(30.0, "clip.mp4")
    assert hub.calls[0][1]["at_seconds"] == [30, 31.5]


def test_view_image_helpers_are_what_the_local_handler_uses():
    """No duplicated prompt text: the local handler builds its strings from
    the same helpers the executor uses."""
    import inspect

    src = inspect.getsource(view_image._view_image)
    for helper in ("resolve_question(", "still_context(", "crop_context(", "crop_prefix(",
                   "frame_context(", "frame_prefix(", "join_answers("):
        assert helper in src, helper


def test_image_locate_analyses_a_temp_copy_on_the_brain_then_deletes_it(monkeypatch, hub, tmp_path):
    monkeypatch.setattr(image_locate, "_OUT_DIR", tmp_path / "locate")
    monkeypatch.setattr(image_locate, "analyze", lambda b64, q, context=None: "a red rectangle")
    seen = {}
    real = image_locate.locate_file

    def spy(target, src, **kw):
        seen["path"] = src
        seen["existed"] = src.exists()
        seen["kw"] = kw
        return real(target, src, **kw)

    monkeypatch.setattr(image_locate, "locate_file", spy)
    hub.handlers["image_locate"] = {"ok": True, "payload": _image_payload(label="poster.png")}
    out = device_exec.execute_image_locate(_device(), {"target": "red thing", "path": "/Users/x/poster.png"})
    assert "looking for 'red thing' in file poster.png (64x48px)" in out
    assert "a red rectangle" in out
    assert seen["existed"] is True and not seen["path"].exists(), "temp file must be deleted"
    assert list((tmp_path / "locate").glob("*_final1.png")), "crops are saved where the analysis happened"
    assert hub.calls == [("image_locate", {"path": "/Users/x/poster.png"})]


def test_image_locate_deletes_the_temp_file_even_when_locating_fails(monkeypatch, hub):
    seen = {}

    def boom(target, src, **kw):
        seen["path"] = src
        raise RuntimeError("vision down")

    monkeypatch.setattr(image_locate, "locate_file", boom)
    hub.handlers["image_locate"] = {"ok": True, "payload": _image_payload()}
    out = device_exec.execute_image_locate(_device(), {"target": "t", "path": "/x.png"})
    assert out.startswith("error:") and "vision down" in out
    assert not seen["path"].exists()


def test_image_locate_pano_needs_no_mac_and_video_frames_come_via_view_image(monkeypatch, hub):
    monkeypatch.setattr(image_locate, "_image_locate", lambda target, **kw: f"pano:{kw['pano_id']}")
    assert device_exec.execute_image_locate(_device(), {"target": "sign", "pano_id": "abc"}) == "pano:abc"
    assert hub.calls == []

    monkeypatch.setattr(image_locate, "locate_file", lambda target, src, **kw: kw["origin"])
    hub.handlers["view_image"] = {"ok": True, "payload": _image_payload(label="frame at 12s")}
    out = device_exec.execute_image_locate(_device(), {"target": "sign", "path": "/x/v.mp4", "at_seconds": 12})
    assert out == "frame at 12.00s of /x/v.mp4"
    assert hub.calls[0] == ("view_image", {"path": "/x/v.mp4", "at_seconds": [12.0]})


def test_desktop_control_goes_through_local_tool(hub):
    hub.handlers["local_tool"] = {"ok": True, "payload": {"text": "{\"ax_trusted\":true}"}}
    out = device_exec.execute_desktop_control(_device(), {"action": "permission_status"})
    assert out == '{"ax_trusted":true}'
    assert hub.calls == [("local_tool", {"name": "desktop_control", "arguments": {"action": "permission_status"}})]


def test_browser_tool_runs_ensure_once_then_reuses_it_and_shares_decoration(monkeypatch, hub):
    from orchestrator import site_memory

    monkeypatch.setattr(site_memory, "note_visit", lambda url: None)
    monkeypatch.setattr(site_memory, "render_map", lambda url: "MAP FOR example.com")
    hub.handlers["browser_ensure"] = {"ok": True, "payload": {"text": "connected: ok"}}
    hub.handlers["browser_mcp"] = {"ok": True, "payload": {"text": "PAGE", "is_error": False}}
    dev = _device()
    out = device_exec.execute_browser_mcp_tool(dev, "browser_navigate", {"url": "https://example.com"})
    assert out == "[site memory] MAP FOR example.com\n\nPAGE"  # same decoration as the local handler
    out2 = device_exec.execute_browser_mcp_tool(dev, "browser_snapshot", {})
    assert out2 == "PAGE"
    assert hub.tools() == ["browser_ensure", "browser_mcp", "browser_mcp"]
    assert hub.calls[1] == ("browser_mcp", {"name": "browser_navigate", "arguments": {"url": "https://example.com"}})


def test_browser_tool_truncates_like_the_local_handler(hub):
    big = "x" * (browser_mcp._MAX_RESULT_CHARS + 500)
    hub.handlers["browser_ensure"] = {"ok": True, "payload": {"text": "connected"}}
    hub.handlers["browser_mcp"] = {"ok": True, "payload": {"text": big, "is_error": False}}
    out = device_exec.execute_browser_mcp_tool(_device(), "browser_snapshot", {})
    assert out == browser_mcp._truncate(big)
    assert "truncated" in out


def test_browser_ensure_failure_short_circuits_and_a_failed_call_forces_a_re_ensure(hub):
    hub.handlers["browser_ensure"] = {"ok": True, "payload": {"text": "error: nothing is listening", "is_error": True}}
    out = device_exec.execute_browser_mcp_tool(_device(), "browser_snapshot", {})
    assert out == "error: nothing is listening"
    assert hub.tools() == ["browser_ensure"]

    hub.calls.clear()
    hub.handlers["browser_ensure"] = {"ok": True, "payload": {"text": "connected"}}
    hub.handlers["browser_mcp"] = {"ok": False, "error": "the browser bridge exited"}
    dev = _device()
    assert device_exec.execute_browser_mcp_tool(dev, "browser_snapshot", {}).startswith("error: the browser bridge exited")
    hub.handlers["browser_mcp"] = {"ok": True, "payload": {"text": "back"}}
    hub.calls.clear()
    assert device_exec.execute_browser_mcp_tool(dev, "browser_snapshot", {}) == "back"
    assert hub.tools() == ["browser_ensure", "browser_mcp"], "a failed call must clear the ensure cache"


def test_browser_connect_relaunch_uses_browser_ensure(hub):
    hub.handlers["browser_ensure"] = {"ok": True, "payload": {"text": "connected: relaunched"}}
    assert device_exec.execute_browser_connect(_device(), {"relaunch": True}) == "connected: relaunched"
    assert hub.calls == [("browser_ensure", {"relaunch": True})]


def test_browser_vision_screenshots_on_the_mac_and_analyses_on_the_brain(monkeypatch, hub):
    seen = {}
    monkeypatch.setattr(browser_vision, "analyze", lambda img, q, ctx: seen.update(q=q, ctx=ctx) or "  a login page  ")

    def shot(args):
        seen["shot_args"] = args
        name = args["filename"].rsplit("/", 1)[1]
        return {"ok": True, "payload": {"text": f"### Result\n- [Screenshot of viewport](../../../.aanya/browser/{name})", "is_error": False}}

    def evaluate(args):
        return {"ok": True, "payload": {"text": json.dumps({"url": "https://a.test/x", "title": "Login"})}}

    def mcp(args):
        return shot(args["arguments"]) if args["name"] == "browser_take_screenshot" else evaluate(args["arguments"])

    hub.handlers.update({
        "browser_ensure": {"ok": True, "payload": {"text": "connected"}},
        "browser_mcp": mcp,
        "browser_read_file": lambda a: {"ok": True, "payload": _image_payload(label=a["filename"])},
        "run_shell": {"ok": True, "payload": {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False}},
    })
    out = device_exec.execute_browser_vision(_device(ALL_CAPS), {"question": "what is shown", "full_page": True})
    assert out == "a login page"
    # same arg builders as the local path, but a Mac-valid relative filename
    assert seen["shot_args"]["fullPage"] is True and seen["shot_args"]["scale"] == "css"
    assert seen["shot_args"]["filename"].startswith(browser_vision.REMOTE_SCREENSHOT_DIR + "/browser_vision_")
    assert seen["q"] == "what is shown"
    assert "Page URL: https://a.test/x" in seen["ctx"] and "Page title: Login" in seen["ctx"]
    read = [a for t, a in hub.calls if t == "browser_read_file"]
    assert read and "/" not in read[0]["filename"], "reads by name under ~/.aanya/browser"
    cleanup = [a for t, a in hub.calls if t == "run_shell"]
    assert cleanup and cleanup[0]["command"].startswith('rm -f -- "$HOME/.aanya/browser/browser_vision_')


def test_browser_vision_reports_a_missing_screenshot_file(hub):
    hub.handlers.update({
        "browser_ensure": {"ok": True, "payload": {"text": "connected"}},
        "browser_mcp": {"ok": True, "payload": {"text": "wrote it somewhere", "is_error": False}},
        "browser_read_file": {"ok": False, "error": "error: no such file"},
    })
    out = device_exec.execute_browser_vision(_device(ALL_CAPS), {})
    assert out.startswith("error: screenshot file missing after browser_take_screenshot")


def test_web_api_probe_parses_the_macs_log_with_the_same_pure_functions(hub):
    log = "\n".join([
        "1. [GET] https://site.test/app.js",
        "2. [POST] https://site.test/api/messages/send",
        "3. [GET] https://cdn.test/logo.png",
    ])
    hub.handlers.update({
        "browser_ensure": {"ok": True, "payload": {"text": "connected"}},
        "browser_mcp": lambda a: {"ok": True, "payload": {"text": log, "is_error": False}},
    })
    remote = device_exec.execute_web_api_probe(_device(), {"filter": "api", "top": 5})
    local = web_api_probe.probe(lambda name, args: (log, False), filter="api", top=5)
    assert remote == local and "#2  [POST]" in remote
    assert hub.calls[-1] == ("browser_mcp", {"name": "browser_network_requests",
                                             "arguments": {"static": False, "filter": "api"}})


def test_web_api_probe_detail_masks_secrets_byte_identically(hub):
    parts = {
        "request-headers": "Cookie: li_at=SUPERSECRETVALUE123\nAccept: */*",
        "request-body": "{\"a\":1}",
        "response-headers": "Content-Type: application/json",
        "response-body": "{\"ok\":true}",
    }
    hub.handlers.update({
        "browser_ensure": {"ok": True, "payload": {"text": "connected"}},
        "browser_mcp": lambda a: {"ok": True, "payload": {"text": parts[a["arguments"]["part"]], "is_error": False}},
    })
    remote = device_exec.execute_web_api_probe(_device(), {"index": 2})
    local = web_api_probe.probe(lambda name, args: (parts[args["part"]], False), index=2)
    assert remote == local
    assert "SUPERSECRETVALUE123" not in remote


def _cookie_handlers(cookies, http):
    return {"browser_cookies": {"ok": True, "payload": {"cookies": cookies}}, "http_request": http}


def test_web_api_call_is_made_from_the_mac_and_never_leaks_cookie_values(hub):
    hub.handlers.update(_cookie_handlers(
        {"li_at": "SECRET_AUTH", "JSESSIONID": '"ajax:99"'},
        {"ok": True, "payload": {"status": 200, "headers": {"content-type": "application/json"},
                                 "body": json.dumps({"count": 3})}}))
    out = device_exec.execute_web_api_call(_device(), {
        "url": "https://site.test/api/x", "csrf_from_cookie": "JSESSIONID",
        "headers": {"Cookie": "FORGED=1", "x-extra": "1"}})
    assert out.startswith("200 OK — GET https://site.test/api/x (session: 2 cookie(s) attached for site.test)")
    assert '"count": 3' in out
    assert "SECRET_AUTH" not in out and "ajax:99" not in out
    assert hub.tools() == ["browser_cookies", "http_request"]
    sent = hub.calls[1][1]
    assert sent["method"] == "GET" and sent["url"] == "https://site.test/api/x"
    assert sent["headers"]["Cookie"] == "li_at=SECRET_AUTH; JSESSIONID=\"ajax:99\""
    assert sent["headers"]["csrf-token"] == "ajax:99" and sent["headers"]["x-extra"] == "1"
    assert "FORGED" not in sent["headers"]["Cookie"]


def test_web_api_call_headers_match_the_local_builder_exactly():
    cookies = {"a": "1", "JSESSIONID": '"tok"'}
    built = web_api_call.build_request_headers(cookies, "JSESSIONID", {"cookie": "x", "Accept": "text/html"})
    assert built["Cookie"] == 'a=1; JSESSIONID="tok"'
    assert built["csrf-token"] == "tok" and built["Accept"] == "text/html"
    assert built["User-Agent"] == web_api_call._UA


@pytest.mark.parametrize("status,headers,needle", [
    (302, {"Location": "https://site.test/uas/login"}, "session expired / blocked"),
    (429, {}, "429 rate limited"),
    (401, {}, "401 unauthorized"),
    (403, {}, "403 forbidden"),
    (500, {}, "returned an error status"),
])
def test_web_api_call_classification_is_the_shared_one(hub, status, headers, needle):
    hub.handlers.update(_cookie_handlers({"c": "VALUE"}, {"ok": True, "payload": {"status": status, "headers": headers, "body": "b"}}))
    out = device_exec.execute_web_api_call(_device(), {"url": "https://site.test/api/x"})
    assert needle in out
    assert "VALUE" not in out
    local = web_api_call.classify_response("GET", "https://site.test/api/x", "site.test", status, headers, "b", 1)
    assert out == local


def test_web_api_call_write_gets_the_verify_note_and_sends_the_body(hub):
    hub.handlers.update(_cookie_handlers({"c": "v"}, {"ok": True, "payload": {"status": 201, "headers": {}, "body": "{}"}}))
    out = device_exec.execute_web_api_call(_device(), {"url": "https://s.test/a", "method": "post", "body": "{\"x\":1}"})
    assert "VERIFY the actual effect" in out
    assert hub.calls[1][1]["method"] == "POST" and hub.calls[1][1]["body"] == '{"x":1}'


def test_web_api_call_no_session_and_validation_short_circuit_before_the_request(hub):
    hub.handlers.update(_cookie_handlers({}, {"ok": True, "payload": {"status": 200, "headers": {}, "body": ""}}))
    out = device_exec.execute_web_api_call(_device(), {"url": "https://s.test/a"})
    assert out.startswith("error: no live session for s.test")
    assert hub.tools() == ["browser_cookies"]
    assert device_exec.execute_web_api_call(_device(), {"url": "ftp://x"}).startswith("error:")
    assert device_exec.execute_web_api_call(_device(), {"url": "https://x.test", "method": "FROB"}).startswith("error:")
    hub.calls.clear()
    device_exec.execute_web_api_call(_device(), {"url": "https://s.test/a", "allow_no_session": True})
    assert hub.tools() == ["browser_cookies", "http_request"]


def test_web_api_call_timeout_and_transport_errors(hub):
    hub.handlers.update(_cookie_handlers({"c": "v"}, {"ok": False, "error": "timed out waiting for device after 35s"}))
    assert device_exec.execute_web_api_call(_device(), {"url": "https://s.test/a"}) == web_api_call.timeout_error("s.test")
    hub.handlers["http_request"] = {"ok": False, "error": "ECONNREFUSED"}
    out = device_exec.execute_web_api_call(_device(), {"url": "https://s.test/a"})
    assert out.startswith("error: request failed: ECONNREFUSED")
    hub.handlers["http_request"] = {"ok": True, "payload": {"headers": {}, "body": ""}}
    assert device_exec.execute_web_api_call(_device(), {"url": "https://s.test/a"}).startswith("error:")


# ------------------------------------------------------------- headless_excluded_tools


def test_headless_excluded_tools_depends_on_a_capable_device_for_this_user(monkeypatch):
    from orchestrator import server as srv

    # Remote, no device → ALL Mac (device) tools are excluded, not just
    # screen_capture, so a server/WhatsApp turn never offers "connect your Mac".
    no_device = srv.headless_excluded_tools()
    assert "screen_capture" in no_device and "view_image" in no_device
    assert len(no_device) > 1

    global_registry.register(USER, "m", 0, "Mac", transport="ws", capabilities=["run_shell"])
    assert srv.headless_excluded_tools() == {"screen_capture"}, "a device that cannot carry it does not count"

    global_registry.register(USER, "m", 0, "Mac", transport="ws", capabilities=["run_shell", "screen_capture"])
    assert srv.headless_excluded_tools() == set()
    assert srv.headless_excluded_tools(assume_no_device=True) == no_device, "/health has no user context"


def test_headless_excluded_tools_ignores_another_users_device():
    import uuid

    from orchestrator import server as srv

    other = uuid.uuid4()
    global_registry.register(str(other), "m", 0, "Their Mac", transport="ws", capabilities=["screen_capture"])
    # current user = owner, who has NO device → all Mac tools excluded
    owner_excl = srv.headless_excluded_tools()
    assert "screen_capture" in owner_excl and "view_image" in owner_excl
    token = user_scope.set_current_user_id(other)
    try:
        assert srv.headless_excluded_tools() == set()
    finally:
        user_scope.reset_current_user_id(token)


def test_headless_excluded_tools_never_raises_and_defaults_to_excluding(monkeypatch):
    from orchestrator import server as srv

    def boom(user_id):
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(global_registry, "list_live", boom)
    # Defaults to excluding the Mac tools (fail safe) rather than raising.
    assert "screen_capture" in srv.headless_excluded_tools()


def test_headless_excluded_tools_is_empty_on_a_mac_brain(monkeypatch):
    from orchestrator import server as srv

    monkeypatch.setenv("AANYA_HEADLESS", "0")
    assert srv.headless_excluded_tools() == set()


# ------------------------------------------------------------- local_tool_exec


def test_local_tool_exec_runs_desktop_control_and_returns_text():
    from orchestrator import local_tool_exec

    out = local_tool_exec.run_request({"name": "desktop_control", "arguments": {"action": "permission_status"}})
    assert "text" in out and "error" not in out
    assert isinstance(out["text"], str) and out["text"]


def test_local_tool_exec_refuses_server_tools_and_bad_input():
    from orchestrator import local_tool_exec

    refused = local_tool_exec.run_request({"name": "run_shell", "arguments": {"command": "echo hi"}})
    assert set(refused) == {"error"} and refused["error"].startswith("refused:")
    for bad in ({"name": "no_such_tool"}, {"name": "../server"}, {"name": "base"}, {"name": 5},
                {"name": "desktop_control", "arguments": [1]}, "nope", None):
        out = local_tool_exec.run_request(bad)
        assert set(out) == {"error"}, bad
    out = local_tool_exec.run_request({"name": "desktop_control", "arguments": {"bogus": 1}})
    assert "error" in out and "invalid arguments" in out["error"]


def test_local_tool_exec_never_runs_a_server_tool_handler(monkeypatch):
    from orchestrator import local_tool_exec

    called = []
    monkeypatch.setattr(_tool("run_shell"), "handler", lambda **kw: called.append(kw) or "RAN")
    local_tool_exec.run_request({"name": "run_shell", "arguments": {"command": "echo hi"}})
    assert called == []


def test_local_tool_exec_cli_protocol_end_to_end():
    """The exact contract the desktop app relies on: one JSON object in on
    stdin, one out on stdout, exit code 0 even for a failure, and only the named
    tool's module (not the whole registry) is imported."""
    code = (
        "import json, sys, runpy\n"
        "sys.argv = ['local_tool_exec']\n"
        "try:\n"
        "    runpy.run_module('orchestrator.local_tool_exec', run_name='__main__')\n"
        "except SystemExit as e:\n"
        "    print('\\nEXIT=%s' % (e.code,), file=sys.stderr)\n"
        "print('\\nLOADED=' + ','.join(sorted(m for m in sys.modules if m.startswith('orchestrator.tools.') "
        "and m.count('.') == 2)), file=sys.stderr)\n"
    )
    ok = subprocess.run([sys.executable, "-c", code],
                        input=json.dumps({"name": "desktop_control", "arguments": {"action": "permission_status"}}),
                        capture_output=True, text=True, timeout=120)
    assert ok.returncode == 0, ok.stderr
    assert "text" in json.loads(ok.stdout)
    loaded = set(ok.stderr.split("LOADED=")[1].strip().split(","))
    assert "orchestrator.tools.desktop_control" in loaded
    # desktop_control's own imports may pull in a couple of siblings, but the
    # ~80-tool registry (and anything that acts on the server) must not load.
    assert len(loaded) <= 6, loaded
    for heavy in ("run_shell", "terminal", "cursor_agent", "browser_mcp", "aws_integration"):
        assert f"orchestrator.tools.{heavy}" not in loaded, heavy
    assert "orchestrator.server" not in ok.stderr

    bad = subprocess.run([sys.executable, "-m", "orchestrator.local_tool_exec"],
                         input="not json", capture_output=True, text=True, timeout=60)
    assert bad.returncode == 0
    assert "error" in json.loads(bad.stdout)
    refused = subprocess.run([sys.executable, "-m", "orchestrator.local_tool_exec"],
                             input=json.dumps({"name": "run_shell", "arguments": {"command": "echo hi"}}),
                             capture_output=True, text=True, timeout=60)
    assert refused.returncode == 0 and json.loads(refused.stdout)["error"].startswith("refused:")


def test_a_capable_device_is_preferred_over_a_less_capable_one(monkeypatch):
    """Two links live at once (an older app build + a newer one): the tool goes
    to the device that advertises it, not whichever connected first."""
    from orchestrator.device_registry import DeviceInfo

    old = DeviceInfo(device_id="old-app", bridge_port=1, name="OldMac", user_id=USER)
    old.capabilities = ("run_shell", "terminal", "mac_notification")
    new = DeviceInfo(device_id="new-app", bridge_port=2, name="NewMac", user_id=USER)
    new.capabilities = ("run_shell", "screen_capture", "family:browser")

    tool = tool_registry._REGISTRY["screen_capture"]
    monkeypatch.setattr(global_registry, "list_live", lambda *a, **k: [old, new])
    route = device_routing.plan_route(tool, arguments={})
    assert route.mode == "device"
    assert route.device.device_id == "new-app"

    # Nothing can carry it -> still a loud refusal, never a server run.
    monkeypatch.setattr(global_registry, "list_live", lambda *a, **k: [old])
    refused = device_routing.plan_route(tool, arguments={})
    assert refused.mode == "refuse"
    assert "Nothing was run on the server" in refused.message

    # An explicit device name still wins, even when it cannot carry the tool:
    # the caller asked for THAT Mac, so refusing (not silently switching) is
    # the honest answer.
    monkeypatch.setattr(global_registry, "list_live", lambda *a, **k: [old, new])
    asked = device_routing.plan_route(tool, arguments={"device": "OldMac"})
    assert asked.mode == "refuse"
