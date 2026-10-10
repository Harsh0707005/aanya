"""Composio link: per-user isolation, tool mounting, policy and env handling.
Hermetic — no Composio network calls."""
import types

from orchestrator import composio_link, credentials, user_scope
from orchestrator.tools import composio_tools, policy, registry

SLUGS = {"COMPOSIO_SEARCH_TOOLS", "COMPOSIO_GET_TOOL_SCHEMAS", "COMPOSIO_MANAGE_CONNECTIONS",
         "COMPOSIO_MULTI_EXECUTE_TOOL", "COMPOSIO_REMOTE_BASH_TOOL", "COMPOSIO_REMOTE_WORKBENCH"}


def test_all_meta_tools_are_registered_as_one_family():
    names = {composio_tools.tool_name(s) for s in SLUGS}
    assert names <= set(registry.registered_names())
    for n in names:
        t = registry._REGISTRY[n]
        assert t.family == "composio"
        assert t.parameters.get("type") == "object"
        assert policy.classify(t) == policy.CREDENTIALED


def test_only_lookups_run_in_parallel():
    assert registry._REGISTRY["composio_search_tools"].parallel_safe
    assert not registry._REGISTRY["composio_multi_execute_tool"].parallel_safe
    assert not registry._REGISTRY["composio_manage_connections"].parallel_safe


def test_each_aanya_user_is_a_separate_composio_user():
    assert composio_link.composio_user_id(user_scope.OWNER_USER_ID) == "aanya-owner"
    a = composio_link.composio_user_id("11111111-1111-1111-1111-111111111111")
    b = composio_link.composio_user_id("22222222-2222-2222-2222-222222222222")
    assert a != b and a.startswith("aanya-") and "owner" not in a


def test_the_api_key_is_a_platform_name():
    assert credentials.is_platform("COMPOSIO_API_KEY")


def test_unconfigured_returns_a_clear_error(monkeypatch):
    monkeypatch.delenv("COMPOSIO_API_KEY", raising=False)
    out = registry.execute("composio_search_tools", {"queries": [{"use_case": "x"}]})
    assert out.startswith("error:") and "not configured" in out


def test_calls_run_as_the_current_user_and_render(monkeypatch):
    monkeypatch.setenv("COMPOSIO_API_KEY", "test")
    seen = {}

    class _Session:
        def __init__(self, uid):
            self.uid = uid

        def execute(self, slug, arguments=None):
            seen.update(uid=self.uid, slug=slug, args=arguments)
            return types.SimpleNamespace(data={"ok": True}, error=None)

    monkeypatch.setattr(composio_link, "client", lambda: types.SimpleNamespace(
        sessions=types.SimpleNamespace(create=lambda user_id: _Session(user_id))))
    composio_link.reset_cache()
    uid = "33333333-3333-3333-3333-333333333333"
    with user_scope.acting_as(uid):
        out = registry.execute("composio_manage_connections", {"toolkits": ["slack"]})
    assert out == '{"ok": true}'
    assert seen == {"uid": f"aanya-{uid}", "slug": "COMPOSIO_MANAGE_CONNECTIONS", "args": {"toolkits": ["slack"]}}
    composio_link.reset_cache()


def test_errors_and_large_results():
    assert composio_tools._render({"data": None, "error": "boom"}) == "error: boom"
    big = composio_tools._render({"data": "x" * 50_000, "error": None})
    assert len(big) < 31_000 and "truncated" in big
