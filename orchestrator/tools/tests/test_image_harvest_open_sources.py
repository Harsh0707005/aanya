"""Hermetic tests for image_harvest.open_sources (no network, injected sessions)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from orchestrator.image_harvest import open_sources


class FakeSession:
    """Minimal get_json stub keyed by URL substring."""

    def __init__(self, routes: dict[str, Any] | None = None):
        self.routes = routes or {}
        self.calls: list[tuple[str, dict]] = []

    def get_json(self, url: str, params: dict | None = None) -> dict:
        params = params or {}
        self.calls.append((url, dict(params)))
        for key, val in self.routes.items():
            if key in url:
                return val(params) if callable(val) else val
        return {}


# ── Met Museum ───────────────────────────────────────────────────────


def test_met_museum_search_filters_and_maps_fields(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_MET_MUSEUM_ENABLED", raising=False)
    sess = FakeSession(
        {
            "search": {"objectIDs": [1, 2, 3]},
            "objects/1": {
                "primaryImageSmall": "https://images.metmuseum.org/1.jpg",
                "title": "Portrait of a Farmer",
                "artistDisplayName": "Unknown",
                "creditLine": "Gift of X",
                "isPublicDomain": True,
                "objectURL": "https://www.metmuseum.org/art/collection/search/1",
            },
            "objects/2": {"primaryImage": "", "isPublicDomain": True},  # no image → dropped
            "objects/3": {
                "primaryImageSmall": "https://images.metmuseum.org/3.jpg",
                "title": "Street scene",
                "isPublicDomain": False,
            },
        }
    )
    hits = open_sources.met_museum_search(sess, "India farmer", limit=10)
    assert len(hits) == 2
    assert hits[0].url == "https://images.metmuseum.org/1.jpg"
    assert hits[0].source == "met_museum"
    assert hits[0].license == "Public Domain"
    assert hits[1].license == ""


def test_met_museum_disabled_returns_empty(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_MET_MUSEUM_ENABLED", "0")
    sess = FakeSession({"search": {"objectIDs": [1]}})
    assert open_sources.met_museum_search(sess, "India", limit=5) == []
    assert sess.calls == []


def test_met_museum_empty_query_returns_empty():
    assert open_sources.met_museum_search(FakeSession(), "  ", limit=5) == []


# ── Europeana (key-gated) ────────────────────────────────────────────


def test_europeana_skips_without_key(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_EUROPEANA_API_KEY", raising=False)
    sess = FakeSession({"search.json": {"items": [{"edmPreview": ["x"]}]}})
    assert open_sources.europeana_search(sess, "farmers", limit=5) == []
    assert sess.calls == []


def test_europeana_parses_results_with_key(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_EUROPEANA_API_KEY", "testkey")
    sess = FakeSession(
        {
            "search.json": {
                "items": [
                    {
                        "edmPreview": ["https://example.eu/img1.jpg"],
                        "title": ["Farmers market"],
                        "rights": ["http://creativecommons.org/publicdomain/mark/1.0/"],
                        "guid": "https://europeana.eu/item/1",
                        "dataProvider": ["Some Archive"],
                    }
                ]
            }
        }
    )
    hits = open_sources.europeana_search(sess, "farmers", limit=5)
    assert len(hits) == 1
    assert hits[0].url == "https://example.eu/img1.jpg"
    assert hits[0].source == "europeana"
    assert hits[0].credit == "Some Archive"


# ── PICRYL ───────────────────────────────────────────────────────────


def test_picryl_disabled_by_default(monkeypatch):
    # Flipped default True -> False 2026-09-13: api.picryl.com was confirmed
    # dead (connection fails entirely) via live curl testing.
    monkeypatch.delenv("IMAGE_HARVEST_PICRYL_ENABLED", raising=False)
    sess = FakeSession({"picryl.com/search": {"rows": [{"thumbnail": "x"}]}})
    assert open_sources.picryl_search(sess, "x", limit=5) == []
    assert sess.calls == []


def test_picryl_search_parses_rows_when_explicitly_enabled(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_PICRYL_ENABLED", "true")
    sess = FakeSession(
        {
            "picryl.com/search": {
                "rows": [
                    {"thumbnail": "https://picryl.com/t/1.jpg", "title": "Village market", "key": "abc"},
                    {"title": "no image here"},
                ]
            }
        }
    )
    hits = open_sources.picryl_search(sess, "village market India", limit=10)
    assert len(hits) == 1
    assert hits[0].url == "https://picryl.com/t/1.jpg"
    assert hits[0].source == "picryl"
    assert hits[0].attribution == "https://picryl.com/media/abc"


def test_picryl_disabled(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_PICRYL_ENABLED", "false")
    sess = FakeSession({"search": {"rows": [{"thumbnail": "x"}]}})
    assert open_sources.picryl_search(sess, "x", limit=5) == []


# ── Smithsonian (key-gated) ──────────────────────────────────────────


def test_smithsonian_skips_without_key(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_SMITHSONIAN_API_KEY", raising=False)
    assert open_sources.smithsonian_search(FakeSession(), "textile", limit=5) == []


def test_smithsonian_parses_media_with_key(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_SMITHSONIAN_API_KEY", "testkey")
    sess = FakeSession(
        {
            "api.si.edu": {
                "response": {
                    "rows": [
                        {
                            "title": "Weaver at work",
                            "content": {
                                "descriptiveNonRepeating": {
                                    "online_media": {
                                        "media": [
                                            {
                                                "type": "Images",
                                                "resources": [
                                                    {"url": "https://ids.si.edu/ids/deliveryService?id=1"}
                                                ],
                                            }
                                        ]
                                    },
                                    "record_link": "https://si.edu/object/1",
                                    "unit_code": "NMAH",
                                }
                            },
                        }
                    ]
                }
            }
        }
    )
    hits = open_sources.smithsonian_search(sess, "weaver", limit=5)
    assert len(hits) == 1
    assert hits[0].url == "https://ids.si.edu/ids/deliveryService?id=1"
    assert hits[0].source == "smithsonian"
    assert hits[0].credit == "NMAH"


# ── NYPL (key-gated) ─────────────────────────────────────────────────


def test_nypl_skips_without_key(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_NYPL_API_KEY", raising=False)
    assert open_sources.nypl_search(FakeSession(), "street vendors", limit=5) == []


def test_nypl_parses_results_with_key(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_NYPL_API_KEY", "testkey")

    class _NyplSession:
        def get(self, url, params=None, headers=None, timeout=None):
            resp = MagicMock()
            resp.json.return_value = {
                "nyplAPI": {
                    "response": {
                        "result": [
                            {"imageID": "12345", "uuid": "uuid-1", "title": "Market day"}
                        ]
                    }
                }
            }
            return resp

    hits = open_sources.nypl_search(_NyplSession(), "market", limit=5)
    assert len(hits) == 1
    assert "12345" in hits[0].url
    assert hits[0].source == "nypl"


# ── Flickr Commons (key-gated, public-domain only) ───────────────────


def test_flickr_commons_skips_without_key(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_FLICKR_API_KEY", raising=False)
    assert open_sources.flickr_commons_search(FakeSession(), "farmers", limit=5) == []


def test_flickr_commons_always_sets_is_commons(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_FLICKR_API_KEY", "testkey")
    sess = FakeSession(
        {
            "flickr.com": {
                "stat": "ok",
                "photos": {
                    "photo": [
                        {
                            "id": "999",
                            "owner": "12@N00",
                            "title": "Old market",
                            "url_m": "https://live.staticflickr.com/999.jpg",
                            "ownername": "Public Archive",
                        }
                    ]
                },
            }
        }
    )
    open_sources.flickr_commons_search(sess, "market", limit=5)
    assert sess.calls, "expected a request"
    _, params = sess.calls[0]
    assert params.get("is_commons") == 1


def test_flickr_commons_parses_hits(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_FLICKR_API_KEY", "testkey")
    sess = FakeSession(
        {
            "flickr.com": {
                "stat": "ok",
                "photos": {
                    "photo": [
                        {
                            "id": "999",
                            "owner": "12@N00",
                            "title": "Old market",
                            "url_m": "https://live.staticflickr.com/999.jpg",
                            "ownername": "Public Archive",
                        }
                    ]
                },
            }
        }
    )
    hits = open_sources.flickr_commons_search(sess, "market", limit=5)
    assert len(hits) == 1
    assert hits[0].source == "flickr_commons"
    assert "No known copyright" in hits[0].license


# ── discover_query orchestrator ──────────────────────────────────────


def test_discover_query_fans_out_across_sources(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_EUROPEANA_API_KEY", "k")
    calls = []

    def _fake_met(session, query, limit):
        calls.append("met")
        return [_hit("met_museum", "https://a.example/1.jpg")]

    def _fake_picryl(session, query, limit):
        calls.append("picryl")
        return [_hit("picryl", "https://b.example/2.jpg")]

    monkeypatch.setattr(open_sources, "_SOURCE_FNS", {"met_museum": _fake_met, "picryl": _fake_picryl})
    hits = open_sources.discover_query("farmers of india", sources=["met_museum", "picryl"])
    assert sorted(calls) == ["met", "picryl"]
    assert len(hits) == 2


def test_discover_query_dedupes_by_url(monkeypatch):
    def _fake_a(session, query, limit):
        return [_hit("a", "https://dup.example/x.jpg")]

    def _fake_b(session, query, limit):
        return [_hit("b", "https://dup.example/x.jpg")]

    monkeypatch.setattr(open_sources, "_SOURCE_FNS", {"a": _fake_a, "b": _fake_b})
    hits = open_sources.discover_query("x", sources=["a", "b"])
    assert len(hits) == 1


def test_discover_query_empty_query_returns_empty():
    assert open_sources.discover_query("") == []


def test_discover_query_one_source_failing_does_not_abort_others(monkeypatch):
    def _boom(session, query, limit):
        raise RuntimeError("network down")

    def _ok(session, query, limit):
        return [_hit("ok", "https://ok.example/1.jpg")]

    monkeypatch.setattr(open_sources, "_SOURCE_FNS", {"boom": _boom, "ok": _ok})
    hits = open_sources.discover_query("x", sources=["boom", "ok"])
    assert len(hits) == 1
    assert hits[0].source == "ok"


def _hit(source: str, url: str):
    from orchestrator.image_harvest.sources import SourceHit

    return SourceHit(url=url, source=source, seed="x")


def test_keep_rejects_blocked_hosts():
    assert not open_sources._keep("https://donate.wikimedia.org/x.jpg")
    assert not open_sources._keep("")
    assert not open_sources._keep("not-a-url")
    assert open_sources._keep("https://images.metmuseum.org/x.jpg")


# ── explicit enablement visibility (task 2b) ──────────────────────────


def test_log_enablement_once_reports_active_and_skipped(monkeypatch):
    monkeypatch.setattr(open_sources, "_enablement_logged", False)
    monkeypatch.delenv("IMAGE_HARVEST_MET_MUSEUM_ENABLED", raising=False)
    monkeypatch.delenv("IMAGE_HARVEST_PICRYL_ENABLED", raising=False)
    monkeypatch.delenv("IMAGE_HARVEST_EUROPEANA_API_KEY", raising=False)
    monkeypatch.delenv("IMAGE_HARVEST_SMITHSONIAN_API_KEY", raising=False)
    monkeypatch.delenv("IMAGE_HARVEST_NYPL_API_KEY", raising=False)
    monkeypatch.delenv("IMAGE_HARVEST_FLICKR_API_KEY", raising=False)
    lines: list[str] = []
    monkeypatch.setattr(open_sources, "_log", lambda msg: lines.append(msg))

    open_sources.log_enablement_once()

    assert len(lines) == 1
    line = lines[0]
    assert "met_museum" in line.split("skipped:")[0]
    for src in ("picryl", "europeana", "smithsonian", "nypl", "flickr_commons"):
        assert src in line.split("skipped:")[1]
    assert "picryl (disabled)" in line
    assert "europeana (missing API key)" in line


def test_log_enablement_once_only_logs_once_per_process(monkeypatch):
    monkeypatch.setattr(open_sources, "_enablement_logged", False)
    calls = []
    monkeypatch.setattr(open_sources, "_log", lambda msg: calls.append(msg))
    open_sources.log_enablement_once()
    open_sources.log_enablement_once()
    assert len(calls) == 1


def test_log_enablement_once_reflects_key_when_set(monkeypatch):
    monkeypatch.setattr(open_sources, "_enablement_logged", False)
    monkeypatch.setenv("IMAGE_HARVEST_EUROPEANA_API_KEY", "k")
    lines: list[str] = []
    monkeypatch.setattr(open_sources, "_log", lambda msg: lines.append(msg))
    open_sources.log_enablement_once()
    assert "europeana" in lines[0].split("skipped:")[0]


def test_discover_query_triggers_enablement_log_once(monkeypatch):
    monkeypatch.setattr(open_sources, "_enablement_logged", False)
    calls = []
    monkeypatch.setattr(open_sources, "_log", lambda msg: calls.append(msg))
    monkeypatch.setattr(open_sources, "_SOURCE_FNS", {"met_museum": lambda *a, **k: []})
    open_sources.discover_query("x", sources=["met_museum"])
    open_sources.discover_query("y", sources=["met_museum"])
    assert len(calls) == 1
