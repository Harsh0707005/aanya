"""The site_note tool + the browser_navigate site-memory augmentation.

Hermetic: site_memory's store functions are stubbed, so no DB is needed and
the tool's own dispatch/validation is what's under test. A separate case wires
a fake browser server to prove browser_navigate records the visit and surfaces
the recalled map on arrival.
"""

from __future__ import annotations

import orchestrator.site_memory as sm
from orchestrator import mcp_client
from orchestrator.tools import browser_mcp, registry
from orchestrator.tools.site_note import _site_note


def test_save_recall_forget_list(monkeypatch):
    saved, forgot = [], []
    monkeypatch.setattr(sm, "add", lambda h, n, kind="note", source="agent": saved.append((sm.host_of(h), n, kind)) or True)
    monkeypatch.setattr(sm, "render_map", lambda h, **k: f"MAP of {sm.host_of(h)}")
    monkeypatch.setattr(sm, "forget", lambda h, n=None: forgot.append((sm.host_of(h), n)) or 1)
    monkeypatch.setattr(sm, "known_hosts", lambda: ["www.linkedin.com"])

    out = _site_note("save", "https://www.linkedin.com/messaging/", "the inbox is at /messaging/", "page")
    assert out.startswith("Saved to your map of www.linkedin.com")
    assert saved == [("www.linkedin.com", "the inbox is at /messaging/", "page")]

    assert _site_note("recall", "www.linkedin.com") == "MAP of www.linkedin.com"
    assert "www.linkedin.com" in _site_note("list_sites")
    assert "Removed" in _site_note("forget", "www.linkedin.com", "the inbox is at /messaging/")
    assert forgot == [("www.linkedin.com", "the inbox is at /messaging/")]


def test_save_requires_site_and_note():
    assert _site_note("save", "", "x").startswith("error:")
    assert _site_note("save", "www.x.com", "").startswith("error:")
    assert _site_note("bogus").startswith("error: unknown action")


def test_registered_and_serialized():
    assert "site_note" in registry.registered_names()
    assert registry.parallel_safe("site_note") is False


class _FakeServer:
    def __init__(self):
        self.calls = []

    def call(self, name, arguments=None, timeout=None):
        self.calls.append((name, arguments or {}))
        return mcp_client.CallOutcome(text="- link \"Feed\" [ref=e1]", is_error=False)


def test_browser_navigate_records_visit_and_prepends_the_map(monkeypatch):
    browser_mcp.mount()
    monkeypatch.setattr(browser_mcp, "ensure_browser_reachable", lambda wait=15.0: None)
    monkeypatch.setattr(browser_mcp, "_server", lambda: _FakeServer())

    visited = []
    monkeypatch.setattr(sm, "note_visit", lambda url: visited.append(url))
    monkeypatch.setattr(sm, "render_map", lambda url: "Your map of www.linkedin.com: - pages seen: /messaging")

    out = registry.execute("browser_navigate", {"url": "https://www.linkedin.com/messaging/"})
    # the page was recorded (sitemap builds itself) ...
    assert visited == ["https://www.linkedin.com/messaging/"]
    # ... and the known map is surfaced on arrival, ahead of the page content.
    assert out.startswith("[site memory] Your map of www.linkedin.com")
    assert "link \"Feed\"" in out


def test_browser_navigate_without_a_map_is_unchanged(monkeypatch):
    browser_mcp.mount()
    monkeypatch.setattr(browser_mcp, "ensure_browser_reachable", lambda wait=15.0: None)
    monkeypatch.setattr(browser_mcp, "_server", lambda: _FakeServer())
    monkeypatch.setattr(sm, "note_visit", lambda url: None)
    monkeypatch.setattr(sm, "render_map", lambda url: "")
    out = registry.execute("browser_navigate", {"url": "https://brand-new-site.test/"})
    assert not out.startswith("[site memory]")
    assert "link \"Feed\"" in out
