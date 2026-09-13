"""Hermetic tests for image_harvest.discovery: the junk-host blocklist and
the broad category pool (item #1 — general population discovery, and
item #9 — drop donation/stats hosts)."""

from __future__ import annotations

import pytest

from orchestrator.image_harvest import discovery
from orchestrator.image_harvest.discovery import DiscoveryHit


# ── blocklist ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "host_or_url",
    [
        "donate.wikimedia.org",
        "https://donate.wikimedia.org/w/index.php",
        "foundation.wikimedia.org",
        "wikimediafoundation.org",
        "https://pageviews.wmcloud.org/",
        "stats.wikimedia.org",
        "meta.wikimedia.org",
    ],
)
def test_is_blocked_host_true_for_donation_and_stats_hosts(host_or_url):
    assert discovery.is_blocked_host(host_or_url) is True


@pytest.mark.parametrize(
    "host_or_url",
    [
        "commons.wikimedia.org",
        "https://commons.wikimedia.org/wiki/File:Example.jpg",
        "en.wikipedia.org",
        "pib.gov.in",
        "",
    ],
)
def test_is_blocked_host_false_for_real_content_hosts(host_or_url):
    assert discovery.is_blocked_host(host_or_url) is False


def test_is_blocked_host_env_extension(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_BLOCKED_HOSTS", "junk.example.com, other.example.org")
    assert discovery.is_blocked_host("junk.example.com") is True
    assert discovery.is_blocked_host("other.example.org") is True
    assert discovery.is_blocked_host("keep.example.net") is False


def test_expand_seeds_drops_blocked_host_hits(monkeypatch):
    """A category-traversal hit landing on a blocked host must never reach
    the frontier (previously these silently burned per-host page budget)."""

    def fake_http_get(url, params):
        if params.get("action") == "query" and params.get("generator") == "categorymembers":
            return {
                "query": {
                    "pages": {
                        "1": {
                            "title": "File:Good.jpg",
                            "ns": 6,
                            "canonicalurl": "https://commons.wikimedia.org/wiki/File:Good.jpg",
                        },
                        "2": {
                            "title": "File:Bad.jpg",
                            "ns": 6,
                            "canonicalurl": "https://donate.wikimedia.org/wiki/File:Bad.jpg",
                        },
                    }
                }
            }
        return {}

    result = discovery.expand_seeds(
        categories=["Category:Test"],
        max_pages=10,
        max_depth=0,
        http_get=fake_http_get,
    )
    urls = [h.url for h in result.hits]
    assert not any("donate.wikimedia.org" in u for u in urls)


# ── broad category pool ─────────────────────────────────────────────


def test_default_broad_categories_includes_states_cities_and_occupations():
    cats = discovery.default_broad_categories()
    assert any("Maharashtra" in c for c in cats)
    assert any("Mumbai" in c for c in cats)
    assert any("Farmers of India" in c for c in cats)
    assert all(c.startswith("Category:") for c in cats)


def test_default_broad_categories_deduplicated_and_large():
    cats = discovery.default_broad_categories()
    assert len(cats) == len(set(c.casefold() for c in cats))
    # Broad enough to actually escape the ~10-category narrow default.
    assert len(cats) > 100


def test_default_broad_categories_stable_ordering():
    a = discovery.default_broad_categories()
    b = discovery.default_broad_categories()
    assert a == b
