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
        sessions=types.SimpleNamespace(create=lambda user_id, **kw: _Session(user_id))))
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

    # accounts: (toolkit, status) or (toolkit, status, alias); each belongs to "user" (default: the caller).
    accs = []
    for n, row in enumerate(accounts):
        t, st = row[0], row[1]
        alias = row[2] if len(row) > 2 else None
        owner = row[3] if len(row) > 3 else None
        accs.append(types.SimpleNamespace(id=f"ca_{t}_{n}", toolkit=types.SimpleNamespace(slug=t), status=st,
                                          alias=alias, owner=owner))

    class _Session:
        def __init__(self, user_id):
            self.user_id = user_id

        def authorize(self, slug, alias=None):
            calls["authorize"].append((slug, alias, self.user_id))
            accs.append(types.SimpleNamespace(id=f"ca_new_{len(accs)}", toolkit=types.SimpleNamespace(slug=slug),
                                              status="INITIATED", alias=alias, owner=self.user_id))
            return types.SimpleNamespace(redirect_url=f"https://connect.example/{slug}", id=accs[-1].id)

    def _list(**kw):
        users = kw.get("user_ids") or []
        mine = [a for a in accs if a.owner is None or a.owner in users]
        return types.SimpleNamespace(items=[a for a in mine if not kw.get("toolkit_slugs")
                                            or a.toolkit.slug in kw["toolkit_slugs"]])

    def _delete(cid):
        calls["deleted"].append(cid)
        accs[:] = [a for a in accs if a.id != cid]

    def _update(cid, alias=None):
        calls.setdefault("renamed", []).append((cid, alias))
        for a in accs:
            if a.id == cid:
                a.alias = alias

    fake = types.SimpleNamespace(
        sessions=types.SimpleNamespace(create=lambda user_id, **kw: (calls.setdefault("session_kw", []).append(kw),
                                                                     _Session(user_id))[1]),
        toolkits=types.SimpleNamespace(list=toolkits_list),
        connected_accounts=types.SimpleNamespace(list=_list, delete=_delete, update=_update),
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
    out = composio_link.connect("Gmail")
    assert out["redirect_url"] == "https://connect.example/gmail" and out["name"] == "Account 2"
    assert composio_link.disconnect("gmail")["removed"] == 2       # both gmail accounts, slack left alone
    assert composio_link._account_states() == {"slack": "connected"}
    composio_link.reset_cache()


def test_sessions_allow_several_accounts_and_require_choosing_one():
    assert composio_link.MULTI_ACCOUNT["enable"] is True
    assert composio_link.MULTI_ACCOUNT["require_explicit_selection"] is True


def test_named_accounts_listed_connected_renamed_and_removed_one_at_a_time(monkeypatch):
    calls = _fake_composio(monkeypatch, accounts=[("gmail", "ACTIVE", "Work"), ("gmail", "EXPIRED", "Personal")],
                           toolkits=("gmail", "slack"))
    gmail = composio_link.app("gmail")
    assert [(a["name"], a["status"]) for a in gmail["accounts"]] == [("Work", "connected"), ("Personal", "expired")]
    assert gmail["status"] == "connected"                                   # the best of its accounts
    # A third account under the person's own name.
    out = composio_link.connect("gmail", name="  Side   project ")
    assert out["name"] == "Side project" and calls["authorize"][-1][:2] == ("gmail", "Side project")
    # A name already connected is refused; an expired one is started again under the same name.
    try:
        composio_link.connect("gmail", name="work")
        raise AssertionError("duplicate name accepted")
    except composio_link.AppsError as exc:
        assert exc.status == 409
    personal = next(a for a in gmail["accounts"] if a["name"] == "Personal")
    again = composio_link.connect("gmail", account_id=personal["id"])
    assert again["name"] == "Personal" and personal["id"] in calls["deleted"]
    # Rename and remove one account; the other stays.
    work = next(a for a in gmail["accounts"] if a["name"] == "Work")
    assert composio_link.rename("gmail", work["id"], "Office")["name"] == "Office"
    assert composio_link.disconnect("gmail", account_id=work["id"])["removed"] == 1
    names = [a["name"] for a in composio_link.app("gmail")["accounts"]]
    assert "Office" not in names and "Side project" in names and "Personal" in names
    # Bad names never reach Composio.
    for bad in ("", "x" * 41, "<script>"):
        try:
            composio_link.connect("gmail", name=bad or None) if bad else composio_link.rename("gmail", names and composio_link.app("gmail")["accounts"][0]["id"], bad)
            raise AssertionError(f"bad name accepted: {bad!r}")
        except composio_link.AppsError as exc:
            assert exc.status == 400 or (bad == "" and exc.status == 400)
    composio_link.reset_cache()


def test_another_users_account_can_never_be_touched(monkeypatch):
    _fake_composio(monkeypatch, accounts=[("gmail", "ACTIVE", "Theirs", "aanya-someone-else")], toolkits=("gmail",))
    assert composio_link.app("gmail")["accounts"] == []                     # not listed for the caller
    for fn in (lambda: composio_link.disconnect("gmail", account_id="ca_gmail_0"),
               lambda: composio_link.rename("gmail", "ca_gmail_0", "Mine"),
               lambda: composio_link.connect("gmail", account_id="ca_gmail_0")):
        try:
            fn()
            raise AssertionError("acted on another user's account")
        except composio_link.AppsError as exc:
            assert exc.status == 404
    composio_link.reset_cache()


def test_app_accounts_tool(monkeypatch):
    _fake_composio(monkeypatch, accounts=[("gmail", "ACTIVE", "Work")], toolkits=("gmail",))
    import json as _json
    listed = _json.loads(registry.execute("app_accounts", {"action": "list"}))
    assert listed == {"gmail": [{"name": "Work", "status": "connected"}]}
    out = _json.loads(registry.execute("app_accounts", {"action": "connect", "app": "gmail", "name": "Personal"}))
    assert out["name"] == "Personal" and out["link"].startswith("https://")
    assert "renamed" in registry.execute("app_accounts", {"action": "rename", "app": "gmail", "account": "work", "name": "Office"})
    assert "disconnected" in registry.execute("app_accounts", {"action": "disconnect", "app": "gmail", "account": "Office"})
    assert registry.execute("app_accounts", {"action": "rename", "app": "gmail", "account": "nope", "name": "x"}).startswith("error:")
    assert policy.classify(registry._REGISTRY["app_accounts"]) == policy.CREDENTIALED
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
    r = api.post("/connectors/apps/gmail/connect", headers=hdr, json={"name": "Work"})
    assert r.status_code == 200 and r.json()["redirect_url"].startswith("https://") and r.json()["name"] == "Work"
    acct = api.get("/connectors/apps/gmail", headers=hdr).json()["accounts"][0]
    assert acct["name"] == "Work"
    assert api.post(f"/connectors/apps/gmail/accounts/{acct['id']}/rename", headers=hdr, json={"name": "Office"}).json()["name"] == "Office"
    assert api.post("/connectors/apps/gmail/connect", headers=hdr, json={"name": 5}).status_code == 400
    assert api.post("/connectors/apps/gmail/connect", headers=hdr, content=b"[1]").status_code == 400
    assert api.post("/connectors/apps/gmail/disconnect", headers=hdr, json={"account_id": acct["id"]}).json()["removed"] == 1
    monkeypatch.delenv("COMPOSIO_API_KEY")
    assert api.post("/connectors/apps/gmail/connect", headers=hdr, json={}).status_code == 503
    composio_link.reset_cache()


# ------------------------------------------------- showing app work in chat
def test_actions_and_connect_requests_become_chat_lines(monkeypatch):
    calls = _fake_composio(monkeypatch, toolkits=("gmail", "microsoft_teams", "googlecalendar"))
    lines = []
    from orchestrator import ui

    monkeypatch.setattr(ui, "write_line", lambda line, *a, **k: lines.append(line))
    assert composio_link.describe_action("MICROSOFT_TEAMS_SEND_MESSAGE") == ("microsoft_teams", "Microsoft_Teams", "Send message")
    assert composio_link.describe_action("GOOGLECALENDAR_CREATE_EVENT")[0] == "googlecalendar"
    # Running an app action announces it, with the account when one is named.
    import types as _t
    monkeypatch.setattr(composio_link, "execute", lambda slug, args: {"data": {"ok": 1}, "error": None})
    # A send is an outward action the registry holds for the person's go-ahead
    # (orchestrator/confirmations.py) unless their own request asked for it —
    # give this run such a request, as a real turn would.
    from orchestrator import confirmations

    _tok = confirmations.set_request("send the email to Leo")
    try:
        registry.execute("composio_multi_execute_tool", {"tools": [{"tool_slug": "GMAIL_SEND_EMAIL", "arguments": {}, "account": "Work"}],
                                                         "sync_response_to_workbench": False})
    finally:
        confirmations.reset_request(_tok)
    assert any("using app gmail: Gmail · Send email · Work" in l for l in lines)
    # A connections call that leaves an app waiting shows a Connect card and tells aanya not to paste the link.
    monkeypatch.setattr(composio_link, "execute", lambda slug, args: {"data": {"results": {"gmail": {"status": "initiated", "redirect_url": "https://x"}}}, "error": None})
    out = registry.execute("composio_manage_connections", {"toolkits": ["gmail"]})
    assert any("connect app gmail: Gmail" in l for l in lines) and "Connect button for Gmail" in out
    # So does app_accounts connect, under the account's name.
    lines.clear()
    registry.execute("app_accounts", {"action": "connect", "app": "gmail", "name": "Personal"})
    assert any("connect app gmail: Gmail · Personal" in l for l in lines)
    composio_link.reset_cache()


# ---------------------------------------------------------------- our own OAuth apps

def _fake_client(calls, existing=None):
    def _list(**kw):
        calls.append(("list", kw))
        return types.SimpleNamespace(items=list(existing or []))

    def _create(toolkit, options):
        calls.append(("create", toolkit, options))
        return types.SimpleNamespace(id="ac_new")

    def _session(**kw):
        calls.append(("session", kw))
        return types.SimpleNamespace(kw=kw)

    return types.SimpleNamespace(
        auth_configs=types.SimpleNamespace(list=_list, create=_create),
        sessions=types.SimpleNamespace(create=_session))


def test_an_app_that_needs_our_own_oauth_app_is_hidden_until_one_is_set(monkeypatch):
    composio_link.reset_cache()
    item = types.SimpleNamespace(slug="google_chat", name="Google Chat", auth_schemes=None,
                                 composio_managed_auth_schemes=[], no_auth=None)
    monkeypatch.delenv("AANYA_OAUTH_GOOGLE_CHAT_CLIENT_ID", raising=False)
    monkeypatch.delenv("AANYA_OAUTH_GOOGLE_CHAT_CLIENT_SECRET", raising=False)
    assert composio_link.connect_kind(item) is None
    monkeypatch.setenv("AANYA_OAUTH_GOOGLE_CHAT_CLIENT_ID", "cid")
    assert composio_link.connect_kind(item) is None            # both halves are needed
    monkeypatch.setenv("AANYA_OAUTH_GOOGLE_CHAT_CLIENT_SECRET", "sec")
    assert composio_link.connect_kind(item) == "sign_in"
    assert composio_link.operator_oauth_slugs() == ["google_chat"]
    assert credentials.is_platform("AANYA_OAUTH_GOOGLE_CHAT_CLIENT_SECRET")


def test_our_oauth_app_is_registered_once_and_used_by_every_session(monkeypatch):
    composio_link.reset_cache()
    monkeypatch.setenv("COMPOSIO_API_KEY", "k")
    monkeypatch.setenv("AANYA_OAUTH_GOOGLE_CHAT_CLIENT_ID", "cid")
    monkeypatch.setenv("AANYA_OAUTH_GOOGLE_CHAT_CLIENT_SECRET", "sec")
    calls = []
    monkeypatch.setattr(composio_link, "client", lambda: _fake_client(calls))
    s1 = composio_link.session("11111111-1111-1111-1111-111111111111")
    s2 = composio_link.session("22222222-2222-2222-2222-222222222222")
    creates = [c for c in calls if c[0] == "create"]
    assert len(creates) == 1
    _, toolkit, options = creates[0]
    assert toolkit == "google_chat" and options["type"] == "use_custom_auth" and options["auth_scheme"] == "OAUTH2"
    assert options["credentials"]["client_id"] == "cid" and options["credentials"]["client_secret"] == "sec"
    scopes = options["credentials"]["scopes"]
    assert "chat.messages.readonly" in scopes and "chat.messages," not in scopes    # read access by default
    assert s1.kw["auth_configs"] == {"google_chat": "ac_new"} == s2.kw["auth_configs"]
    composio_link.reset_cache()


def test_an_oauth_app_already_registered_is_reused_not_created_again(monkeypatch):
    composio_link.reset_cache()
    monkeypatch.setenv("AANYA_OAUTH_GOOGLE_CHAT_CLIENT_ID", "cid")
    monkeypatch.setenv("AANYA_OAUTH_GOOGLE_CHAT_CLIENT_SECRET", "sec")
    calls = []
    have = [types.SimpleNamespace(id="ac_old", name="aanya-google_chat", is_composio_managed=False)]
    monkeypatch.setattr(composio_link, "client", lambda: _fake_client(calls, existing=have))
    assert composio_link._auth_config_id("google_chat") == "ac_old"
    assert not [c for c in calls if c[0] == "create"]
    composio_link.reset_cache()


def test_sessions_are_unchanged_when_no_oauth_app_is_set(monkeypatch):
    composio_link.reset_cache()
    for k in list(__import__("os").environ):
        if k.startswith("AANYA_OAUTH_"):
            monkeypatch.delenv(k, raising=False)
    calls = []
    monkeypatch.setattr(composio_link, "client", lambda: _fake_client(calls))
    s = composio_link.session("33333333-3333-3333-3333-333333333333")
    assert "auth_configs" not in s.kw
    composio_link.reset_cache()


# ── sign-in links that keep not completing ───────────────────────────────

def test_the_third_connect_link_in_a_row_tells_aanya_to_stop_and_ask(monkeypatch):
    from orchestrator import composio_link

    composio_link._link_times.clear()
    monkeypatch.setattr(composio_link, "composio_user_id", lambda uid=None: "aanya-test-links")
    monkeypatch.setattr(composio_link, "app_name", lambda slug: "Gmail")
    assert composio_link.stuck_note("gmail") == ""
    assert composio_link.stuck_note("gmail") == ""
    third = composio_link.stuck_note("gmail")
    assert "number 3" in third and "Gmail" in third and "what they saw" in third
    assert composio_link.stuck_note("slack") == ""            # counted per app
    composio_link.links_settled("gmail")                       # it connected: start over
    assert composio_link.stuck_note("gmail") == ""
    composio_link._link_times.clear()


def test_old_links_stop_counting_after_the_window(monkeypatch):
    from orchestrator import composio_link

    composio_link._link_times.clear()
    monkeypatch.setattr(composio_link, "composio_user_id", lambda uid=None: "aanya-test-links")
    now = [1000.0]
    monkeypatch.setattr(composio_link.time, "time", lambda: now[0])
    composio_link.note_link_given("gmail")
    composio_link.note_link_given("gmail")
    now[0] += composio_link._LINK_WINDOW_S + 1
    assert composio_link.note_link_given("gmail") == 1
    composio_link._link_times.clear()


def test_the_connections_tool_adds_the_note_instead_of_the_button_hint(monkeypatch):
    from orchestrator import composio_link
    from orchestrator.tools import composio_tools

    composio_link._link_times.clear()
    monkeypatch.setattr(composio_link, "composio_user_id", lambda uid=None: "aanya-test-links")
    monkeypatch.setattr(composio_link, "configured", lambda: True)
    monkeypatch.setattr(composio_link, "announce_connect", lambda *a, **k: None)
    monkeypatch.setattr(composio_link, "app_name", lambda slug: "Gmail")
    out = {"data": {"results": {"gmail": {"status": "initiated", "redirect_url": "https://connect.example.test/link/lk_1"}}}}
    monkeypatch.setattr(composio_link, "execute", lambda slug, args: out)
    handler = composio_tools._make_handler("COMPOSIO_MANAGE_CONNECTIONS")
    first, second, third = handler(), handler(), handler()
    assert "Connect button" in first and "Connect button" in second
    assert "number 3" in third and "Connect button" not in third
    done = {"data": {"results": {"gmail": {"status": "active"}}}}
    monkeypatch.setattr(composio_link, "execute", lambda slug, args: done)
    handler()
    monkeypatch.setattr(composio_link, "execute", lambda slug, args: out)
    assert "Connect button" in handler()
    composio_link._link_times.clear()
