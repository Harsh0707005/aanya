"""Hermetic tests for web_search (HTTP mocked; no live network)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools.web_search import _web_search


@pytest.fixture(autouse=True)
def _skip_paid_search_tiers(monkeypatch):
    """These tests target SerpAPI / fallback behaviour; skip DeepSeek and Grok."""
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("GROK_API_KEY", raising=False)


def _organic_result(position: int, title: str, snippet: str, link: str) -> dict:
    return {
        "position": position,
        "title": title,
        "snippet": snippet,
        "link": link,
    }


def _serpapi_payload(
    query: str,
    results: list[dict],
    *,
    total_results: int = 1_000_000,
) -> dict:
    return {
        "search_parameters": {
            "engine": "google",
            "q": query,
            "google_domain": "google.com",
            "hl": "en",
            "num": str(len(results)),
        },
        "search_information": {"total_results": total_results},
        "organic_results": results,
    }


def _mock_urlopen(payload: dict):
    body = json.dumps(payload).encode("utf-8")
    resp = MagicMock()
    resp.read.return_value = body
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return MagicMock(return_value=resp)


def _parse_result(raw: str) -> dict:
    assert not raw.startswith("error:")
    return json.loads(raw)


@patch.dict("os.environ", {"SERP_API_KEY": "test-key"})
def test_latest_artificial_intelligence_news():
    """Concrete request 1: search for latest artificial intelligence news."""
    payload = _serpapi_payload(
        "latest artificial intelligence news",
        [
            _organic_result(
                1,
                "AI News Today",
                "Breaking developments in artificial intelligence.",
                "https://example.com/ai-news",
            ),
        ],
        total_results=42_000_000,
    )
    with patch("urllib.request.urlopen", _mock_urlopen(payload)):
        raw = _web_search(query="latest artificial intelligence news")

    data = _parse_result(raw)
    assert data["search_parameters"]["query"] == "latest artificial intelligence news"
    assert len(data["search_results"]) == 1
    assert data["search_results"][0]["title"] == "AI News Today"
    assert data["total_results_count"] == 42_000_000


@patch.dict("os.environ", {"SERP_API_KEY": "test-key"})
def test_python_tutorials_for_beginners_with_15_results():
    """Concrete request 2: find python tutorials for beginners with 15 results."""
    results = [
        _organic_result(
            i,
            f"Python Tutorial {i}",
            f"Beginner lesson {i}",
            f"https://example.com/python-{i}",
        )
        for i in range(1, 16)
    ]
    payload = _serpapi_payload("python tutorials for beginners", results)
    captured: dict = {}

    def _capture_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        return _mock_urlopen(payload)(req, timeout)

    with patch("urllib.request.urlopen", side_effect=_capture_urlopen):
        raw = _web_search(
            query="python tutorials for beginners",
            num_results=15,
        )

    data = _parse_result(raw)
    assert data["search_parameters"]["num_results"] == 15
    assert len(data["search_results"]) == 15
    assert data["search_results"][14]["position"] == 15
    assert "num=15" in captured["url"]


@patch.dict("os.environ", {"SERP_API_KEY": "test-key"})
def test_github_trending_repositories():
    """Concrete request 3: search github trending repositories."""
    payload = _serpapi_payload(
        "github trending repositories",
        [
            _organic_result(
                1,
                "GitHub Trending",
                "See what the GitHub community is most excited about today.",
                "https://github.com/trending",
            ),
            _organic_result(
                2,
                "Trending Python repos",
                "Popular Python repositories on GitHub.",
                "https://github.com/trending/python",
            ),
        ],
    )
    with patch("urllib.request.urlopen", _mock_urlopen(payload)):
        raw = _web_search(query="github trending repositories")

    data = _parse_result(raw)
    assert data["search_parameters"]["query"] == "github trending repositories"
    assert len(data["search_results"]) == 2
    assert "github.com" in data["search_results"][0]["link"]


@patch.dict("os.environ", {"SERP_API_KEY": "test-key"})
def test_best_coffee_shops_in_london_english_results():
    """Concrete request 4: best coffee shops in London with English results."""
    payload = _serpapi_payload(
        "best coffee shops in London",
        [
            _organic_result(
                1,
                "Top Coffee Shops in London",
                "A guide to the best coffee in London.",
                "https://example.com/london-coffee",
            ),
        ],
    )
    captured: dict = {}

    def _capture_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        return _mock_urlopen(payload)(req, timeout)

    with patch("urllib.request.urlopen", side_effect=_capture_urlopen):
        raw = _web_search(
            query="best coffee shops in London",
            language="en",
        )

    data = _parse_result(raw)
    assert data["search_parameters"]["language"] == "en"
    assert data["search_parameters"]["query"] == "best coffee shops in London"
    assert "London" in data["search_results"][0]["snippet"]
    assert "hl=en" in captured["url"]


@patch.dict("os.environ", {}, clear=True)
def test_missing_api_key():
    # With every free fallback engine failing too, the error names the missing key.
    with patch("orchestrator.tools.web_search._FALLBACKS", ()):
        result = _web_search(query="anything")
    assert result.startswith("error:")
    assert "SERP_API_KEY" in result


def test_searches_run_in_parallel_and_the_browser_is_the_last_resort():
    from orchestrator.tools import registry, web_search

    assert registry.parallel_safe("web_search")
    names = [name for name, _ in web_search._FALLBACKS]
    assert names[-1] == "google-chrome", names


def test_empty_query():
    with patch.dict("os.environ", {"SERP_API_KEY": "test-key"}):
        assert _web_search(query="") == "error: query is required and cannot be empty"
        assert _web_search(query="   ") == "error: query is required and cannot be empty"


@patch.dict("os.environ", {"SERP_API_KEY": "test-key"})
def test_num_results_capped_at_100():
    payload = _serpapi_payload("test", [_organic_result(1, "A", "B", "https://a.com")])
    captured: dict = {}

    def _capture_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        return _mock_urlopen(payload)(req, timeout)

    with patch("urllib.request.urlopen", side_effect=_capture_urlopen):
        raw = _web_search(query="test", num_results=500)

    data = _parse_result(raw)
    assert data["search_parameters"]["num_results"] == 100
    assert "num=100" in captured["url"]


def test_an_engine_that_ignores_the_query_is_skipped_for_the_next_one():
    """A fallback engine that answers with unrelated pages (seen live: Bing
    returning news homepages for a Python question) is a failure, so the next
    engine is used instead of passing junk on as results."""
    from orchestrator.tools import web_search

    junk = [{"title": "Latest News : Today's big news headlines", "snippet": "Breaking news, politics, cricket",
             "link": "https://www.example-news.com/latest"}]
    good = [{"title": "Python Release Python 3.15.0 | Python.org", "snippet": "the stable release of Python",
             "link": "https://www.python.org/downloads/latest/"}]
    engines = (("bing", lambda q, n: junk), ("duckduckgo", lambda q, n: good))
    with patch("orchestrator.tools.web_search._FALLBACKS", engines):
        out = json.loads(web_search._fallback_search("latest stable Python release version", 5, "no grok"))
    assert out["search_parameters"]["engine"] == "duckduckgo"
    assert out["search_results"][0]["link"].startswith("https://www.python.org")
    with patch("orchestrator.tools.web_search._FALLBACKS", engines[:1]):
        failed = web_search._fallback_search("latest stable Python release version", 5, "no grok")
    assert failed.startswith("error:") and "unrelated to the query" in failed


def test_relevance_ignores_filler_words_and_reads_links():
    from orchestrator.tools import web_search

    assert web_search._relevant("what is the latest news today", [{"title": "anything"}])  # no content words
    assert web_search._relevant("serpapi pricing", [{"title": "Plans", "link": "https://serpapi.com/pricing"}])
    assert not web_search._relevant("serpapi pricing", [{"title": "Latest news", "snippet": "today"}])
