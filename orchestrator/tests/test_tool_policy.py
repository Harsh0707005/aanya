"""Shared-server tool policy: dev/owner unchanged; production non-owner is
default-deny for anything acting on the server itself."""
import uuid

import pytest

from orchestrator import deployment, user_scope
from orchestrator.tools import load_tools, policy, registry

OTHER = uuid.uuid4()


@pytest.fixture(autouse=True)
def _tools():
    load_tools()


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")


def _as(user):
    return user_scope.acting_as(user)


def test_dev_allows_everything_for_everyone(monkeypatch):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    with _as(OTHER):
        assert not policy.enforced()
        for t in registry._REGISTRY.values():
            assert policy.refusal(t, {}) is None
        assert policy.hidden_tools(list(registry._REGISTRY.values())) == set()


def test_owner_is_unrestricted_in_production(prod):
    with _as(user_scope.OWNER_USER_ID):
        assert not policy.enforced()
        assert policy.hidden_tools(list(registry._REGISTRY.values())) == set()
        assert policy.refusal(registry._REGISTRY["read_file"], {}) is None


def test_non_owner_cannot_run_server_filesystem_or_code_tools(prod):
    with _as(OTHER):
        # These act on the SERVER itself — owner-only. (read_file / send_file and
        # the coding agents are NOT here: they are confined to the caller's own
        # workspace folder instead — see the tests below.)
        for name in ("create_tool", "manage_watchers", "meetings", "word_count_file"):
            msg = policy.refusal(registry._REGISTRY[name], {})
            assert msg and msg.startswith("error:") and "Nothing was run" in msg, name
        out = registry.execute("create_tool", {"name": "x", "description": "y", "specification": "z",
                                               "example_requests": ["q"]})
        assert out.startswith("error:") and "shared aanya server" in out


def test_non_owner_file_tools_are_confined_to_their_workspace(prod, tmp_path, monkeypatch):
    """read_file / send_file are allowed for everyone but a non-owner's path
    must lie inside THEIR workspace: /etc/hosts (or the server's .env) is
    refused with a message naming where their files live; a file inside the
    workspace reads fine."""
    from orchestrator import credentials, user_workspace

    monkeypatch.setattr(credentials, "_aanya_root", lambda: tmp_path)
    with _as(OTHER):
        assert policy.classify(registry._REGISTRY["read_file"]) == policy.PLATFORM
        assert policy.refusal(registry._REGISTRY["read_file"], {}) is None
        out = registry.execute("read_file", {"path": "/etc/hosts"})
        assert out.startswith("error:") and "outside your workspace" in out
        out = registry.execute("read_file", {"path": "/opt/aanya/.env"})
        assert out.startswith("error:") and "outside your workspace" in out
        ws = user_workspace.root()
        assert ws == tmp_path / "users" / str(OTHER) / "workspace"
        (ws / "out" / "note.txt").write_text("hello from the workspace")
        assert registry.execute("read_file", {"path": "out/note.txt"}) == "hello from the workspace"
        assert registry.execute("read_file", {"path": str(ws / "out" / "note.txt")}) == "hello from the workspace"


def test_coding_agents_run_on_the_server_in_the_users_workspace(prod, monkeypatch, tmp_path):
    """cursor_agent/claude_code are PLATFORM: they run on the server for any
    user (not routed to their Mac, not owner-only, not hidden), inside that
    user's workspace and sandbox. With no sandbox available the call fails
    closed for a non-owner — nothing runs unconfined."""
    from orchestrator import agent_sandbox, credentials, device_routing

    monkeypatch.setattr(credentials, "_aanya_root", lambda: tmp_path)
    monkeypatch.setattr(device_routing, "brain_is_remote", lambda: True)
    monkeypatch.setattr(agent_sandbox, "available", lambda: False)
    with _as(OTHER):
        for name in ("cursor_agent", "claude_code"):
            tool = registry._REGISTRY[name]
            assert tool.runs_on == "server", name
            assert policy.classify(tool) == policy.PLATFORM, name
            assert policy.refusal(tool, {}) is None, name
            assert name not in policy.hidden_tools([tool]), name
            # a server tool is never routed to a device
            route = device_routing.plan_route(tool, user_id=OTHER)
            assert route.mode == "local", name
            out = registry.execute(name, {"prompt": "make a site"})
            assert out.startswith("error:") and "sandbox" in out and "install" in out, out


def test_non_owner_tool_list_hides_owner_only_tools(prod):
    with _as(OTHER):
        hidden = policy.hidden_tools(list(registry._REGISTRY.values()))
    assert "create_tool" in hidden
    # confined, not hidden: a non-owner reads and sends files inside their workspace
    assert "read_file" not in hidden and "send_file" not in hidden
    assert "cursor_agent" not in hidden and "claude_code" not in hidden
    # coding agents are device tools now — offered, not hidden.
    assert "cursor_agent" not in hidden and "claude_code" not in hidden
    assert "web_search" not in hidden and "remember" not in hidden and "run_shell" not in hidden


def test_default_deny_for_unknown_and_runtime_created_tools(prod):
    from orchestrator.tools.base import Tool

    t = Tool(name="brand_new_generated_tool", description="x", parameters={"type": "object", "properties": {}},
             handler=lambda: "ran")
    registry.register(t)
    try:
        with _as(OTHER):
            assert policy.classify(t) == policy.OWNER_ONLY
            assert registry.execute("brand_new_generated_tool", {}).startswith("error:")
        with _as(user_scope.OWNER_USER_ID):
            assert registry.execute("brand_new_generated_tool", {}) == "ran"
    finally:
        registry._REGISTRY.pop("brand_new_generated_tool", None)


def test_either_tools_never_fall_back_to_the_server_for_non_owner(prod, monkeypatch):
    from orchestrator import device_routing

    monkeypatch.setattr(device_routing, "brain_is_remote", lambda: True)
    shell = registry._REGISTRY["run_shell"]
    with _as(OTHER):
        route = device_routing.plan_route(shell, user_id=OTHER)
        assert route.mode == "refuse" and "no device is connected" in route.message
        forced = device_routing.plan_route(shell, where="server", user_id=OTHER)
        assert forced.mode == "refuse"
    with _as(user_scope.OWNER_USER_ID):
        assert device_routing.plan_route(shell, user_id=user_scope.OWNER_USER_ID).mode == "local"


def test_every_registered_tool_has_a_class_and_new_ones_default_deny(prod):
    classes = policy.describe_all(registry._REGISTRY.values())
    assert set(classes.values()) <= {policy.PLATFORM, policy.CREDENTIALED, policy.DEVICE, policy.OWNER_ONLY}
    # every platform/credentialed name listed actually exists (a typo here would silently deny a real tool)
    listed = policy._PLATFORM | policy._CREDENTIALED | policy._OWNER_ONLY
    missing = sorted(n for n in listed if n not in registry._REGISTRY)
    assert not missing, f"classified but not registered: {missing}"


def test_wait_for_checks_run_on_the_device_for_non_owner(prod, monkeypatch):
    from orchestrator.tools import wait_for

    calls = []

    def fake_execute(name, args, cancel_event=None):
        calls.append((name, args))
        return "exit_code=0\nstdout:\nREADY"

    monkeypatch.setattr(registry, "execute", fake_execute)
    with _as(OTHER):
        out = wait_for._wait_for("echo READY", expect="READY", timeout_seconds=5, interval_seconds=1)
    assert "condition met" in out
    assert calls and calls[0][0] == "run_shell"


def test_production_brain_is_remote_even_on_a_mac(prod, monkeypatch):
    """A Mac mini serving many users is still not any one user's machine; the
    mode, not the host OS, decides, so a non-owner shell can never run on it."""
    from orchestrator import device_routing

    monkeypatch.delenv("AANYA_HEADLESS", raising=False)
    monkeypatch.setattr("sys.platform", "darwin")
    assert device_routing.brain_is_remote() is True
    monkeypatch.setenv("AANYA_HEADLESS", "0")  # an explicit operator override still wins
    assert device_routing.brain_is_remote() is False


def test_non_owner_shell_is_refused_without_a_device_even_on_darwin(prod, monkeypatch):
    monkeypatch.delenv("AANYA_HEADLESS", raising=False)
    monkeypatch.setattr("sys.platform", "darwin")
    with _as(OTHER):
        out = registry.execute("run_shell", {"command": "echo SHOULD_NOT_RUN"})
    assert out.startswith("error:") and "SHOULD_NOT_RUN" not in out.replace("echo SHOULD_NOT_RUN", "")
