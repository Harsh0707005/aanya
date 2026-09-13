"""Hermetic tests for image_harvest.render — gating logic + graceful
degradation. Never launches a real browser (Playwright/Chromium may not be
installed in this environment; the whole point of this module is that it
must not crash when that's true)."""

from __future__ import annotations

import builtins

import pytest

from orchestrator.image_harvest import render


def test_render_enabled_default_true(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_RENDER_ENABLED", raising=False)
    assert render.render_enabled() is True


def test_render_enabled_can_be_disabled(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_ENABLED", "0")
    assert render.render_enabled() is False


def test_max_contexts_bounded(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_MAX_CONTEXTS", "999")
    assert render.max_contexts() == 8  # hard ceiling
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_MAX_CONTEXTS", "0")
    assert render.max_contexts() == 1  # floor


def test_min_free_mb_default(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_RENDER_MIN_FREE_MB", raising=False)
    assert render.min_free_mb() == 512


def test_escalate_below_candidates_default_is_zero_kept():
    assert render.escalate_below_candidates() == 1


def test_should_escalate_zero_candidates_true(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_RENDER_ESCALATE_BELOW", raising=False)
    assert render.should_escalate(0) is True
    assert render.should_escalate(1) is False
    assert render.should_escalate(5) is False


def test_should_escalate_custom_threshold(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_ESCALATE_BELOW", "3")
    assert render.should_escalate(2) is True
    assert render.should_escalate(3) is False


# ── static-host skip list ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "host",
    [
        "en.wikipedia.org",
        "commons.wikimedia.org",
        "www.wikidata.org",
        "www.mediawiki.org",
        "fr.wikipedia.org",
    ],
)
def test_is_render_skip_host_wikimedia_family(host):
    assert render.is_render_skip_host(host) is True


def test_is_render_skip_host_false_for_arbitrary_site():
    assert render.is_render_skip_host("pib.gov.in") is False
    assert render.is_render_skip_host("") is False


def test_is_render_skip_host_extra_env(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_SKIP_HOSTS", "example.com,other.org")
    assert render.is_render_skip_host("www.example.com") is True
    assert render.is_render_skip_host("other.org") is True
    assert render.is_render_skip_host("unrelated.net") is False


# ── memory guardrail ───────────────────────────────────────────────────


def test_available_memory_mb_parses_proc_meminfo(monkeypatch, tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16000000 kB\nMemAvailable:    2048000 kB\n")

    real_open = builtins.open

    def _fake_open(path, *a, **kw):
        if path == "/proc/meminfo":
            return real_open(meminfo, *a, **kw)
        return real_open(path, *a, **kw)

    monkeypatch.setattr(builtins, "open", _fake_open)
    mb = render.available_memory_mb()
    assert mb is not None
    assert 1999 < mb < 2001


def test_available_memory_mb_returns_none_when_unreadable(monkeypatch):
    def _boom(path, *a, **kw):
        raise FileNotFoundError(path)

    monkeypatch.setattr(builtins, "open", _boom)
    assert render.available_memory_mb() is None


# ── graceful degradation when Playwright is unavailable ────────────────


def test_render_page_disabled_never_touches_service(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_ENABLED", "0")
    result = render.render_page("https://example.com")
    assert result.ok is False
    assert "disabled" in result.error


def test_render_page_reports_playwright_missing(monkeypatch):
    """Simulate Playwright not being installed (the production diagnosis) —
    render_page must degrade to ok=False, never raise."""
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_ENABLED", "1")
    monkeypatch.setattr(render, "_service", None)

    service = render._RenderService()

    async def _serve_unavailable(self):
        self._start_error = "playwright not installed: No module named 'playwright'"
        self._ready.set()

    monkeypatch.setattr(render._RenderService, "_serve", _serve_unavailable)
    monkeypatch.setattr(render, "_get_service", lambda: service)

    result = render.render_page("https://example.com", timeout_s=5.0)
    assert result.ok is False
    assert "playwright not installed" in result.error


def test_render_page_never_raises_on_internal_error(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_ENABLED", "1")

    class _BoomService:
        def render(self, *a, **kw):
            raise RuntimeError("kaboom")

    monkeypatch.setattr(render, "_get_service", lambda: _BoomService())
    result = render.render_page("https://example.com")
    assert result.ok is False
    assert "kaboom" in result.error


def test_render_budget_exhausts_and_resets(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_ENABLED", "1")
    monkeypatch.setenv("IMAGE_HARVEST_RENDER_MAX_PER_RUN", "2")
    render.reset_render_budget()

    class _FakeService:
        def render(self, *a, **kw):
            return render.RenderResult(ok=True, html="<html></html>", url="https://x")

    monkeypatch.setattr(render, "_get_service", lambda: _FakeService())
    assert render.render_page("https://a").ok is True
    assert render.render_page("https://b").ok is True
    r3 = render.render_page("https://c")
    assert r3.ok is False
    assert "budget exhausted" in r3.error
    render.reset_render_budget()
    assert render.render_page("https://d").ok is True


def test_render_result_defaults_are_falsy():
    r = render.RenderResult(ok=False)
    assert r.html == ""
    assert r.error == ""
    assert r.duration_ms == 0
