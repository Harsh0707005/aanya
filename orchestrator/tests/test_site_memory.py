"""aanya's per-host website map (orchestrator/site_memory.py + site_note tool
+ the browser_navigate augmentation).

The property under test: once she has visited/learned a site, she recalls the
map deterministically by host — no fuzzy match, no re-crawl. DB-backed cases
use the real Postgres when DATABASE_URL is set (every row is under a probe
host and cleaned up); host/brand parsing is pure and always runs.
"""

from __future__ import annotations

import os
import uuid

import pytest

from orchestrator import site_memory as sm

requires_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set"
)


# ---------------------------------------------------------------- pure parsing

@pytest.mark.parametrize("value, expected", [
    ("https://WWW.LinkedIn.com/messaging/", "www.linkedin.com"),
    ("linkedin.com", "linkedin.com"),
    ("https://user:pw@jobs.uc.edu:443/x?y=1", "jobs.uc.edu"),
    ("  https://Example.COM  ", "example.com"),
    ("", ""),
])
def test_host_of(value, expected):
    assert sm.host_of(value) == expected


@pytest.mark.parametrize("host, brand", [
    ("www.linkedin.com", "linkedin"),
    ("linkedin.com", "linkedin"),
    ("jobs.uc.edu", "uc"),
    ("localhost", "localhost"),
])
def test_brand(host, brand):
    assert sm._brand(host) == brand


@pytest.mark.parametrize("url, path", [
    ("https://www.linkedin.com/messaging/?trk=noise", "/messaging"),
    ("https://www.linkedin.com/feed", "/feed"),
    ("https://www.linkedin.com", "/"),
    ("https://www.linkedin.com/", "/"),
])
def test_path_of_drops_query_and_normalizes(url, path):
    assert sm._path_of(url) == path


# ---------------------------------------------------------------- DB-backed

@pytest.fixture
def probe_host():
    h = f"www.sitemem-{uuid.uuid4().hex[:10]}.test"
    yield h
    sm.forget(h)


@requires_db
def test_save_recall_and_reinforce_without_duplicating(probe_host):
    assert sm.add(probe_host, "the inbox is at /messaging/", kind="page")
    assert sm.add(probe_host, "message list is .msg-s-message-list", kind="selector")
    # Re-learning the same landmark reinforces, does not duplicate.
    assert sm.add(probe_host, "the inbox is at /messaging/", kind="page")
    rows = sm.recall(probe_host)
    assert len(rows) == 2, rows
    inbox = next(r for r in rows if r["kind"] == "page")
    assert inbox["support_count"] == 2  # reinforced
    assert {r["kind"] for r in rows} == {"page", "selector"}


@requires_db
def test_case_insensitive_dedup(probe_host):
    sm.add(probe_host, "The Inbox Is At /messaging/", kind="page")
    sm.add(probe_host, "the inbox is at /messaging/", kind="page")
    assert len(sm.recall(probe_host)) == 1


@requires_db
def test_note_visit_builds_the_sitemap_automatically(probe_host):
    # This is what a browser_navigate fires — path only, query stripped.
    sm.note_visit(f"https://{probe_host}/messaging/?trk=abc")
    sm.note_visit(f"https://{probe_host}/feed/")
    sm.note_visit(f"https://{probe_host}/messaging/")  # dedups with the first
    pages = [r["note"] for r in sm.recall(probe_host) if r["kind"] == "page"]
    assert sorted(pages) == ["/feed", "/messaging"]


@requires_db
def test_render_map_groups_pages_then_landmarks(probe_host):
    sm.note_visit(f"https://{probe_host}/messaging/")
    sm.add(probe_host, "message list is .msg-s-message-list", kind="selector")
    out = sm.render_map(probe_host)
    assert probe_host in out
    assert "pages seen: /messaging" in out
    assert "[selector] message list is .msg-s-message-list" in out


@requires_db
def test_maps_for_query_matches_host_or_brand(probe_host):
    sm.add(probe_host, "the inbox is at /messaging/", kind="page")
    brand = sm._brand(probe_host)
    assert sm.maps_for_query(f"check my {brand} messages")           # brand token
    assert sm.maps_for_query(f"open {probe_host} please")            # full host
    assert not sm.maps_for_query("what is the weather in cleveland")  # unrelated


@requires_db
def test_forget_one_and_all(probe_host):
    sm.add(probe_host, "a", kind="note")
    sm.add(probe_host, "b", kind="note")
    assert sm.forget(probe_host, "a") == 1
    assert len(sm.recall(probe_host)) == 1
    assert sm.forget(probe_host) == 1   # clears the rest
    assert sm.recall(probe_host) == []


# ---------------------------------------------------------------- degrade

def test_everything_degrades_without_a_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert sm.add("www.x.test", "note") is False
    assert sm.recall("www.x.test") == []
    assert sm.render_map("www.x.test") == ""
    assert sm.maps_for_query("open www.x.test") == ""
    assert sm.known_hosts() == []
    assert sm.forget("www.x.test") == 0
    sm.note_visit("https://www.x.test/a")  # must not raise


def test_brand_matches_whole_words_and_skips_second_level_suffix():
    from orchestrator import site_memory

    assert site_memory._brand("scet.ac.in") == "scet"
    assert site_memory._brand("www.linkedin.com") == "linkedin"
    assert site_memory._has_word("check my linkedin inbox", "linkedin")
    # 'ac' must not match inside "access".
    assert not site_memory._has_word("any new access requests", "ac")
    assert not site_memory._has_word("my linkedinfoo", "linkedin")
