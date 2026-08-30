"""web_api_probe — distilling the browser's network log into the API behind an
action, and returning a clean, secret-masked recipe for one.

Hermetic: the browser MCP server is a stub, so no real browser/network. The
pure filter/rank/mask logic is what's mostly under test.
"""

from __future__ import annotations

from orchestrator import mcp_client
from orchestrator.tools import browser_mcp, registry
from orchestrator.tools import web_api_probe as W


# ------------------------------------------------------------- pure logic

def test_assets_and_telemetry_are_dropped():
    for url in [
        "https://www.linkedin.com/scds/x.js",
        "https://static.licdn.com/y.css",
        "https://cdn.example.com/logo.png",
        "https://www.google-analytics.com/collect?v=2",
        "https://px.ads.linkedin.com/li/track",
    ]:
        assert W._is_candidate("GET", url) is False, url


def test_real_api_calls_are_kept():
    assert W._is_candidate("POST", "https://www.linkedin.com/voyager/api/messaging/createMessage")
    assert W._is_candidate("GET", "https://www.linkedin.com/voyager/api/graphql?q=x")
    assert W._is_candidate("POST", "https://api.trello.com/1/cards")  # POST kept even without /api-word
    # a plain html document GET is not an API candidate
    assert W._is_candidate("GET", "https://www.linkedin.com/feed/") is False


def test_data_changing_and_api_paths_rank_first():
    post_api = W._score("POST", "https://x.com/voyager/api/messaging/createMessage?a=1")
    get_api = W._score("GET", "https://x.com/voyager/api/graphql")
    get_plain = W._score("GET", "https://x.com/something")
    assert post_api > get_api > get_plain


def test_parse_list_reads_the_numbered_format():
    text = (
        "### Result\n"
        "1. [GET] https://x.com/a.js\n"
        "126. [POST] https://x.com/voyager/api/createMessage\n"
        "note: trailing junk line\n"
        "12. [GET] https://x.com/voyager/api/graphql?q=1\n"
    )
    rows = W._parse_list(text)
    assert (126, "POST", "https://x.com/voyager/api/createMessage") in rows
    assert (12, "GET", "https://x.com/voyager/api/graphql?q=1") in rows
    assert len(rows) == 3


def test_secret_header_values_are_masked_but_shape_kept():
    block = (
        "csrf-token: ajax:1795235680775711306\n"
        "content-type: text/plain;charset=UTF-8\n"
        "Cookie: li_at=AQEDAReallyLongSecretValueHere12345; JSESSIONID=\"ajax:12345\"\n"
        "x-restli-protocol-version: 2.0.0\n"
    )
    out = W._mask_headers_text(block)
    assert "AQEDAReallyLongSecretValueHere12345" not in out
    assert "1795235680775711306" not in out
    assert "content-type: text/plain;charset=UTF-8" in out   # non-secret kept verbatim
    assert "x-restli-protocol-version: 2.0.0" in out
    assert "csrf-token:" in out and "Cookie:" in out          # names kept — you still see which headers matter


# ------------------------------------------------------------- tool modes

class _FakeServer:
    LIST = (
        "### Result\n"
        "1. [GET] https://www.linkedin.com/feed/\n"
        "2. [GET] https://static.licdn.com/app.js\n"
        "3. [POST] https://www.linkedin.com/voyager/api/voyagerMessagingDashMessengerMessages?action=createMessage\n"
        "4. [GET] https://www.linkedin.com/voyager/api/graphql?q=recipients\n"
        "5. [GET] https://px.ads.linkedin.com/li/track\n"
    )
    PARTS = {
        "request-headers": "csrf-token: ajax:SECRET123456789\ncontent-type: text/plain;charset=UTF-8\nCookie: li_at=AQEDsecretcookievalue123456789",
        "request-body": '{"message":{"body":{"text":"hi"}},"trackingId":"..."}',
        "response-headers": "status: 200",
        "response-body": '{"data":{"value":{"createdAt":123}}}',
    }

    def call(self, name, arguments=None, timeout=None):
        arguments = arguments or {}
        if name == "browser_network_requests":
            return mcp_client.CallOutcome(text=self.LIST, is_error=False)
        if name == "browser_network_request":
            if arguments.get("index") == 999:
                return mcp_client.CallOutcome(text="error: no request #999", is_error=True)
            return mcp_client.CallOutcome(text=self.PARTS[arguments["part"]], is_error=False)
        raise AssertionError(name)


def _stub(monkeypatch):
    monkeypatch.setattr(browser_mcp, "ensure_browser_reachable", lambda wait=15.0: None)
    monkeypatch.setattr(browser_mcp, "_server", lambda: _FakeServer())


def test_list_mode_ranks_the_action_post_first_and_drops_noise(monkeypatch):
    _stub(monkeypatch)
    out = registry.execute("web_api_probe", {})
    # The createMessage POST (data-changing + /voyager/api) must lead.
    lines = [l for l in out.splitlines() if l.strip().startswith("#")]
    assert lines and "createMessage" in lines[0] and "[POST]" in lines[0]
    # graphql GET present, assets/telemetry gone.
    assert any("graphql" in l for l in lines)
    assert not any("licdn" in l or "/li/track" in l or "feed/" in l for l in lines)


def test_detail_mode_returns_a_masked_recipe(monkeypatch):
    _stub(monkeypatch)
    out = registry.execute("web_api_probe", {"index": 3})
    assert "REQUEST headers:" in out and "REQUEST body:" in out and "RESPONSE body" in out
    assert "createdAt" in out                       # response shape shown
    assert "AQEDsecretcookievalue123456789" not in out   # cookie masked
    assert "SECRET123456789" not in out                  # csrf masked
    assert "content-type: text/plain;charset=UTF-8" in out


def test_detail_mode_surfaces_a_bad_index(monkeypatch):
    _stub(monkeypatch)
    assert registry.execute("web_api_probe", {"index": 999}).startswith("error:")


def test_registered_serialized_and_in_browser_family():
    assert "web_api_probe" in registry.registered_names()
    assert registry.parallel_safe("web_api_probe") is False
    assert registry.families().get("web_api_probe") == "browser"


def test_unreachable_browser_short_circuits(monkeypatch):
    monkeypatch.setattr(browser_mcp, "ensure_browser_reachable",
                        lambda wait=15.0: "error: browser not reachable")
    out = registry.execute("web_api_probe", {})
    assert out == "error: browser not reachable"
