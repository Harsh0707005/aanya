"""Hermetic tests for image_harvest.sources (no network, injected sessions)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from orchestrator.image_harvest import namegen, sources
from orchestrator.image_harvest.sources import SourceHit


class FakeSession:
    """Minimal get_json / get / post stub keyed by URL substring + action."""

    def __init__(self, routes: dict[str, Any] | None = None):
        self.routes = routes or {}
        self.calls: list[tuple[str, dict]] = []

    def _match(self, url: str, params: dict | None) -> Any:
        params = params or {}
        self.calls.append((url, dict(params)))
        # Exact key first.
        if url in self.routes:
            val = self.routes[url]
            return val(params) if callable(val) else val
        for key, val in self.routes.items():
            if key in url:
                return val(params) if callable(val) else val
        # Action-based MediaWiki routing.
        action = params.get("action") or ""
        list_ = params.get("list") or ""
        prop = params.get("prop") or ""
        key = f"action={action}|list={list_}|prop={prop}"
        if key in self.routes:
            val = self.routes[key]
            return val(params) if callable(val) else val
        if action and f"action={action}" in self.routes:
            val = self.routes[f"action={action}"]
            return val(params) if callable(val) else val
        return {}

    def get_json(self, url: str, params: dict | None = None) -> dict:
        result = self._match(url, params)
        if isinstance(result, Exception):
            raise result
        return result if isinstance(result, dict) else {}

    def get(self, url: str, params: dict | None = None, **kwargs):
        result = self._match(url, params)
        if isinstance(result, Exception):
            raise result
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {}
        resp.json.return_value = result if isinstance(result, dict) else {}
        return resp

    def post(self, url: str, data=None, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = self.routes.get("token", {"access_token": "tok"})
        return resp


def _imageinfo_page(title: str, url: str) -> dict:
    # Distinct thumb CDN URL so tests exercise the thumb-preference path.
    thumb = url
    if "upload.wikimedia.org" in url and "/thumb/" not in url:
        # …/commons/a/ab/Name.jpg → …/thumb/a/ab/Name.jpg/1280px-Name.jpg on thumb CDN
        path = url.split("upload.wikimedia.org", 1)[-1]
        name = path.rsplit("/", 1)[-1]
        thumb = (
            "https://thumb.wikimedia.org"
            + path.replace("/wikipedia/commons/", "/wikipedia/commons/thumb/", 1)
            + f"/1280px-{name}"
        )
    return {
        "title": title,
        "imageinfo": [
            {
                "url": url,
                "thumburl": thumb,
                "mime": "image/jpeg",
                "size": 10000,
                "extmetadata": {
                    "LicenseShortName": {"value": "CC BY-SA 4.0"},
                    "Artist": {"value": "Photographer"},
                    "Credit": {"value": "Credit line"},
                },
            }
        ],
    }


# ── parsers ──────────────────────────────────────────────────────────


def test_wikidata_humans_parses_sparql_bindings():
    sess = FakeSession(
        {
            "query.wikidata.org": {
                "results": {
                    "bindings": [
                        {
                            "p": {"value": "http://www.wikidata.org/entity/Q123"},
                            "pLabel": {"value": "Test Person"},
                            "pAltLabel": {"value": "टीस्ट पर्सन, TP"},
                            "occLabel": {"value": "politician"},
                            "image": {
                                "value": "http://commons.wikimedia.org/wiki/Special:FilePath/Test.jpg"
                            },
                        }
                    ]
                }
            }
        }
    )
    seeds = sources.wikidata_humans(offset=0, limit=10, session=sess)
    assert len(seeds) == 1
    s = seeds[0]
    assert s.name == "Test Person"
    assert s.occupation == "politician"
    assert s.region == ""  # citizenship is not a region
    assert s.source == "wikidata"
    assert s.qid == "Q123"
    assert "Q123" in (s.rationale or "")
    assert "TP" in (s.rationale or "") or "टीस्ट पर्सन" in (s.rationale or "")
    assert "aliases:" in (s.rationale or "")


def test_wikidata_humans_one_seed_per_qid_strips_honorific():
    """Aliases must not become separate queue rows — one NameSeed per QID."""
    sess = FakeSession(
        {
            "query.wikidata.org": {
                "results": {
                    "bindings": [
                        {
                            "p": {
                                "value": "http://www.wikidata.org/entity/Q73181"
                            },
                            "pLabel": {"value": "Dr. Rajendra Prasad"},
                            "pAltLabel": {
                                "value": (
                                    "Dr. Rajendra Prasad, Babu Rajendra Prasad, "
                                    "Rajendra Babu, राजेन्द्र प्रसाद"
                                )
                            },
                            "occLabel": {"value": "writer"},
                            "image": {"value": ""},
                        },
                        # Same person, second occupation binding — still one seed.
                        {
                            "p": {
                                "value": "http://www.wikidata.org/entity/Q73181"
                            },
                            "pLabel": {"value": "Dr. Rajendra Prasad"},
                            "pAltLabel": {
                                "value": "Babu Rajendra Prasad, Rajendra Babu"
                            },
                            "occLabel": {"value": "politician"},
                        },
                    ]
                }
            }
        }
    )
    seeds = sources.wikidata_humans(offset=0, limit=10, session=sess)
    assert len(seeds) == 1
    s = seeds[0]
    assert s.name == "Rajendra Prasad"  # honorific stripped
    assert s.qid == "Q73181"
    assert "Q73181" in s.rationale
    assert "Dr. Rajendra Prasad" in s.rationale or "Babu Rajendra Prasad" in s.rationale
    assert s.region == ""
    assert "writer" in s.occupation and "politician" in s.occupation


def test_wikidata_humans_survives_timeout():
    sess = FakeSession({"query.wikidata.org": TimeoutError("60s")})
    # FakeSession raises Exception instances stored as values.
    sess.routes["query.wikidata.org"] = TimeoutError("slow")
    assert sources.wikidata_humans(session=sess) == []


def test_resolve_qid_none_session_uses_default(monkeypatch):
    """session=None must fall back to _default_session, not AttributeError."""
    sources._QID_CACHE.clear()
    stub = FakeSession(
        {
            "action=wbsearchentities": {
                "search": [
                    {"id": "Q1058", "description": "Indian politician"},
                ]
            }
        }
    )
    monkeypatch.setattr(sources, "_default_session", lambda rps=None: stub)
    assert sources.resolve_qid(None, "Narendra Modi") == "Q1058"
    assert sources._QID_CACHE.get("narendra modi") == "Q1058"


def test_resolve_qid_exception_does_not_poison_cache(monkeypatch):
    """An internal error must not cache None and block a later success."""
    sources._QID_CACHE.clear()
    calls = {"n": 0}

    class FlakyThenOk:
        def get_json(self, url, params=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("network blip")
            return {
                "search": [
                    {"id": "Q42", "description": "Indian writer"},
                ]
            }

    monkeypatch.setattr(sources, "_default_session", lambda rps=None: FlakyThenOk())
    assert sources.resolve_qid(None, "Some Person") is None
    assert "some person" not in sources._QID_CACHE  # miss not cached
    assert sources.resolve_qid(None, "Some Person") == "Q42"
    assert sources._QID_CACHE.get("some person") == "Q42"


def test_discover_name_still_runs_non_qid_sources_when_resolve_raises(monkeypatch):
    """QID resolution exception must not zero out commons_search/wikipedia/openverse."""
    monkeypatch.setenv(
        "IMAGE_HARVEST_NAMESEARCH_SOURCES",
        "commons_depicts,commons_search,wikipedia,openverse",
    )
    monkeypatch.setenv("IMAGE_HARVEST_NAME_HITS_PER_NAME", "10")
    monkeypatch.setattr(sources, "robots_allows", lambda *a, **k: True)
    sources._QID_CACHE.clear()

    def boom(session, name):
        raise RuntimeError("resolve exploded")

    monkeypatch.setattr(sources, "resolve_qid", boom)

    def commons(session, name, limit=40):
        return [
            SourceHit(
                url="https://upload.wikimedia.org/wikipedia/commons/a/aa.jpg",
                source="commons_search",
                person_name=name,
            )
        ]

    def wiki(session, name, limit=20):
        return [
            SourceHit(
                url="https://en.wikipedia.org/wiki/X",
                source="wikipedia",
                person_name=name,
                kind="page",
            )
        ]

    def openverse(session, name, limit=40, page=1, session_token=None):
        return [
            SourceHit(
                url="https://cdn.example.com/x.jpg",
                source="openverse",
                person_name=name,
            )
        ]

    def depicts(session, qid, name="", limit=50):
        raise AssertionError("commons_depicts must not run without a QID")

    monkeypatch.setattr(sources, "commons_name_search", commons)
    monkeypatch.setattr(sources, "wikipedia_name_images", wiki)
    monkeypatch.setattr(sources, "openverse_search", openverse)
    monkeypatch.setattr(sources, "commons_depicts", depicts)

    hits = sources.discover_name("Someone", session=FakeSession())
    srcs = {h.source for h in hits}
    assert "commons_search" in srcs
    assert "wikipedia" in srcs
    assert "openverse" in srcs
    assert "commons_depicts" not in srcs


def test_commons_name_search_and_imageinfo():
    def router(params: dict) -> dict:
        if params.get("list") == "search":
            return {
                "query": {
                    "search": [
                        {"title": "File:Mary_Kom_2012.jpg"},
                        {"title": "File:logo.svg"},  # rejected
                        {"title": "File:Some_Portrait.png"},
                    ]
                }
            }
        if params.get("prop") == "imageinfo":
            titles = (params.get("titles") or "").split("|")
            pages = {}
            for i, t in enumerate(titles):
                pages[str(i)] = _imageinfo_page(
                    t,
                    f"https://upload.wikimedia.org/wikipedia/commons/{i}/x.jpg",
                )
            return {"query": {"pages": pages}}
        return {}

    sess = FakeSession()
    sess.get_json = lambda url, params=None: router(params or {})  # type: ignore
    hits = sources.commons_name_search(sess, "Mary Kom", limit=10)
    assert hits
    assert all(h.source == "commons_search" for h in hits)
    assert all(
        "thumb.wikimedia.org" in h.url
        or "/thumb/" in h.url
        or "Special:FilePath" in h.url
        for h in hits
    )
    assert all(h.license for h in hits)


def test_commons_depicts_paginates():
    calls = {"n": 0}

    def router(params: dict) -> dict:
        if params.get("list") == "search":
            calls["n"] += 1
            if params.get("sroffset", 0) == 0:
                return {
                    "query": {"search": [{"title": "File:Depicts_One.jpg"}]},
                    "continue": {"sroffset": 1},
                }
            return {
                "query": {"search": [{"title": "File:Depicts_Two.jpg"}]},
            }
        if params.get("prop") == "imageinfo":
            titles = (params.get("titles") or "").split("|")
            pages = {
                str(i): _imageinfo_page(
                    t, f"https://upload.wikimedia.org/wikipedia/commons/{i}/d.jpg"
                )
                for i, t in enumerate(titles)
            }
            return {"query": {"pages": pages}}
        return {}

    sess = FakeSession()
    sess.get_json = lambda url, params=None: router(params or {})  # type: ignore
    hits = sources.commons_depicts(sess, "Q42", name="Ada", limit=10)
    assert len(hits) >= 2
    assert all(h.qid == "Q42" for h in hits)
    assert all(h.source == "commons_depicts" for h in hits)


def test_wikidata_person_images_p18():
    def router(params: dict) -> dict:
        if params.get("action") == "wbgetentities":
            return {
                "entities": {
                    "Q1": {
                        "labels": {"en": {"value": "Test Human"}},
                        "claims": {
                            "P18": [
                                {
                                    "mainsnak": {
                                        "datavalue": {"value": "Test_Human.jpg"}
                                    }
                                }
                            ]
                        },
                    }
                }
            }
        if params.get("prop") == "imageinfo":
            return {
                "query": {
                    "pages": {
                        "1": _imageinfo_page(
                            "File:Test_Human.jpg",
                            "https://upload.wikimedia.org/wikipedia/commons/t/th.jpg",
                        )
                    }
                }
            }
        return {}

    sess = FakeSession()
    sess.get_json = lambda url, params=None: router(params or {})  # type: ignore
    hits = sources.wikidata_person_images(sess, "Q1")
    assert len(hits) == 1
    assert hits[0].source == "wikidata_p18"
    assert (
        "thumb.wikimedia.org" in hits[0].url
        or "/thumb/" in hits[0].url
        or "Special:FilePath" in hits[0].url
    )


def test_openverse_search_parser():
    payload = {
        "results": [
            {
                "id": "abc",
                "title": "Portrait",
                "creator": "Jane Doe",
                "source": "flickr",
                "url": "https://cdn.example.com/photos/mary-kom-full.jpg",
                "thumbnail": "https://cdn.example.com/thumbs/mary-kom-1024.jpg",
                "license": "by-sa",
                "license_version": "4.0",
                "foreign_landing_url": "https://flickr.com/x",
            },
            {
                "id": "bad",
                "title": "nope",
                "url": "",
            },
        ]
    }
    sess = FakeSession({sources._OPENVERSE_API: payload})
    hits = sources.openverse_search(sess, "Mary Kom", limit=10)
    assert len(hits) == 1
    assert hits[0].source == "openverse"
    assert hits[0].license == "by-sa 4.0"
    assert hits[0].creator == "Jane Doe"
    assert "flickr.com" in hits[0].attribution
    # Prefer thumbnail over full-resolution url.
    assert hits[0].url == "https://cdn.example.com/thumbs/mary-kom-1024.jpg"


def test_openverse_falls_back_to_url_when_thumbnail_missing():
    payload = {
        "results": [
            {
                "id": "abc",
                "title": "Portrait",
                "url": "https://cdn.example.com/photos/only-full.jpg",
                "license": "by",
                "license_version": "4.0",
                "foreign_landing_url": "https://flickr.com/x",
            }
        ]
    }
    sess = FakeSession({sources._OPENVERSE_API: payload})
    hits = sources.openverse_search(sess, "Ada", limit=5)
    assert len(hits) == 1
    assert hits[0].url.endswith("only-full.jpg")


def test_openverse_removed_from_default_namesearch_sources(monkeypatch):
    # api.openverse.org confirmed unreachable (connection times out
    # entirely) via live testing 2026-09-13 — leaving it in the default
    # would stall EVERY name lookup, not just an occasional bonus call.
    monkeypatch.delenv("IMAGE_HARVEST_NAMESEARCH_SOURCES", raising=False)
    assert "openverse" not in sources.namesearch_sources()
    # Still usable via explicit override.
    monkeypatch.setenv("IMAGE_HARVEST_NAMESEARCH_SOURCES", "wikipedia,openverse")
    assert "openverse" in sources.namesearch_sources()


def test_openverse_search_uses_short_bonus_timeout_not_source_timeout():
    from orchestrator.image_harvest import fetch

    captured: dict = {}

    class _TimeoutCapturingSession:
        def get(self, url, params=None, headers=None, timeout=None):
            captured["timeout"] = timeout
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {}
            resp.json.return_value = {"results": []}
            return resp

    sources.openverse_search(_TimeoutCapturingSession(), "Ada", limit=5)
    assert captured["timeout"] == fetch.bonus_source_timeout()
    assert captured["timeout"] != sources.source_timeout()


def test_session_get_json_once_prefers_get_json_once_when_present():
    calls: list[tuple] = []

    class _Sess:
        def get_json_once(self, url, params, *, timeout=None):
            calls.append(("once", url, params, timeout))
            return {"ok": True}

        def get_json(self, url, params):
            calls.append(("retrying", url, params))
            return {"ok": False}

    data = sources._session_get_json_once(
        _Sess(), "https://x.example/api", {"q": "a"}, timeout=(1.0, 2.0)
    )
    assert data == {"ok": True}
    assert calls == [("once", "https://x.example/api", {"q": "a"}, (1.0, 2.0))]


def test_session_get_json_once_falls_back_to_get_json_for_simple_stubs():
    sess = FakeSession({"api.example": {"ok": True}})
    data = sources._session_get_json_once(sess, "https://api.example/x", {"q": "a"})
    assert data == {"ok": True}
    assert sess.calls == [("https://api.example/x", {"q": "a"})]


def test_direct_upload_url_prefers_thumburl_including_thumb_cdn():
    from orchestrator.image_harvest import discovery

    thumb = (
        "https://thumb.wikimedia.org/wikipedia/commons/thumb/d/d9/"
        "Big.jpg/1280px-Big.jpg"
    )
    orig = "https://upload.wikimedia.org/wikipedia/commons/d/d9/Big.jpg"
    assert discovery.direct_upload_url({"url": orig, "thumburl": thumb}) == thumb
    # Fallback when no thumb.
    assert discovery.direct_upload_url({"url": orig}) == orig
    assert discovery.direct_upload_url({}) == ""
    assert discovery.direct_upload_url(None) == ""


def test_direct_upload_url_same_host_thumb_path():
    from orchestrator.image_harvest import discovery

    thumb = (
        "https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/"
        "X.jpg/1280px-X.jpg"
    )
    orig = "https://upload.wikimedia.org/wikipedia/commons/a/ab/X.jpg"
    assert discovery.direct_upload_url({"url": orig, "thumburl": thumb}) == thumb


def test_p18_filepath_url_builds_special_filepath_width():
    from orchestrator.image_harvest import discovery

    url = sources.p18_filepath_url("File:Test Human.jpg", width=1280)
    assert url.startswith(
        "https://commons.wikimedia.org/wiki/Special:FilePath/"
    )
    assert "Test_Human.jpg" in url or "Test%20Human" in url or "Test_Human" in url
    assert url.endswith("?width=1280") or "?width=1280" in url
    # Also from a bare filename / existing Special:FilePath.
    u2 = discovery.commons_filepath_url(
        "https://commons.wikimedia.org/wiki/Special:FilePath/Foo_Bar.jpg"
    )
    assert "Foo_Bar.jpg" in u2
    assert "width=" in u2


def test_commons_titles_fallback_to_filepath_when_no_imageinfo(monkeypatch):
    """When imageinfo yields nothing useful, enqueue Special:FilePath?width=."""

    def empty_info(session, titles):
        return {t: {"license": "CC", "_imageinfo": {}} for t in titles}

    monkeypatch.setattr(
        "orchestrator.image_harvest.discovery._commons_file_info", empty_info
    )
    sess = FakeSession()
    hits = sources._commons_titles_from_imageinfo(
        sess, ["File:Fallback_Portrait.jpg"], person_name="Ada", source="wikidata_p18"
    )
    assert len(hits) == 1
    assert "Special:FilePath" in hits[0].url
    assert "width=" in hits[0].url
    assert hits[0].source == "wikidata_p18"


def test_archive_org_search_env_gated(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_ARCHIVE_ORG_ENABLED", raising=False)
    sess = FakeSession()
    assert sources.archive_org_search(sess, "Nehru") == []

    monkeypatch.setenv("IMAGE_HARVEST_ARCHIVE_ORG_ENABLED", "true")

    def router(url: str, params: dict) -> dict:
        if "advancedsearch" in url:
            return {
                "response": {
                    "docs": [
                        {
                            "identifier": "nehru-photos",
                            "title": "Nehru album",
                            "creator": "Archive User",
                            "licenseurl": "https://creativecommons.org/licenses/by/4.0/",
                        }
                    ]
                }
            }
        if "metadata" in url:
            return {
                "files": [
                    {"name": "readme.txt"},
                    {"name": "portrait.jpg", "size": "50000"},
                ]
            }
        return {}

    sess = FakeSession()
    sess.get_json = lambda url, params=None: router(url, params or {})  # type: ignore
    hits = sources.archive_org_search(sess, "Nehru", limit=5)
    assert len(hits) == 1
    assert hits[0].source == "archive_org"
    assert hits[0].url.endswith("portrait.jpg")


def test_resolve_qid_prefers_indian_human():
    sess = FakeSession(
        {
            "action=wbsearchentities": {
                "search": [
                    {
                        "id": "Q999",
                        "description": "American actor",
                    },
                    {
                        "id": "Q42",
                        "description": "Indian politician",
                    },
                ]
            }
        }
    )
    sources._QID_CACHE.clear()
    assert sources.resolve_qid(sess, "Some Name") == "Q42"


def test_discover_name_dedupes_caps_and_survives_source_error(monkeypatch):
    monkeypatch.setenv(
        "IMAGE_HARVEST_NAMESEARCH_SOURCES",
        "commons_search,openverse,wikipedia",
    )
    monkeypatch.setenv("IMAGE_HARVEST_NAME_HITS_PER_NAME", "3")
    monkeypatch.setattr(sources, "robots_allows", lambda *a, **k: True)
    monkeypatch.setattr(sources, "resolve_qid", lambda *a, **k: None)

    url_a = "https://upload.wikimedia.org/wikipedia/commons/a/aa.jpg"
    url_b = "https://cdn.example.com/b.jpg"
    url_dup = url_a  # same as commons — should dedupe

    def commons(session, name, limit=40):
        return [
            SourceHit(url=url_a, source="commons_search", person_name=name),
            SourceHit(url=url_b, source="commons_search", person_name=name),
        ]

    def openverse(session, name, limit=40, page=1, session_token=None):
        raise RuntimeError("openverse down")

    def wiki(session, name, limit=20):
        return [
            SourceHit(url=url_dup, source="wikipedia", person_name=name, kind="file"),
            SourceHit(
                url="https://en.wikipedia.org/wiki/Mary_Kom",
                source="wikipedia",
                person_name=name,
                kind="page",
            ),
        ]

    monkeypatch.setattr(sources, "commons_name_search", commons)
    monkeypatch.setattr(sources, "openverse_search", openverse)
    monkeypatch.setattr(sources, "wikipedia_name_images", wiki)

    hits = sources.discover_name("Mary Kom", session=FakeSession())
    assert len(hits) <= 3
    urls = [h.url for h in hits]
    assert len(urls) == len(set(urls))
    # Openverse raised — other sources still contributed.
    assert any("upload.wikimedia.org" in u for u in urls)


def test_discover_name_docstring_present():
    assert sources.discover_name.__doc__
    assert "Openverse" in sources.discover_name.__doc__ or "openverse" in (
        sources.discover_name.__doc__ or ""
    ).lower()


# ── schema guard ─────────────────────────────────────────────────────


_FORBIDDEN_SQL = [
    # Explicit foreign-schema / foreign-table SQL shapes.
    re.compile(
        r"(?i)\b(?:FROM|INTO|JOIN|UPDATE|TABLE|REFERENCES)\s+"
        r"(?:ONLY\s+)?(?!image_harvest\.)(?:memories|exchanges|conversations|"
        r"conversation_exchanges|meetings|entities|entity_aliases|relations|"
        r"episodes|procedures|actions|schedules|workflows|tasks|projects|"
        r"watchers|watcher_events)\b"
    ),
    re.compile(
        r"(?i)\b(?:memory|memories|tasks|schedules|workflows|conversations|"
        r"auth)\.[a-z_][a-z0-9_]*\b"
    ),
]


def test_schema_guard_new_modules_only_touch_image_harvest():
    """Grep new modules' SQL: only the ``image_harvest`` schema (or public ext)."""
    root = Path(__file__).resolve().parents[2] / "image_harvest"
    offenders: list[str] = []

    for fname in ("namegen.py", "sources.py", "store.py", "loop.py"):
        path = root / fname
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for pat in _FORBIDDEN_SQL:
            for m in pat.finditer(text):
                offenders.append(f"{fname}: {m.group(0)!r}")

    store = (root / "store.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS image_harvest.name_seeds" in store
    assert "CREATE TABLE IF NOT EXISTS image_harvest.loop_state" in store

    # Every DML/DDL mention of the new tables must be image_harvest-qualified.
    for needle in ("name_seeds", "loop_state"):
        for m in re.finditer(
            rf"(?i)\b(?:FROM|INTO|UPDATE|JOIN|TABLE|REFERENCES)\s+"
            rf"(?:ONLY\s+)?([a-z_][a-z0-9_]*\.)?{needle}\b",
            store,
        ):
            schema = (m.group(1) or "").rstrip(".")
            if schema != "image_harvest":
                offenders.append(
                    f"store.py: {needle} not image_harvest-qualified: {m.group(0)!r}"
                )

    assert not offenders, "schema guard failed:\n" + "\n".join(offenders)


def test_namegen_lists_are_sized():
    assert len(namegen._MALE_FIRST) >= 140
    assert len(namegen._FEMALE_FIRST) >= 140
    total_surnames = sum(len(v) for v in namegen._SURNAMES_BY_REGION.values())
    assert total_surnames >= 200
    assert len(namegen._REGIONS) >= 10
