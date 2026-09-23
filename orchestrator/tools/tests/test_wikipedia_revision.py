"""Hermetic tests for wikipedia_revision — the MediaWiki API is faked."""

from __future__ import annotations

import json

from orchestrator.tools import wikipedia_revision as wr
from orchestrator.tools import registry


def _fake_api(responses):
    calls = []

    def api(lang, params):
        calls.append((lang, dict(params)))
        for key, resp in responses:
            if all(params.get(k) == v for k, v in key.items()):
                return resp
        raise AssertionError(f"unexpected api call {params}")
    return api, calls


REV = {"query": {"pages": [{"pageid": 1, "title": "Lego", "revisions": [
    {"revid": 1128616160, "parentid": 1, "timestamp": "2022-12-21T02:02:26Z", "user": "u", "size": 77420}]}]}}


def test_timestamp_parsing_end_of_period():
    assert wr._ts("2022", True) == "2022-12-31T23:59:59Z"
    assert wr._ts("2022", False) == "2022-01-01T00:00:00Z"
    assert wr._ts("2023-06", True) == "2023-06-30T23:59:59Z"
    assert wr._ts("2024-02", True) == "2024-02-29T23:59:59Z"
    assert wr._ts("2022-12-31", True) == "2022-12-31T23:59:59Z"
    assert wr._ts("2022-12-31T10:00:00Z", True) == "2022-12-31T10:00:00Z"


def test_revision_at_returns_permanent_url(monkeypatch):
    api, calls = _fake_api([({"action": "query"}, REV)])
    monkeypatch.setattr(wr, "_api", api)
    out = json.loads(wr._wikipedia_revision("revision_at", "Lego", as_of="2022"))
    assert out["revid"] == 1128616160 and out["url"].endswith("oldid=1128616160")
    assert calls[0][1]["rvstart"] == "2022-12-31T23:59:59Z" and calls[0][1]["rvdir"] == "older"


def test_images_at_separates_article_images_from_icons(monkeypatch):
    html = ('<div><table class="infobox"><img src="/a/Logo.png" width="220" height="100"></table>'
            '<img src="/b/Brick.jpg" width="300" height="200" alt="a brick">'
            '<img src="/c/Flag.svg.png" width="23" height="15">'
            '<div class="navbox"><img src="/d/Nav.png" width="100" height="60"></div></div>')
    api, _ = _fake_api([({"action": "query"}, REV), ({"action": "parse"}, {"parse": {"text": html}})])
    monkeypatch.setattr(wr, "_api", api)
    out = wr._wikipedia_revision("images_at", "Lego", as_of="2022-12-31")
    assert "article body (width/height >= 40px, outside navboxes): 2" in out
    assert "small icons (< 40px" in out and "icons (< 40px, e.g. flags, wikidata/edit pencils): 1" in out
    assert "inside navboxes at the bottom: 1" in out
    assert "[infobox] " in out


def test_page_at_find_windows_and_truncation(monkeypatch):
    html = "<p>" + "filler " * 200 + "The ice cream rule is 10% fat.</p><p>more</p>"
    api, _ = _fake_api([({"action": "query"}, REV), ({"action": "parse"}, {"parse": {"text": html}})])
    monkeypatch.setattr(wr, "_api", api)
    out = wr._wikipedia_revision("page_at", "Lego", as_of="2020", find="ice cream")
    assert "1 occurrence(s) of 'ice cream'" in out and "10% fat" in out
    out2 = wr._wikipedia_revision("page_at", "Lego", as_of="2020", max_chars=50)
    assert "[truncated at 50" in out2


def test_count_revisions_paginates(monkeypatch):
    page1 = {"query": {"pages": [{"title": "Outer Wilds", "revisions": [{"revid": 3, "timestamp": "2019-05-01T00:00:00Z"},
                                                                       {"revid": 2, "timestamp": "2018-01-01T00:00:00Z"}]}]},
             "continue": {"rvcontinue": "x"}}
    page2 = {"query": {"pages": [{"title": "Outer Wilds", "revisions": [{"revid": 1, "timestamp": "2015-03-11T00:00:00Z"}]}]}}
    api, calls = _fake_api([({"action": "query", "rvcontinue": "x"}, page2), ({"action": "query"}, page1)])
    monkeypatch.setattr(wr, "_api", api)
    out = json.loads(wr._wikipedia_revision("count_revisions", "Outer Wilds", end="2019-05-28"))
    assert out["revisions"] == 3 and out["oldest"]["revid"] == 1 and out["newest"]["revid"] == 3
    assert calls[0][1]["rvstart"] == "2019-05-28T23:59:59Z" and "rvend" not in calls[0][1]


def test_links_at_filter(monkeypatch):
    api, _ = _fake_api([({"action": "query"}, REV),
                        ({"action": "parse"}, {"parse": {"externallinks": ["https://twitter.com/x/1", "https://example.org"]}})])
    monkeypatch.setattr(wr, "_api", api)
    out = wr._wikipedia_revision("links_at", "August 1", as_of="2023-06-30", find="twitter.com")
    assert "1 of 2 external links contain 'twitter.com'" in out


def test_errors_are_strings_not_exceptions(monkeypatch):
    assert wr._wikipedia_revision("nope", "Lego").startswith("error: unknown action")
    assert wr._wikipedia_revision("page_at", "Lego").startswith("error: page_at needs as_of")
    assert wr._wikipedia_revision("page_at", "").startswith("error: title")
    monkeypatch.setattr(wr, "_api", lambda lang, params: {"query": {"pages": [{"title": "X", "missing": True}]}})
    assert "no such page" in wr._wikipedia_revision("revision_at", "X", as_of="2020")


def test_registered():
    assert "wikipedia_revision" in registry.registered_names()
    schema = [s for s in registry.all_schemas() if s["name"] == "wikipedia_revision"][0]
    assert schema["parameters"]["required"] == ["action", "title"]
