"""The Playwright-MCP browser mount (orchestrator/tools/browser_mcp.py).

Hermetic: the MCP server and the browser are both replaced. What is under
test is the mount's own logic — registration from the checked-in schema cache,
preflight behaviour, result truncation, error shaping, and platform gating —
not Playwright itself.
"""

from __future__ import annotations

import json
import sys

import pytest

from orchestrator import mcp_client
from orchestrator.tools import browser_mcp, registry


class _FakeServer:
    def __init__(self, text="ok", is_error=False, raise_exc=None):
        self.text, self.is_error, self.raise_exc = text, is_error, raise_exc
        self.calls = []

    def call(self, name, arguments=None, timeout=None):
        self.calls.append((name, arguments or {}))
        if self.raise_exc:
            raise self.raise_exc
        return mcp_client.CallOutcome(text=self.text, is_error=self.is_error)


@pytest.fixture
def reachable(monkeypatch):
    monkeypatch.setattr(browser_mcp, "ensure_browser_reachable", lambda wait=15.0: None)


@pytest.fixture
def fake_server(monkeypatch):
    fake = _FakeServer()
    monkeypatch.setattr(browser_mcp, "_server", lambda: fake)
    return fake


# ---------------------------------------------------------------- cache/mount

def test_schema_cache_is_present_and_well_formed():
    data = json.loads(browser_mcp.CACHE_PATH.read_text())
    assert data["server"]["package"] == browser_mcp.PACKAGE
    assert data["server"]["version"] == browser_mcp.PINNED_VERSION
    names = {t["name"] for t in data["tools"]}
    for essential in ("browser_snapshot", "browser_click", "browser_type",
                      "browser_fill_form", "browser_navigate", "browser_wait_for",
                      "browser_find", "browser_take_screenshot", "browser_tabs"):
        assert essential in names, f"cache is missing {essential}"


def test_unsafe_code_execution_tool_is_never_mounted():
    mounted = browser_mcp.mount()
    assert "browser_run_code_unsafe" not in mounted
    assert "browser_run_code_unsafe" not in registry.registered_names()


def test_every_browser_tool_is_serialized_not_parallel():
    """They all drive ONE shared tab; concurrent calls would race each other."""
    for name in browser_mcp.mount():
        assert registry.parallel_safe(name) is False, name


def test_mounted_tools_carry_the_snapshot_first_steering():
    browser_mcp.mount()
    schemas = {s["name"]: s for s in registry.all_schemas()}
    assert "CALL THIS FIRST" in schemas["browser_snapshot"]["description"]
    assert "browser_snapshot" in schemas["browser_click"]["description"]
    assert "browser_fill_form" in schemas["browser_type"]["description"]
    # Parameters come straight from Playwright's schema — the model is told
    # the real names, so registry validation can reject guessed ones.
    assert "target" in schemas["browser_click"]["parameters"]["properties"]
    assert "fields" in schemas["browser_fill_form"]["parameters"]["properties"]


# ---------------------------------------------------------------- handlers

def test_handler_forwards_arguments_and_returns_text(reachable, fake_server):
    browser_mcp.mount()
    fake_server.text = "- button \"Sign in\" [ref=e3]"
    out = registry.execute("browser_snapshot", {"depth": 2})
    assert out == "- button \"Sign in\" [ref=e3]"
    assert fake_server.calls == [("browser_snapshot", {"depth": 2})]


def test_registry_rejects_guessed_parameters_before_reaching_the_server(reachable, fake_server):
    """The exact failure from the old tool's transcript: `expect=` passed to a
    browser wait. Now it is refused with the real parameter list and the
    server is never even asked."""
    browser_mcp.mount()
    out = registry.execute("browser_wait_for", {"expect": "done"})
    assert out.startswith("error:")
    assert "unknown parameter(s): expect" in out
    assert "text" in out and "textGone" in out
    assert fake_server.calls == []


def test_huge_snapshot_is_truncated_with_guidance(reachable, fake_server):
    browser_mcp.mount()
    fake_server.text = "x" * (browser_mcp._MAX_RESULT_CHARS + 5000)
    out = registry.execute("browser_snapshot", {})
    assert len(out) < browser_mcp._MAX_RESULT_CHARS + 400
    assert "truncated" in out and "browser_find" in out


def test_server_error_outcome_is_passed_through_as_error_text(reachable, fake_server):
    browser_mcp.mount()
    fake_server.text = "error: Timeout 30000ms exceeded"
    fake_server.is_error = True
    out = registry.execute("browser_click", {"target": "e9"})
    assert out.startswith("error:")
    assert "Timeout" in out


def test_unstartable_server_becomes_a_clear_tool_error(reachable, monkeypatch):
    browser_mcp.mount()
    monkeypatch.setattr(
        browser_mcp, "_server",
        lambda: _FakeServer(raise_exc=mcp_client.MCPServerError("npx not found")),
    )
    out = registry.execute("browser_navigate", {"url": "https://example.com"})
    assert out.startswith("error: browser automation unavailable")
    assert "npx not found" in out


def test_unreachable_browser_short_circuits_before_calling_the_server(fake_server, monkeypatch):
    browser_mcp.mount()
    monkeypatch.setattr(browser_mcp, "ensure_browser_reachable", lambda wait=15.0: "error: browser not reachable")
    out = registry.execute("browser_snapshot", {})
    assert out == "error: browser not reachable"
    assert fake_server.calls == []


# ---------------------------------------------------------------- preflight

def test_preflight_is_silent_when_cdp_answers(monkeypatch):
    monkeypatch.setattr(browser_mcp, "cdp_alive", lambda timeout=1.5: True)
    assert browser_mcp.ensure_browser_reachable() is None


def test_preflight_launches_our_own_instance_when_nothing_is_listening(monkeypatch):
    """The automation browser is aanya's OWN instance on its own profile, so
    launching it is always safe — it never needs the user's browser touched."""
    monkeypatch.setattr(browser_mcp.sys, "platform", "darwin")
    launched, killed = [], []
    monkeypatch.setattr(browser_mcp, "launch_instance", lambda: launched.append(1))
    monkeypatch.setattr(browser_mcp, "kill_instance", lambda: killed.append(1))
    alive = iter([False, False, True])
    monkeypatch.setattr(browser_mcp, "cdp_alive", lambda timeout=1.5: next(alive, True))
    monkeypatch.setattr(browser_mcp, "instance_running", lambda: False)
    assert browser_mcp.ensure_browser_reachable(wait=3) is None
    assert launched == [1] and not killed


def test_preflight_does_not_relaunch_an_instance_that_is_already_up(monkeypatch):
    """If our instance is running but the port hasn't answered yet (still
    starting), wait for it — don't stack a second instance on the same
    profile, which Chrome refuses anyway."""
    monkeypatch.setattr(browser_mcp.sys, "platform", "darwin")
    launched = []
    monkeypatch.setattr(browser_mcp, "launch_instance", lambda: launched.append(1))
    monkeypatch.setattr(browser_mcp, "instance_running", lambda: True)
    alive = iter([False, False, True])
    monkeypatch.setattr(browser_mcp, "cdp_alive", lambda timeout=1.5: next(alive, True))
    assert browser_mcp.ensure_browser_reachable(wait=3) is None
    assert launched == []

    # ...and if it never answers, the message points at browser_connect(relaunch).
    monkeypatch.setattr(browser_mcp, "cdp_alive", lambda timeout=1.5: False)
    msg = browser_mcp.ensure_browser_reachable(wait=0.1)
    assert msg.startswith("error:") and "relaunch=true" in msg


def test_browser_connect_relaunch_kills_only_our_instance_then_launches(monkeypatch):
    order = []
    monkeypatch.setattr(browser_mcp, "kill_instance", lambda: order.append("kill"))
    monkeypatch.setattr(browser_mcp, "launch_instance", lambda: order.append("launch"))
    alive = iter([False, True])
    monkeypatch.setattr(browser_mcp, "cdp_alive", lambda timeout=1.5: next(alive, True))
    out = browser_mcp._connect(relaunch=True)
    assert out.startswith("connected")
    assert order == ["kill", "launch"]


def test_instance_identity_is_the_profile_dir_not_the_app_name():
    """kill/pgrep must key on our profile dir so the user's own copy of the
    same browser (different profile) is never matched."""
    import inspect
    assert "--user-data-dir=" in inspect.getsource(browser_mcp.instance_running)
    assert "--user-data-dir=" in inspect.getsource(browser_mcp.kill_instance)
    src = inspect.getsource(browser_mcp.launch_instance)
    assert "-na" in src and "--remote-debugging-port=" in src and "--user-data-dir=" in src


# ---------------------------------------------------------------- gating

def test_enabled_defaults_to_macos_only_and_honours_the_override(monkeypatch):
    monkeypatch.delenv("AANYA_BROWSER", raising=False)
    monkeypatch.setattr(browser_mcp.sys, "platform", "linux")
    assert browser_mcp.enabled() is False
    monkeypatch.setattr(browser_mcp.sys, "platform", "darwin")
    assert browser_mcp.enabled() is True
    monkeypatch.setenv("AANYA_BROWSER", "0")
    assert browser_mcp.enabled() is False
    monkeypatch.setattr(browser_mcp.sys, "platform", "linux")
    monkeypatch.setenv("AANYA_BROWSER", "1")
    assert browser_mcp.enabled() is True


def test_the_old_extension_tool_is_gone():
    """browse_chrome was retired in favour of this mount; it must not creep
    back into the registry from a stale file."""
    assert "browse_chrome" not in registry.registered_names()
    assert sys.modules.get("orchestrator.tools.browse_chrome") is None


# ---------------------------------------------------------------- family + hints

def test_every_browser_tool_declares_the_browser_family():
    """They are used together, so tool disclosure must unlock them together —
    see Tool.family. Includes the hand-written browser_connect."""
    from orchestrator.tools import registry
    browser_mcp.mount()
    fams = registry.families()
    for name in registry.registered_names():
        if name.startswith("browser_"):
            assert fams.get(name) == "browser", name


def test_description_hints_name_the_real_parameters():
    """The hint rides in the description, which the model sees even when the
    parameter schema is stripped — so it must state the tool's REAL parameter
    names. The old browser_wait_for hint said 'or seconds'; the parameter is
    `time`, and `seconds`/`timeout`/`timeout_seconds` were all guessed live."""
    data = json.loads(browser_mcp.CACHE_PATH.read_text())
    props = {t["name"]: set(t["inputSchema"].get("properties", {})) for t in data["tools"]}
    expected = {
        "browser_wait_for": ["time", "text", "textGone"],
        "browser_select_option": ["values"],
        "browser_type": ["text"],
        "browser_find": ["text", "regex"],
        "browser_evaluate": ["function"],
        "browser_file_upload": ["paths"],
    }
    for name, params in expected.items():
        hint = browser_mcp._DESCRIPTION_HINTS[name]
        for p in params:
            assert p in props[name], (name, p)
            assert f"`{p}`" in hint, (name, p)
    # ...and the names the model guessed live are genuinely not parameters.
    for name, wrong in [("browser_wait_for", "seconds"), ("browser_select_option", "value"),
                        ("browser_find", "query"), ("browser_evaluate", "expression"),
                        ("browser_type", "value"), ("browser_file_upload", "target")]:
        assert wrong not in props[name], (name, wrong)


def test_extension_args_force_loads_existing_dirs(tmp_path, monkeypatch):
    """AANYA_BROWSER_EXTENSIONS force-loads unpacked extensions (e.g. a site's
    Run/Notes widget that only exists as an extension) so an automation launch
    can't silently drop them."""
    from orchestrator.tools import browser_mcp

    ext = tmp_path / "margin-notes"
    ext.mkdir()
    monkeypatch.setenv("AANYA_BROWSER_EXTENSIONS", f"{ext},{tmp_path / 'gone'}")
    args = browser_mcp._extension_args()
    assert args == [f"--load-extension={ext}"]  # only the existing dir

    monkeypatch.delenv("AANYA_BROWSER_EXTENSIONS", raising=False)
    assert browser_mcp._extension_args() == []
