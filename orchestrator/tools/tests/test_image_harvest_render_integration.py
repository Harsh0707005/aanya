"""Integration tests for the Playwright render-escalation gate wired into
HarvestRunner._process_url (item #5). Never launches a real browser —
``render.render_page`` is monkeypatched throughout; these tests verify the
GATING and MERGE logic around it (when it's called, when it isn't, and
that a new candidate it finds actually gets ingested and render_mode is
persisted correctly), which is exactly the part that's easy to get wrong."""

from __future__ import annotations

import io

import pytest

from orchestrator.image_harvest import extract, fetch, filters, render
from orchestrator.image_harvest import runner as harvest_runner
from orchestrator.image_harvest import sink
from orchestrator.image_harvest import store as harvest_store


def _tiny_png(size: int = 120) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (size, size), color=(120, 60, 30)).save(buf, format="PNG")
    return buf.getvalue()


class _StaticFetcher:
    """Returns a fixed HTML page with NO <img> tags — the JS-shell signature
    that should trigger render escalation."""

    def __init__(self, html: bytes = b"<html><title>Empty shell</title><body></body></html>"):
        self.html = html
        self.fetched_urls: list[str] = []

    def fetch(self, url, **kwargs):
        self.fetched_urls.append(url)
        return fetch.FetchResult(
            ok=True, status_code=200, url=url, content=self.html, content_type="text/html"
        )

    def fetch_image(self, url, **kwargs):
        raise AssertionError("fetch_image should not be called — candidate carries data_bytes")


def _patch_common_store(monkeypatch, *, page_id: int = 1):
    monkeypatch.setattr(harvest_store, "upsert_page", lambda *a, **k: page_id)
    monkeypatch.setattr(harvest_store, "upsert_visit", lambda *a, **k: None)
    monkeypatch.setattr(harvest_store, "image_exists", lambda sha: False)
    monkeypatch.setattr(harvest_store, "upsert_image", lambda **k: None)
    monkeypatch.setattr(harvest_store, "update_image_analysis", lambda *a, **k: True)
    monkeypatch.setattr(harvest_store, "upsert_occurrence", lambda **k: None)


def _row(url="https://example.org/gallery"):
    return {
        "id": 1,
        "url": url,
        "host": "example.org",
        "depth": 0,
        "attempts": 1,
        "seed": None,
        "seed_category": None,
        "discovery_source": None,
        "license": None,
        "attribution": None,
        "creator": None,
        "credit": None,
    }


def test_render_escalation_skipped_when_static_extraction_found_candidates(monkeypatch, tmp_path):
    """The fast path: HTTP already found real images — never touch the browser."""
    html = (
        b"<html><title>Gallery</title><body>"
        b'<img src="https://example.org/photo.jpg" width="200" height="200" alt="portrait">'
        b"</body></html>"
    )
    fetcher = _StaticFetcher(html=html)
    _patch_common_store(monkeypatch)

    render_calls = []
    monkeypatch.setattr(render, "render_enabled", lambda: True)
    monkeypatch.setattr(
        render,
        "render_page",
        lambda *a, **k: render_calls.append(1) or render.RenderResult(ok=False),
    )
    # Real extraction finds one candidate for this HTML — but fetch_image
    # would be needed to actually ingest it, and we only care that render
    # was never attempted, so make the real fetch_image a safe no-op.
    monkeypatch.setattr(
        fetcher,
        "fetch_image",
        lambda url, **k: fetch.FetchResult(
            ok=True, status_code=200, url=url, content=_tiny_png(), content_type="image/jpeg"
        ),
    )

    hr = harvest_runner.HarvestRunner(storage=sink.LocalStorage(tmp_path), fetcher=fetcher)
    hr._process_url(
        1, _row(), scope="page", include_pattern=None, exclude_pattern=None,
        seed="", depth_cap=0, force=False, page_cap=10,
    )
    assert render_calls == []
    assert hr.stats["render_attempts"] == 0


def test_render_escalation_skipped_for_wikimedia_host(monkeypatch, tmp_path):
    """Zero candidates on a Wikimedia host must NOT escalate (server-rendered
    by construction — see render.is_render_skip_host)."""
    fetcher = _StaticFetcher()
    _patch_common_store(monkeypatch)
    render_calls = []
    monkeypatch.setattr(render, "render_enabled", lambda: True)
    monkeypatch.setattr(render, "render_page", lambda *a, **k: render_calls.append(1))

    hr = harvest_runner.HarvestRunner(storage=sink.LocalStorage(tmp_path), fetcher=fetcher)
    row = _row(url="https://en.wikipedia.org/wiki/Some_disambiguation_page")
    row["host"] = "en.wikipedia.org"
    hr._process_url(
        1, row, scope="page", include_pattern=None, exclude_pattern=None,
        seed="", depth_cap=0, force=False, page_cap=10,
    )
    assert render_calls == []


def test_render_escalation_disabled_via_env(monkeypatch, tmp_path):
    fetcher = _StaticFetcher()
    _patch_common_store(monkeypatch)
    render_calls = []
    monkeypatch.setattr(render, "render_enabled", lambda: False)
    monkeypatch.setattr(render, "render_page", lambda *a, **k: render_calls.append(1))

    hr = harvest_runner.HarvestRunner(storage=sink.LocalStorage(tmp_path), fetcher=fetcher)
    hr._process_url(
        1, _row(), scope="page", include_pattern=None, exclude_pattern=None,
        seed="", depth_cap=0, force=False, page_cap=10,
    )
    assert render_calls == []
    assert hr.stats["render_attempts"] == 0


def test_render_escalation_finds_and_ingests_new_candidate(monkeypatch, tmp_path):
    """The real payoff path: HTTP found nothing, the render fallback finds a
    real image, and it actually gets ingested with render_mode='js'."""
    fetcher = _StaticFetcher()
    _patch_common_store(monkeypatch)

    upserted_pages = []
    monkeypatch.setattr(
        harvest_store,
        "upsert_page",
        lambda url, **k: upserted_pages.append(k) or 1,
    )
    upserted_images = []
    monkeypatch.setattr(
        harvest_store, "upsert_image", lambda **k: upserted_images.append(k)
    )

    monkeypatch.setattr(render, "render_enabled", lambda: True)
    monkeypatch.setattr(render, "should_escalate", lambda kept: kept == 0)
    monkeypatch.setattr(render, "is_render_skip_host", lambda host: False)
    monkeypatch.setattr(
        render,
        "render_page",
        lambda url, **k: render.RenderResult(
            ok=True,
            html=(
                '<html><title>JS gallery</title><body>'
                '<img src="https://example.org/rendered.jpg" width="200" height="200" '
                'alt="market vendor">'
                "</body></html>"
            ),
            url=url,
        ),
    )
    monkeypatch.setattr(
        fetcher,
        "fetch_image",
        lambda url, **k: fetch.FetchResult(
            ok=True, status_code=200, url=url, content=_tiny_png(), content_type="image/jpeg"
        ),
    )

    hr = harvest_runner.HarvestRunner(storage=sink.LocalStorage(tmp_path), fetcher=fetcher)
    hr._process_url(
        1, _row(), scope="page", include_pattern=None, exclude_pattern=None,
        seed="", depth_cap=0, force=False, page_cap=10,
    )

    assert hr.stats["render_attempts"] == 1
    assert hr.stats["render_used"] == 1
    assert hr.stats["render_candidates"] == 1
    assert hr.stats["rendered_pages"] == 1
    assert hr.stats["candidates_kept"] == 1
    assert len(upserted_images) == 1
    # render_mode/js_heavy persisted on the FINAL upsert_page call.
    assert upserted_pages[-1].get("render_mode") == "js"
    assert upserted_pages[-1].get("js_heavy") is True


def test_render_escalation_records_error_when_render_fails(monkeypatch, tmp_path):
    fetcher = _StaticFetcher()
    _patch_common_store(monkeypatch)
    monkeypatch.setattr(render, "render_enabled", lambda: True)
    monkeypatch.setattr(render, "should_escalate", lambda kept: kept == 0)
    monkeypatch.setattr(render, "is_render_skip_host", lambda host: False)
    monkeypatch.setattr(
        render, "render_page", lambda url, **k: render.RenderResult(ok=False, error="chromium launch failed")
    )

    hr = harvest_runner.HarvestRunner(storage=sink.LocalStorage(tmp_path), fetcher=fetcher)
    hr._process_url(
        1, _row(), scope="page", include_pattern=None, exclude_pattern=None,
        seed="", depth_cap=0, force=False, page_cap=10,
    )
    assert hr.stats["render_attempts"] == 1
    assert hr.stats["render_errors"] == 1
    assert hr.stats["render_used"] == 0
    assert hr.stats["http_only_pages"] == 1
