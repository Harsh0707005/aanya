"""Hermetic tests for the DeepSeek Search & Fetch web_search routes."""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from orchestrator.tools import web_search as ws


@pytest.fixture(autouse=True)
def _no_real_browser(monkeypatch):
    from orchestrator.tools import browser_mcp
    monkeypatch.setattr(browser_mcp, "enabled", lambda: False)


class _Resp:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _deepseek_search_body(n: int = 2) -> bytes:
    results = []
    for i in range(1, n + 1):
        results.append({
            "rerank_score": 0.9 - i * 0.01,
            "title": f"DeepSeek Hit {i}",
            "url": f"https://example.com/ds/{i}",
            "snippet": f"snippet {i}" if i % 2 else "",
            "summary": f"summary {i}",
            "content": "",
            "site_name": f"example-{i}",
            "site_icon": "",
            "date": "2026-01-01",
            "authority": 0.5,
        })
    return json.dumps({"results": results}).encode()


def _grok_body() -> bytes:
    return json.dumps({
        "output": [{
            "content": [{
                "type": "output_text",
                "text": "From Grok [[1]](https://grok.example/a)",
                "annotations": [{
                    "type": "url_citation",
                    "url": "https://grok.example/a",
                    "title": "Grok Hit",
                }],
            }],
        }],
        "citations": ["https://grok.example/a"],
    }).encode()


def _serpapi_body() -> bytes:
    return json.dumps({
        "search_information": {"total_results": 1},
        "organic_results": [{
            "title": "From SerpAPI",
            "snippet": "serp",
            "link": "https://serp.example/a",
            "position": 1,
        }],
    }).encode()


def test_deepseek_serves_search_and_skips_grok_serpapi(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")
    monkeypatch.setenv("GROK_API_KEY", "g-key")
    monkeypatch.setenv("SERP_API_KEY", "s-key")
    calls = []

    def urlopen(req, timeout=30):
        calls.append(req.full_url)
        assert "api.deepseek.com" in req.full_url
        assert "tools/search" in req.full_url
        assert req.get_header("Authorization") == "Bearer d-key"
        sent = json.loads(req.data.decode())
        assert sent["query"]
        assert sent["count"] == 3
        assert sent["need_content"] is False
        return _Resp(_deepseek_search_body(3))

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("capital of france", num_results=3))
    assert calls == [ws._DEEPSEEK_SEARCH_URL]
    assert out["note"] == "served by deepseek"
    assert out["search_parameters"]["engine"] == "deepseek"
    assert out["total_results_count"] == 3
    assert len(out["search_results"]) == 3


def test_deepseek_http_401_falls_through_to_grok(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")
    monkeypatch.setenv("GROK_API_KEY", "g-key")
    monkeypatch.setenv("SERP_API_KEY", "s-key")
    calls = []

    def urlopen(req, timeout=30):
        calls.append(req.full_url)
        if "api.deepseek.com" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url, 401, "unauthorized", {},
                io.BytesIO(b'{"error":{"message":"bad key"}}'),
            )
        assert "api.x.ai" in req.full_url
        return _Resp(_grok_body())

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("capital of france"))
    assert any("api.deepseek.com" in u for u in calls)
    assert any("api.x.ai" in u for u in calls)
    assert out["search_parameters"]["engine"] == "grok"
    assert out["search_results"][0]["link"] == "https://grok.example/a"


def test_deepseek_http_429_falls_through_to_grok(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")
    monkeypatch.setenv("GROK_API_KEY", "g-key")
    monkeypatch.delenv("SERP_API_KEY", raising=False)
    calls = []

    def urlopen(req, timeout=30):
        calls.append(req.full_url)
        if "api.deepseek.com" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url, 429, "rate", {},
                io.BytesIO(b'{"error":{"message":"rate limit"}}'),
            )
        return _Resp(_grok_body())

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("q"))
    assert out["search_parameters"]["engine"] == "grok"
    assert any("api.deepseek.com" in u for u in calls)


def test_deepseek_empty_results_falls_through(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")
    monkeypatch.setenv("GROK_API_KEY", "g-key")

    def urlopen(req, timeout=30):
        if "api.deepseek.com" in req.full_url:
            return _Resp(b'{"results":[]}')
        return _Resp(_grok_body())

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("q"))
    assert out["search_parameters"]["engine"] == "grok"


def test_lang_injected_into_deepseek_query(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    monkeypatch.delenv("SERP_API_KEY", raising=False)
    sent = {}

    def urlopen(req, timeout=30):
        sent.update(json.loads(req.data.decode()))
        return _Resp(_deepseek_search_body(1))

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    ws._web_search("python release notes", language="en")
    assert sent["query"].endswith(" lang:en")
    assert "python release notes" in sent["query"]
    assert len(sent["query"]) <= 128


def test_num_results_100_clamps_deepseek_count_to_50(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    monkeypatch.delenv("SERP_API_KEY", raising=False)
    sent = {}

    def urlopen(req, timeout=30):
        sent.update(json.loads(req.data.decode()))
        return _Resp(_deepseek_search_body(1))

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("q", num_results=100))
    assert sent["count"] == 50
    assert out["search_parameters"]["num_results"] == 100
    assert ws._normalize_num(100) == 100
    assert ws._normalize_num(500) == 100


def test_missing_deepseek_key_skips_to_grok(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("GROK_API_KEY", "g-key")
    monkeypatch.setenv("SERP_API_KEY", "s-key")
    calls = []

    def urlopen(req, timeout=30):
        calls.append(req.full_url)
        assert "api.deepseek.com" not in req.full_url
        return _Resp(_grok_body())

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("capital of france"))
    assert calls == [ws._GROK_RESPONSES_URL]
    assert out["search_parameters"]["engine"] == "grok"


def test_output_shape_has_core_and_extra_fields(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")
    monkeypatch.delenv("GROK_API_KEY", raising=False)

    def urlopen(req, timeout=30):
        return _Resp(_deepseek_search_body(2))

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("q", num_results=2, google_domain="google.co.uk", language="fr"))
    assert out["search_parameters"] == {
        "query": "q",
        "num_results": 2,
        "google_domain": "google.co.uk",
        "language": "fr",
        "engine": "deepseek",
    }
    row = out["search_results"][0]
    assert row["title"] == "DeepSeek Hit 1"
    assert row["snippet"] == "snippet 1"
    assert row["link"] == "https://example.com/ds/1"
    assert row["position"] == 1
    assert row["summary"] == "summary 1"
    assert row["date"] == "2026-01-01"
    assert row["authority"] == 0.5
    assert row["rerank_score"] == pytest.approx(0.89)
    assert row["site_name"] == "example-1"
    # even index uses empty snippet → falls back to summary
    assert out["search_results"][1]["snippet"] == "summary 2"


def test_fetch_mode_returns_markdown(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")
    calls = []

    def urlopen(req, timeout=30):
        calls.append(req.full_url)
        assert "tools/fetch" in req.full_url
        sent = json.loads(req.data.decode())
        assert sent == {"url": "https://example.com/page"}
        return _Resp(json.dumps({
            "content": "# Hello\n\nMarkdown body.",
            "title": "Example Page",
        }).encode())

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search(url="https://example.com/page"))
    assert calls == [ws._DEEPSEEK_FETCH_URL]
    assert out["engine"] == "deepseek-fetch"
    assert out["title"] == "Example Page"
    assert "Markdown body" in out["content"]
    assert out["url"] == "https://example.com/page"
    assert "deepseek-fetch" in out["note"]


def test_fetch_degrades_to_http_on_deepseek_failure(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")

    def urlopen(req, timeout=30):
        if "tools/fetch" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url, 500, "err", {}, io.BytesIO(b'{"error":"boom"}'),
            )
        raise AssertionError("unexpected " + req.full_url)

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(
        ws, "_fetch",
        lambda url, timeout=25: "<html><title>Plain</title><body>Hello plain</body></html>",
    )
    out = json.loads(ws._web_search(url="https://example.com/page"))
    assert out["engine"] == "http"
    assert out["title"] == "Plain"
    assert "Hello plain" in out["content"]
    assert "deepseek fetch unavailable" in out["note"]
    assert "500" in out["note"]


def test_fetch_degrades_when_key_absent(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(
        ws, "_fetch",
        lambda url, timeout=25: "<html><title>T</title><p>Body text here</p></html>",
    )
    out = json.loads(ws._web_search(url="https://example.com/x"))
    assert out["engine"] == "http"
    assert "DEEPSEEK_API_KEY is not set" in out["note"]
    assert "Body text here" in out["content"]


def test_neither_query_nor_url_errors():
    assert ws._web_search() == "error: provide query (search) or url (fetch)"
    assert ws._web_search(query=None, url=None) == "error: provide query (search) or url (fetch)"


def test_query_ceiling_truncates_for_lang_operator():
    long_q = "x" * 200
    built = ws._deepseek_build_query(long_q, "en")
    assert built.endswith(" lang:en")
    assert len(built) <= 128
    assert built.startswith("x")
    assert built  # never empty
