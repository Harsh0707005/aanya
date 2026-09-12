"""Tests for entity_research — hermetic mocks + one live smoke."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestrator.tools.entity_research import (
    _VALID_ACTIONS,
    _domain_recon,
    _entity_research,
    _extract_domain,
    _guess_official_domain,
    _http_get,
    _infer_entity_type,
    _normalize_identifiers,
    _rdap_lookup,
    _slugify,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fake_search_results(name: str = "Wikimedia Foundation"):
    return [
        {
            "title": f"{name} - Wikipedia",
            "snippet": (
                f"The {name} is an American 501(c)(3) nonprofit organization "
                "that hosts Wikipedia and other free knowledge projects."
            ),
            "url": "https://en.wikipedia.org/wiki/Wikimedia_Foundation",
            "source": "duckduckgo",
            "query": f'"{name}"',
        },
        {
            "title": "Home | Wikimedia Foundation",
            "snippet": (
                "The Wikimedia Foundation is the nonprofit that hosts Wikipedia "
                "and other free knowledge projects. Official site."
            ),
            "url": "https://wikimediafoundation.org/",
            "source": "bing",
            "query": f'"{name}" official website',
        },
        {
            "title": "Wikimedia Foundation - About",
            "snippet": "Founded in 2003 by Jimmy Wales and others.",
            "url": "https://wikimediafoundation.org/about/",
            "source": "duckduckgo",
            "query": f'"{name}"',
        },
    ]


@pytest.fixture()
def tmp_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out = tmp_path / "EntityResearch"
    out.mkdir()
    monkeypatch.setattr(
        "orchestrator.tools.entity_research._OUT_DIR", out
    )
    return out


# ---------------------------------------------------------------------------
# Concrete request 1 — general research capability / list_capabilities
# ---------------------------------------------------------------------------


def test_concrete_1_list_capabilities_and_research_action_available():
    """Concrete request 1: ability to surf/research people/orgs/topics."""
    raw = _entity_research(action="list_capabilities")
    assert not raw.startswith("error:")
    data = json.loads(raw)
    assert "research" in data["actions"]
    assert set(data["actions"]) == set(_VALID_ACTIONS)
    assert "DuckDuckGo HTML search" in data["free_sources_always_available"]
    assert "api_keys" in data
    # Never print secret values — only configured booleans
    for meta in data["api_keys"].values():
        assert set(meta.keys()) >= {"configured", "used_for"}
        assert isinstance(meta["configured"], bool)


def test_concrete_1_default_action_is_research(tmp_out: Path):
    """Omitting action defaults to research (general surf capability)."""
    with patch(
        "orchestrator.tools.entity_research._multi_search",
        return_value=(_fake_search_results(), []),
    ), patch(
        "orchestrator.tools.entity_research._account_hunt",
        return_value=[],
    ), patch(
        "orchestrator.tools.entity_research._domain_recon",
        return_value={"domain": "wikimedia.org", "checks": {}},
    ), patch(
        "orchestrator.tools.entity_research._check_identifiers",
        return_value={"emails": [], "phones": [], "needs_browser": [], "skipped": []},
    ):
        raw = _entity_research(name="Wikimedia Foundation", depth="skim")
    assert not raw.startswith("error:")
    assert "Entity research: Wikimedia Foundation" in raw
    assert "wikimedia" in raw.lower()
    saved = list(tmp_out.glob("*.md"))
    assert len(saved) == 1
    assert list(tmp_out.glob("*.json"))


# ---------------------------------------------------------------------------
# Concrete request 2 — Wikimedia Foundation quick profile (skim)
# ---------------------------------------------------------------------------


def test_concrete_2_wikimedia_foundation_skim_profile(tmp_out: Path):
    """Concrete request 2: research Wikimedia Foundation quick profile + sources."""
    with patch(
        "orchestrator.tools.entity_research._multi_search",
        return_value=(_fake_search_results(), []),
    ), patch(
        "orchestrator.tools.entity_research._account_hunt",
        return_value=[],
    ), patch(
        "orchestrator.tools.entity_research._domain_recon",
        return_value={
            "domain": "wikimedia.org",
            "checks": {
                "rdap": {
                    "ok": True,
                    "registrar": "Example Registrar",
                    "events": {"registration": "2003-06-20"},
                    "source": "https://rdap.org/domain/wikimedia.org",
                },
                "crtsh": {
                    "ok": True,
                    "count": 2,
                    "subdomains": ["www.wikimedia.org", "lists.wikimedia.org"],
                    "source": "https://crt.sh/?q=%.wikimedia.org",
                },
                "wayback": {
                    "ok": True,
                    "oldest": "20030620000000",
                    "newest": "20260101000000",
                    "approx_pages": 10,
                    "source": "https://web.archive.org/web/*/wikimedia.org",
                },
                "contacts": {"ok": True, "emails": [], "phones": [], "failures": []},
                "opencorporates": {"ok": True, "companies": []},
            },
        },
    ):
        raw = _entity_research(
            action="research",
            name="Wikimedia Foundation",
            entity_type="organization",
            depth="skim",
        )
    assert not raw.startswith("error:")
    assert "Wikimedia Foundation" in raw
    assert "Verified / reported facts" in raw
    assert "https://en.wikipedia.org/wiki/Wikimedia_Foundation" in raw
    assert "organization" in raw.lower()
    assert "Saved:" in raw
    # Facts carry sources
    assert "wikipedia.org" in raw or "wikimediafoundation.org" in raw


# ---------------------------------------------------------------------------
# Concrete request 3 — person dossier with breach/account OSINT
# ---------------------------------------------------------------------------


def test_concrete_3_person_dossier_includes_breach_and_accounts(tmp_out: Path):
    """Concrete request 3: who is this person — accounts + breach status."""
    person_results = [
        {
            "title": "Ada Lovelace — Biography",
            "snippet": (
                "Ada Lovelace was a mathematician. Contact often cited as "
                "ada@example.org in historical archives."
            ),
            "url": "https://example.org/ada-lovelace",
            "source": "duckduckgo",
            "query": '"Ada Lovelace"',
        },
        {
            "title": "Ada Lovelace | Britannica",
            "snippet": "English mathematician, born 1815.",
            "url": "https://www.britannica.com/biography/Ada-Lovelace",
            "source": "bing",
            "query": '"Ada Lovelace" biography',
        },
    ]
    accounts = [
        {
            "platform": "github",
            "username": "adalovelace",
            "url": "https://github.com/adalovelace",
            "classification": "possible",
            "signals": ["HTTP 200 with content"],
        },
        {
            "platform": "linkedin",
            "username": "adalovelace",
            "url": "https://www.linkedin.com/in/adalovelace",
            "classification": "needs-browser",
            "signals": ["platform blocks anonymous probing"],
        },
    ]
    id_osint = {
        "emails": [
            {
                "email": "ada@example.org",
                "hibp": {
                    "ok": True,
                    "email": "ada@example.org",
                    "breached": True,
                    "breaches": [
                        {
                            "Name": "ExampleBreach",
                            "Domain": "example.com",
                            "BreachDate": "2019-01-01",
                            "DataClasses": ["Email addresses"],
                        }
                    ],
                    "source": "hibp-api-v3",
                    "note": "breach STATUS only — no credentials retrieved",
                },
                "google_account": {
                    "ok": True,
                    "google_account_signal": "inconclusive",
                    "method": "gxlu-cookie-probe",
                },
                "intelx": {
                    "ok": False,
                    "skipped": True,
                    "reason": "INTELX_API_KEY not set — skipped",
                },
            }
        ],
        "phones": [],
        "needs_browser": [],
        "skipped": ["INTELX_API_KEY not set — skipped"],
    }

    with patch(
        "orchestrator.tools.entity_research._multi_search",
        return_value=(person_results, []),
    ), patch(
        "orchestrator.tools.entity_research._account_hunt",
        return_value=accounts,
    ), patch(
        "orchestrator.tools.entity_research._domain_recon",
        return_value={"domain": "example.org", "checks": {}},
    ), patch(
        "orchestrator.tools.entity_research._check_identifiers",
        return_value=id_osint,
    ):
        raw = _entity_research(
            action="research",
            name="Ada Lovelace",
            entity_type="person",
            depth="dossier",
            identifiers=["ada@example.org"],
            context="mathematician, England",
        )
    assert not raw.startswith("error:")
    assert "Ada Lovelace" in raw
    assert "Identifier OSINT" in raw
    assert "ExampleBreach" in raw or "breached" in raw.lower()
    assert "github.com/adalovelace" in raw
    assert "Needs signed-in browser" in raw
    assert "linkedin" in raw.lower()
    # Policy: status only, never credentials
    assert "no credentials" in raw.lower() or "STATUS only" in raw or "status only" in raw.lower()


# ---------------------------------------------------------------------------
# Additional actions (comprehensive coverage)
# ---------------------------------------------------------------------------


def test_action_account_hunt():
    fake = [
        {
            "platform": "github",
            "username": "torvalds",
            "url": "https://github.com/torvalds",
            "classification": "likely",
            "signals": ["name/username in page title"],
            "page_title": "torvalds (Linus Torvalds)",
        }
    ]
    with patch(
        "orchestrator.tools.entity_research._account_hunt",
        return_value=fake,
    ):
        raw = _entity_research(action="account_hunt", username="torvalds")
    data = json.loads(raw)
    assert data["username"] == "torvalds"
    assert data["findings"][0]["classification"] == "likely"


def test_action_domain_recon_mocked():
    fake = {
        "domain": "example.com",
        "checks": {
            "rdap": {"ok": True, "registrar": "Example", "events": {}},
            "crtsh": {"ok": True, "subdomains": ["www.example.com"], "count": 1},
            "wayback": {"ok": True, "oldest": "20000101000000", "newest": None},
            "contacts": {"ok": True, "emails": ["info@example.com"], "phones": []},
        },
    }
    with patch(
        "orchestrator.tools.entity_research._domain_recon",
        return_value=fake,
    ):
        raw = _entity_research(action="domain_recon", domain="example.com")
    data = json.loads(raw)
    assert data["domain"] == "example.com"
    assert data["checks"]["contacts"]["emails"] == ["info@example.com"]


def test_action_check_identifiers_hibp_and_skip():
    with patch(
        "orchestrator.tools.entity_research._hibp_check",
        return_value={
            "ok": False,
            "skipped": True,
            "reason": "HIBP_API_KEY not set — needs API key or browser pass",
            "needs_browser_url": "https://haveibeenpwned.com/account/a@b.co",
            "email": "a@b.co",
        },
    ), patch(
        "orchestrator.tools.entity_research._google_account_presence",
        return_value={
            "ok": True,
            "email": "a@b.co",
            "google_account_signal": "inconclusive",
            "method": "gxlu-cookie-probe",
        },
    ), patch(
        "orchestrator.tools.entity_research._intelx_search",
        return_value={
            "ok": False,
            "skipped": True,
            "reason": "INTELX_API_KEY not set — skipped",
            "term": "a@b.co",
        },
    ):
        raw = _entity_research(
            action="check_identifiers",
            identifiers=["a@b.co"],
        )
    data = json.loads(raw)
    assert data["emails"][0]["email"] == "a@b.co"
    assert data["emails"][0]["hibp"]["skipped"] is True
    assert any("HIBP" in s for s in data["skipped"])


def test_action_reverse_image_missing_local_file():
    raw = _entity_research(
        action="reverse_image",
        image="/tmp/definitely_missing_entity_research_photo_xyz.png",
    )
    assert raw.startswith("error:")
    assert "no such local image" in raw


def test_action_reverse_image_url_without_serp_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    monkeypatch.delenv("SERP_API_KEY", raising=False)
    raw = _entity_research(
        action="reverse_image",
        image="https://example.com/photo.jpg",
    )
    assert not raw.startswith("error:")
    data = json.loads(raw)
    assert data["ok"] is True
    assert data["needs_browser"]
    assert "lens.google.com" in data["needs_browser"][0]["url"]


# ---------------------------------------------------------------------------
# Edge cases / guards
# ---------------------------------------------------------------------------


def test_empty_name_errors():
    assert _entity_research(action="research", name="").startswith("error:")
    err = _entity_research(action="research", name="   ")
    assert err.startswith("error:")
    assert "name" in err.lower() and ("image" in err.lower() or "usable" in err.lower())


def test_handle_input_triggers_username_path(tmp_out: Path):
    with patch(
        "orchestrator.tools.entity_research._multi_search",
        return_value=([], ["duckduckgo: blocked"]),
    ), patch(
        "orchestrator.tools.entity_research._account_hunt",
        return_value=[
            {
                "platform": "github",
                "username": "octocat",
                "url": "https://github.com/octocat",
                "classification": "likely",
                "signals": ["name/username in page title"],
            }
        ],
    ), patch(
        "orchestrator.tools.entity_research._domain_recon",
        return_value={"domain": None, "checks": {}},
    ), patch(
        "orchestrator.tools.entity_research._check_identifiers",
        return_value={"emails": [], "phones": [], "needs_browser": [], "skipped": []},
    ):
        raw = _entity_research(action="research", name="@octocat", depth="skim")
    assert "octocat" in raw.lower()
    assert "github.com/octocat" in raw


def test_infer_entity_type_org_vs_person():
    assert _infer_entity_type("Acme Corp Inc", "") == "organization"
    assert _infer_entity_type("example.com", "") == "organization"
    assert _infer_entity_type("Jane Doe", "engineer in Berlin") == "person"


def test_normalize_identifiers_string_and_list():
    assert _normalize_identifiers("a@b.co, @user") == ["a@b.co", "@user"]
    assert _normalize_identifiers(["a@b.co", "c@d.co"]) == ["a@b.co", "c@d.co"]


def test_cancel_event_returns_cancelled(tmp_out: Path):
    ev = threading.Event()
    ev.set()
    assert _entity_research(action="research", name="Someone", cancel_event=ev) == (
        "(cancelled)"
    )


def test_unknown_action():
    assert _entity_research(action="explode").startswith("error: unknown action")


def test_slugify_and_extract_domain():
    assert "wikimedia" in _slugify("Wikimedia Foundation")
    assert _extract_domain("https://www.Example.COM/path") == "example.com"
    assert _extract_domain("not a domain") is None or "." not in (
        _extract_domain("not a domain") or ""
    )


def test_guess_official_domain_skips_social():
    results = [
        {"url": "https://linkedin.com/in/foo", "title": "x"},
        {"url": "https://wikimediafoundation.org/about", "title": "About"},
    ]
    assert _guess_official_domain("Wikimedia Foundation", results) == (
        "wikimediafoundation.org"
    )


def test_research_continues_when_local_image_missing_but_name_given(tmp_out: Path):
    with patch(
        "orchestrator.tools.entity_research._multi_search",
        return_value=(_fake_search_results("Jane Doe"), []),
    ), patch(
        "orchestrator.tools.entity_research._account_hunt",
        return_value=[],
    ), patch(
        "orchestrator.tools.entity_research._domain_recon",
        return_value={"domain": "example.com", "checks": {}},
    ):
        raw = _entity_research(
            action="research",
            name="Jane Doe",
            image="/no/such/photo.jpg",
            depth="skim",
        )
    assert not raw.startswith("error:")
    assert "no such local image" in raw.lower() or "Failures" in raw
    assert "Jane Doe" in raw


# ---------------------------------------------------------------------------
# Live smoke — stable public source (crt.sh / RDAP)
# ---------------------------------------------------------------------------


def test_live_smoke_rdap_or_crtsh_wikimedia():
    """At least one live assertion against a stable public source."""
    # Prefer RDAP (JSON, stable); fall back to Wikipedia REST.
    rdap = _rdap_lookup("wikimedia.org")
    if rdap.get("ok"):
        assert rdap.get("domain") == "wikimedia.org" or rdap.get("handle")
        assert rdap.get("source", "").startswith("https://rdap.org/")
        return

    # Direct HTTP to Wikipedia REST as alternate stable public source
    status, headers, body = _http_get(
        "https://en.wikipedia.org/api/rest_v1/page/summary/Wikimedia_Foundation",
        timeout=20,
    )
    assert status == 200, f"expected live Wikipedia summary, got HTTP {status}"
    data = json.loads(body.decode("utf-8"))
    assert "Wikimedia" in (data.get("title") or data.get("displaytitle") or "")


def test_live_smoke_wrapped_as_default_when_network_unavailable():
    """Hermetic stand-in: domain_recon wiring calls RDAP helper (mocked)."""
    with patch(
        "orchestrator.tools.entity_research._rdap_lookup",
        return_value={
            "ok": True,
            "domain": "wikimedia.org",
            "registrar": "MarkMonitor",
            "events": {"registration": "2003-06-20T00:00:00Z"},
            "source": "https://rdap.org/domain/wikimedia.org",
        },
    ), patch(
        "orchestrator.tools.entity_research._crtsh_subdomains",
        return_value={"ok": True, "subdomains": ["www.wikimedia.org"], "count": 1},
    ), patch(
        "orchestrator.tools.entity_research._wayback_stats",
        return_value={"ok": True, "oldest": "2003", "newest": "2026"},
    ), patch(
        "orchestrator.tools.entity_research._scrape_site_contacts",
        return_value={"ok": True, "emails": [], "phones": [], "failures": []},
    ), patch(
        "orchestrator.tools.entity_research._opencorporates_search",
        return_value={"ok": True, "companies": []},
    ):
        result = _domain_recon("wikimedia.org", org_name="Wikimedia Foundation")
    assert result["domain"] == "wikimedia.org"
    assert result["checks"]["rdap"]["ok"] is True
