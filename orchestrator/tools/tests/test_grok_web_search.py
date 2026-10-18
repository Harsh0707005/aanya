"""Hermetic tests for the Grok web_search route (HTTP mocked).

DeepSeek is the live top route; these tests delenv DEEPSEEK_API_KEY so they
isolate Grok's behaviour when DeepSeek is skipped.
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from orchestrator.tools import web_search as ws


@pytest.fixture(autouse=True)
def _no_deepseek(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)


class _Resp:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _serpapi_body() -> bytes:
    return json.dumps({
        "search_information": {"total_results": 3},
        "organic_results": [{
            "title": "From SerpAPI",
            "snippet": "serp snippet",
            "link": "https://serp.example/a",
            "position": 1,
        }],
    }).encode()


def _grok_body() -> bytes:
    return json.dumps({
        "model": "grok-4.7",
        "output": [{
            "type": "message",
            "content": [{
                "type": "output_text",
                "text": "Paris is the capital of France. [[1]](https://example.com/paris)",
                "annotations": [{
                    "type": "url_citation",
                    "url": "https://en.wikipedia.org/wiki/Paris",
                    "title": "Paris",
                    "start_index": 0,
                    "end_index": 5,
                }],
            }],
        }],
        "citations": [
            "https://en.wikipedia.org/wiki/Paris",
            "https://example.com/extra",
        ],
    }).encode()


def test_grok_is_first_when_the_key_is_present(monkeypatch):
    monkeypatch.setenv("GROK_API_KEY", "g-key")
    monkeypatch.setenv("SERP_API_KEY", "s-key")
    calls = []

    def urlopen(req, timeout=30):
        calls.append(req.full_url)
        assert "api.x.ai" in req.full_url
        sent = json.loads(req.data.decode())
        assert sent["model"] == "grok-4.7"
        assert sent["tools"] == [{"type": "web_search"}]
        assert "google_domain" not in sent
        assert "language" not in sent
        assert req.get_header("Authorization") == "Bearer g-key"
        return _Resp(_grok_body())

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search(
        "capital of france",
        num_results=2,
        google_domain="google.co.uk",
        language="fr",
    ))
    assert calls == [ws._GROK_RESPONSES_URL]
    assert out["search_parameters"]["engine"] == "grok"
    assert out["note"] == "served by grok"
    assert out["search_parameters"]["query"] == "capital of france"
    assert out["search_parameters"]["num_results"] == 2
    assert out["search_parameters"]["google_domain"] == "google.co.uk"
    assert out["search_parameters"]["language"] == "fr"
    assert isinstance(out["total_results_count"], int)
    assert out["total_results_count"] >= 2
    assert len(out["search_results"]) == 2
    for row in out["search_results"]:
        assert isinstance(row["title"], str) and row["title"]
        assert isinstance(row["snippet"], str) and row["snippet"]
        assert isinstance(row["link"], str) and row["link"].startswith("http")
        assert isinstance(row["position"], int)
    assert out["search_results"][0]["link"] == "https://en.wikipedia.org/wiki/Paris"
    assert out["search_results"][0]["title"] == "Paris"
    assert "Paris is the capital" in out["search_results"][0]["snippet"]


def test_grok_is_skipped_when_the_key_is_absent(monkeypatch):
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    monkeypatch.setenv("SERP_API_KEY", "s-key")
    calls = []

    def urlopen(req, timeout=30):
        calls.append(req.full_url)
        assert "api.x.ai" not in req.full_url
        return _Resp(_serpapi_body())

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("capital of france"))
    assert calls and all("serpapi.com" in url for url in calls)
    assert "engine" not in out["search_parameters"]
    assert "note" not in out
    assert out["search_results"][0]["link"] == "https://serp.example/a"
    assert out["search_results"][0]["title"] == "From SerpAPI"
    assert out["total_results_count"] == 3
    assert set(out["search_parameters"]) == {"query", "num_results", "google_domain", "language"}


def test_grok_error_falls_through_to_serpapi(monkeypatch):
    monkeypatch.setenv("GROK_API_KEY", "g-key")
    monkeypatch.setenv("SERP_API_KEY", "s-key")
    calls = []

    def urlopen(req, timeout=30):
        calls.append(req.full_url)
        if "api.x.ai" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url, 500, "err", {}, io.BytesIO(b'{"error":"boom"}'),
            )
        return _Resp(_serpapi_body())

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("capital of france", google_domain="google.de", language="de"))
    assert any("api.x.ai" in url for url in calls)
    assert any("serpapi.com" in url for url in calls)
    assert "engine" not in out["search_parameters"]
    assert out["search_results"][0]["link"] == "https://serp.example/a"
    assert out["search_parameters"]["google_domain"] == "google.de"
    assert out["search_parameters"]["language"] == "de"


def test_grok_with_no_links_falls_through(monkeypatch):
    monkeypatch.setenv("GROK_API_KEY", "g-key")
    monkeypatch.setenv("SERP_API_KEY", "s-key")

    def urlopen(req, timeout=30):
        if "api.x.ai" in req.full_url:
            body = json.dumps({
                "output": [{
                    "content": [{
                        "type": "output_text",
                        "text": "I have no sources.",
                        "annotations": [],
                    }],
                }],
            }).encode()
            return _Resp(body)
        return _Resp(_serpapi_body())

    monkeypatch.setattr(ws.urllib.request, "urlopen", urlopen)
    out = json.loads(ws._web_search("capital of france"))
    assert "engine" not in out["search_parameters"]
    assert out["search_results"][0]["title"] == "From SerpAPI"


def test_digit_citation_title_becomes_the_host():
    data = {
        "output": [{
            "content": [{
                "type": "output_text",
                "text": "see [[1]](https://www.example.com/a)",
                "annotations": [{
                    "type": "url_citation",
                    "url": "https://www.example.com/a",
                    "title": "1",
                }],
            }],
        }],
    }
    rows = ws._grok_payload_to_results(data, 5)
    assert len(rows) == 1
    assert rows[0]["link"] == "https://www.example.com/a"
    assert rows[0]["title"] == "example.com"


def test_url_used_as_a_title_becomes_the_host():
    data = {
        "output": [{
            "content": [{
                "type": "output_text",
                "text": "see the source",
                "annotations": [{
                    "type": "url_citation",
                    "url": "https://www.fool.com/quote/nasdaq/aapl/",
                    "title": "https://www.fool.com/quote/nasdaq/aapl/",
                }],
            }],
        }],
    }
    rows = ws._grok_payload_to_results(data, 5)
    assert rows[0]["title"] == "fool.com"
    assert rows[0]["link"] == "https://www.fool.com/quote/nasdaq/aapl/"
