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


# ----------------------------------------------------- Connectors tab apps API
def _fake_composio(monkeypatch, accounts=(), toolkits=(), api_key_only=(), unavailable=()):
    """A stand-in Composio client recording what the API asked for. The catalog
    is ``toolkits`` in popularity order. Apps in ``api_key_only`` connect with a
    key typed on Composio's page; apps in ``unavailable`` only sign in through
    an OAuth app the operator would have to register, so they are hidden."""
    calls = {"authorize": [], "deleted": [], "catalog": 0}

    def kit(t):
        managed = [] if t in api_key_only or t in unavailable or t == "composio" else ["OAUTH2"]
        schemes = ["API_KEY"] if t in api_key_only else (["NO_AUTH"] if t == "composio" else ["OAUTH2"])
        return types.SimpleNamespace(
            slug=t, name=t.title(), no_auth=(t == "composio"), composio_managed_auth_schemes=managed,
            auth_schemes=schemes, auth_guide_url=f"https://docs.example/{t}" if t in api_key_only else None,
            meta=types.SimpleNamespace(logo=f"https://logos.example/{t}", description=f"{t} app",
                                       categories=[types.SimpleNamespace(name="email")]))

    items = [kit(t) for t in toolkits]

    def toolkits_list(**kw):
        calls["catalog"] += 1
        return types.SimpleNamespace(items=items, next_cursor=None)

    class _Session:
        def authorize(self, slug):
            calls["authorize"].append(slug)
            return types.SimpleNamespace(redirect_url=f"https://connect.example/{slug}")

    accs = [types.SimpleNamespace(id=f"ca_{t}", toolkit=types.SimpleNamespace(slug=t), status=s) for t, s in accounts]
    fake = types.SimpleNamespace(
        sessions=types.SimpleNamespace(create=lambda user_id: _Session()),
        toolkits=types.SimpleNamespace(list=toolkits_list),
        connected_accounts=types.SimpleNamespace(
            list=lambda **kw: types.SimpleNamespace(items=[a for a in accs if not kw.get("toolkit_slugs")
                                                           or a.toolkit.slug in kw["toolkit_slugs"]]),
            delete=lambda cid: calls["deleted"].append(cid),
        ),
    )
    monkeypatch.setenv("COMPOSIO_API_KEY", "test")
    monkeypatch.setattr(composio_link, "client", lambda: fake)
    composio_link.reset_cache()
    composio_link._catalog_cache.update(at=0.0, items=[])
    return calls


def test_every_connectable_app_is_listed_connected_first_and_paged(monkeypatch):
    calls = _fake_composio(monkeypatch, accounts=[("linear", "ACTIVE"), ("slack", "EXPIRED")],
                           toolkits=("gmail", "composio", "openai", "twitter", "github", "slack", "notion", "linear"),
                           api_key_only=("openai",), unavailable=("twitter",))
    seen, cursor, first = [], None, None
    while True:
        out = composio_link.list_apps(cursor=cursor, limit=2)
        first = first or out
        seen += [a["slug"] for a in out["apps"]]
        cursor = out["next_cursor"]
        if not cursor:
            break
    # API-key apps are listed too; Composio itself and operator-setup-only apps are not.
    assert seen == ["linear", "slack", "gmail", "openai", "github", "notion"]
    assert first["total"] == 6
    status = {a["slug"]: a["status"] for a in first["apps"]}
    assert status == {"linear": "connected", "slack": "expired"}
    assert first["apps"][0]["category"] == "email" and first["apps"][0]["logo"].startswith("https://")
    assert calls["catalog"] == 1                                       # the catalog is fetched once, then cached
    composio_link._catalog_cache.update(at=0.0, items=[])


def test_api_key_apps_say_so_and_kind_filters(monkeypatch):
    _fake_composio(monkeypatch, accounts=[("gmail", "ACTIVE")], toolkits=("gmail", "openai", "github"),
                   api_key_only=("openai",))
    key = composio_link.list_apps(kind="api_key")
    assert [a["slug"] for a in key["apps"]] == ["openai"]              # the user's sign-in app is not mixed in
    app = key["apps"][0]
    assert app["connect"] == "api_key" and "API key from Openai" in app["connect_hint"]
    assert app["key_help_url"] == "https://docs.example/openai"
    sign = composio_link.list_apps(kind="sign_in")
    assert [a["slug"] for a in sign["apps"]] == ["gmail", "github"]
    assert all(a["connect"] == "sign_in" and a["connect_hint"] is None for a in sign["apps"])
    composio_link._catalog_cache.update(at=0.0, items=[])


def test_apps_search_and_unconfigured(monkeypatch):
    _fake_composio(monkeypatch, toolkits=("gmail", "outlook", "github", "mailchimp"), api_key_only=("mailchimp",))
    out = composio_link.list_apps(search="mail")
    assert [a["slug"] for a in out["apps"]] == ["gmail", "mailchimp"] and out["next_cursor"] is None
    monkeypatch.delenv("COMPOSIO_API_KEY")
    assert composio_link.list_apps() == {"configured": False, "apps": [], "next_cursor": None}
    composio_link._catalog_cache.update(at=0.0, items=[])


def test_connect_and_disconnect(monkeypatch):
    calls = _fake_composio(monkeypatch, accounts=[("gmail", "ACTIVE"), ("slack", "ACTIVE")], toolkits=("gmail",))
    assert composio_link.app("gmail")["status"] == "connected"
    assert composio_link.connect("Gmail") == {"slug": "gmail", "redirect_url": "https://connect.example/gmail"}
    assert composio_link.disconnect("gmail") == {"slug": "gmail", "removed": 1}
    assert calls["deleted"] == ["ca_gmail"]                      # slack left alone
    composio_link.reset_cache()


def test_apps_routes_need_auth_and_answer(monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("AANYA_API_TOKEN", "unit-test-token")
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    _fake_composio(monkeypatch, toolkits=("gmail",))
    api = TestClient(srv.app)
    hdr = {"Authorization": "Bearer unit-test-token"}
    assert api.get("/connectors/apps").status_code == 401
    assert api.get("/connectors/apps", headers=hdr).json()["configured"] is True
    assert api.get("/connectors/apps?kind=nope", headers=hdr).status_code == 400
    assert api.get("/connectors/apps/gmail", headers=hdr).json()["status"] == "disconnected"
    assert api.get("/connectors/apps/nope", headers=hdr).status_code == 404
    r = api.post("/connectors/apps/gmail/connect", headers=hdr, json={})
    assert r.status_code == 200 and r.json()["redirect_url"].startswith("https://")
    monkeypatch.delenv("COMPOSIO_API_KEY")
    assert api.post("/connectors/apps/gmail/connect", headers=hdr, json={}).status_code == 503
    composio_link.reset_cache()
