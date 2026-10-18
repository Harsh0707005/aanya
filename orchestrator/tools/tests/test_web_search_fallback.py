"""web_search must degrade to DuckDuckGo/Bing HTML when SerpAPI is unusable
(no key, quota 429, billing 402, outage) instead of returning an error the
model then works around with hand-rolled curl."""

from __future__ import annotations

import json
import urllib.error

import pytest

from orchestrator.tools import web_search as ws

DDG = ('<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fa&rut=x">'
       'First <b>hit</b></a><a class="result__snippet" href="#">A snippet here</a></div>'
       '<div class="result"><a class="result__a" href="https://example.org/b">Second</a>'
       '<a class="result__snippet" href="#">Another</a></div><div class="nav-links"></div>')
BING = ('<li class="b_algo" data-id iid=SERP.1><h2><a class="x" href="https://bing.example/1">Bing one</a></h2><div><p>Snippet one</p></div></li>'
        '<li class="b_algo" data-id><h2><a href="https://www.bing.com/ck/a?!&amp;&amp;p=1&amp;u=a1aHR0cHM6Ly9leGFtcGxlLm9yZy9yZWFs&amp;ntb=1">Bing two</a></h2><div><p>Snippet two</p></div></li>')
BRAVE = ('<div class="snippet svelte-x" data-pos="0" data-type="web"><div><a href="https://www.yelp.com/biz/zekes" class="l1">'
         '<div class="title search-snippet-title" title="ZEKE&#x27;S MAIN LINE - Yelp">ZEKE\'S MAIN LINE - Yelp</div></a>'
         '<div class="generic-snippet s"><div class="content t">1 review of <b>ZEKE</b></div></div></div></div>'
         '<div class="snippet svelte-x" data-pos="1" data-type="web"><a href="https://second.example/p">'
         '<div class="title x" title="Second hit">Second hit</div></a></div>')


@pytest.fixture(autouse=True)
def _no_real_browser(monkeypatch):
    """Keep these tests hermetic: the google-in-chrome step must never reach the real MCP browser.
    Also skip DeepSeek/Grok so the HTML/SerpAPI fallback chain is what under test."""
    from orchestrator.tools import browser_mcp
    monkeypatch.setattr(browser_mcp, "enabled", lambda: False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("GROK_API_KEY", raising=False)


def _serp_http(code):
    def urlopen(req, timeout=30):
        url = req.full_url
        if "serpapi.com" in url:
            raise urllib.error.HTTPError(url, code, "x", {}, __import__("io").BytesIO(b'{"error":"You have run out of searches"}'))
        raise AssertionError("unexpected " + url)
    return urlopen


def test_quota_429_falls_back_to_brave_first(monkeypatch):
    monkeypatch.setenv("SERP_API_KEY", "k")
    fetched = []

    def fetch(url, timeout=25):
        fetched.append(url); return BRAVE
    monkeypatch.setattr(ws.urllib.request, "urlopen", _serp_http(429))
    monkeypatch.setattr(ws, "_fetch", fetch)
    # Query must share content words with the Brave fixture (relevance gate).
    out = json.loads(ws._web_search("zeke main line yelp", num_results=5))
    assert out["search_parameters"]["engine"] == "brave" and "429" in out["note"]
    assert out["search_results"][0] == {"title": "ZEKE'S MAIN LINE - Yelp", "snippet": "1 review of ZEKE", "link": "https://www.yelp.com/biz/zekes", "position": 1}
    assert out["search_results"][1]["link"] == "https://second.example/p"
    assert fetched and "search.brave.com" in fetched[0]


def test_duckduckgo_parser_and_redirect_unwrapping(monkeypatch):
    monkeypatch.setattr(ws, "_fetch", lambda url, timeout=25: DDG)
    r = ws._ddg_html("q", 5)
    assert r[0] == {"title": "First hit", "snippet": "A snippet here", "link": "https://example.org/a"}
    assert r[1]["link"] == "https://example.org/b"


def test_bing_redirect_links_are_unwrapped():
    assert ws._bing_target("https://www.bing.com/ck/a?!&amp;&amp;p=1&amp;u=a1aHR0cHM6Ly9leGFtcGxlLm9yZy9yZWFs&amp;ntb=1") == "https://example.org/real"
    assert ws._bing_target("https://plain.example/x") == "https://plain.example/x"


def test_missing_key_uses_fallback_not_error(monkeypatch):
    monkeypatch.delenv("SERP_API_KEY", raising=False)
    monkeypatch.setattr(ws, "_fetch", lambda url, timeout=25: BRAVE)
    out = json.loads(ws._web_search("q"))
    assert out["search_parameters"]["engine"] == "brave"


def test_brave_failure_falls_through_to_bing(monkeypatch):
    monkeypatch.setenv("SERP_API_KEY", "k")
    monkeypatch.setattr(ws.urllib.request, "urlopen", _serp_http(402))

    def fetch(url, timeout=25):
        if "brave" in url:
            raise RuntimeError("blocked")
        return BING
    monkeypatch.setattr(ws, "_fetch", fetch)
    out = json.loads(ws._web_search("q", num_results=2))
    assert out["search_parameters"]["engine"] == "bing"
    assert out["search_results"][0] == {"title": "Bing one", "snippet": "Snippet one", "link": "https://bing.example/1", "position": 1}
    assert out["search_results"][1]["link"] == "https://example.org/real"   # ck redirect unwrapped


def test_every_engine_failing_is_one_clear_error(monkeypatch):
    monkeypatch.setenv("SERP_API_KEY", "k")
    monkeypatch.setattr(ws.urllib.request, "urlopen", _serp_http(429))
    monkeypatch.setattr(ws, "_fetch", lambda url, timeout=25: (_ for _ in ()).throw(RuntimeError("down")))
    out = ws._web_search("q")
    assert out.startswith("error: every search engine failed") and "brave" in out and "bing" in out and "duckduckgo" in out


def test_a_real_serpapi_answer_is_unchanged(monkeypatch):
    monkeypatch.setenv("SERP_API_KEY", "k")
    body = json.dumps({"organic_results": [{"title": "T", "snippet": "S", "link": "https://x", "position": 1}],
                       "search_information": {"total_results": 3}}).encode()

    class _R:
        def read(self): return body
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(ws.urllib.request, "urlopen", lambda req, timeout=30: _R())
    out = json.loads(ws._web_search("q"))
    assert out["search_results"][0]["link"] == "https://x" and out["total_results_count"] == 3
    assert "engine" not in out["search_parameters"]


def test_empty_query_still_errors(monkeypatch):
    assert ws._web_search("  ").startswith("error: query is required")


def test_google_in_chrome_is_first_and_restores_the_workers_tab(monkeypatch):
    """A search opens its own tab, reads results, closes it and re-selects the tab that was current."""
    monkeypatch.setenv("SERP_API_KEY", "k")
    monkeypatch.setattr(ws.urllib.request, "urlopen", _serp_http(429))
    from orchestrator.tools import browser_mcp, registry
    monkeypatch.setattr(browser_mcp, "enabled", lambda: True)
    calls = []

    def execute(name, args, cancel_event=None):
        calls.append((name, args))
        if name == "browser_tabs" and args["action"] == "list":
            return "### Result\n- 0: [x](https://a)\n- 1: (current) [maps](https://www.google.com/maps)\n"
        if name == "browser_tabs":
            return "ok"
        if name == "browser_evaluate":
            return '### Result\n{"results":[{"title":"Zeke\'s - Yelp","link":"https://yelp.com/z","snippet":"ribs"}]}'
        return "ok"
    monkeypatch.setattr(registry, "execute", execute)
    out = json.loads(ws._web_search("zeke", num_results=3))
    assert out["search_parameters"]["engine"] == "google-chrome"
    assert out["search_results"] == [{"title": "Zeke's - Yelp", "link": "https://yelp.com/z", "snippet": "ribs", "position": 1}]
    names = [(n, a.get("action")) for n, a in calls if n == "browser_tabs"]
    assert names == [("browser_tabs", "list"), ("browser_tabs", "new"), ("browser_tabs", "close"), ("browser_tabs", "select")]
    assert calls[-1][1] == {"action": "select", "index": 1}
    assert "google.com/search" in [a for n, a in calls if n == "browser_tabs" and a.get("action") == "new"][0]["url"]


def test_google_captcha_falls_through_to_brave(monkeypatch):
    monkeypatch.setenv("SERP_API_KEY", "k")
    monkeypatch.setattr(ws.urllib.request, "urlopen", _serp_http(429))
    from orchestrator.tools import browser_mcp, registry
    monkeypatch.setattr(browser_mcp, "enabled", lambda: True)

    def execute(name, args, cancel_event=None):
        if name == "browser_tabs" and args["action"] == "list":
            return "- 0: (current) [x](https://a)"
        if name == "browser_evaluate":
            return '{"captcha": true}'
        return "ok"
    monkeypatch.setattr(registry, "execute", execute)
    monkeypatch.setattr(ws, "_fetch", lambda url, timeout=25: BRAVE)
    out = json.loads(ws._web_search("q"))
    assert out["search_parameters"]["engine"] == "brave"


def test_browser_disabled_skips_straight_to_html_engines(monkeypatch):
    monkeypatch.delenv("SERP_API_KEY", raising=False)
    from orchestrator.tools import browser_mcp
    monkeypatch.setattr(browser_mcp, "enabled", lambda: False)
    monkeypatch.setattr(ws, "_fetch", lambda url, timeout=25: BRAVE)
    out = json.loads(ws._web_search("q"))
    assert out["search_parameters"]["engine"] == "brave"
