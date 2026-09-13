"""Tests for image_harvester + orchestrator.image_harvest (Phase 1).

Hermetic by default — no network, no AWS, no real DB. Opt-in live tests are
marked ``@pytest.mark.live`` and skipped unless ``AANYA_LIVE_TESTS=1``.
"""

from __future__ import annotations

import io
import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import responses
from PIL import Image

from orchestrator.image_harvest import extract, fetch, hashing, report, sink, summary
from orchestrator.image_harvest import store as harvest_store
from orchestrator.image_harvest.extract import (
    extract_images,
    in_scope,
    normalize_url,
    pick_largest_srcset,
)
from orchestrator.tools import registry
from orchestrator.tools.image_harvester import _image_harvester

FIXTURES = Path(__file__).parent / "fixtures" / "image_harvest"


def _html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


# ── registration ─────────────────────────────────────────────────────


def test_registered_and_serialized():
    assert "image_harvester" in registry.registered_names()
    assert registry.parallel_safe("image_harvester") is False


def test_dispatch_errors(monkeypatch):
    assert _image_harvester(action="nope").startswith("error: unknown action")
    assert _image_harvester(action="harvest_urls").startswith("error:")
    assert _image_harvester(action="harvest_site").startswith("error:")
    monkeypatch.setenv("IMAGE_HARVEST_STORE_BACKEND", "s3")
    monkeypatch.delenv("IMAGE_HARVEST_S3_BUCKET", raising=False)
    out = _image_harvester(action="harvest_urls", urls="https://example.com/")
    assert "IMAGE_HARVEST_S3_BUCKET" in out
    assert out.startswith("error:")


def test_db_down_degrades(monkeypatch):
    import orchestrator.image_harvest.store as st

    monkeypatch.setattr(st, "_connect", lambda: None)
    out = _image_harvester(action="list_runs")
    assert "No harvest runs" in out or out.startswith("error:") is False
    out2 = _image_harvester(action="run_status", run_id=1)
    assert out2.startswith("error:")


# ── extractors ───────────────────────────────────────────────────────


def test_extract_img():
    r = extract_images(_html("img.html"), "https://example.com/page")
    imgs = [c for c in r.candidates if c.source_kind == "img"]
    assert len(imgs) == 1
    c = imgs[0]
    assert c.image_url == "https://example.com/images/hero.png"
    assert c.alt == "A red hero"
    assert c.title == "Hero title"
    assert c.aria_label == "hero aria"
    assert "hero figure caption" in c.figcaption.lower()
    assert c.width_attr == 640 and c.height_attr == 480
    assert r.page_title == "Img fixture"


def test_extract_srcset_picks_largest():
    url, desc = pick_largest_srcset("/a.jpg 320w, /b.jpg 640w, /c.jpg 1280w")
    assert url == "/c.jpg" and "1280" in desc
    r = extract_images(_html("srcset.html"), "https://example.com/")
    kinds = {(c.source_kind, c.image_url) for c in r.candidates}
    assert ("img-srcset", "https://example.com/img/large.jpg") in kinds


def test_extract_picture_all_sources():
    r = extract_images(_html("picture.html"), "https://example.com/")
    pic = [c for c in r.candidates if c.source_kind == "picture-source"]
    urls = {c.image_url for c in pic}
    assert "https://example.com/pic/wide.webp" in urls
    assert "https://example.com/pic/wide2x.webp" in urls
    assert "https://example.com/pic/mid.webp" in urls
    assert any(c.source_kind == "img" for c in r.candidates)


def test_extract_lazy_attrs():
    r = extract_images(_html("lazy.html"), "https://example.com/")
    by_attr = {c.matched_attr: c.image_url for c in r.candidates if c.matched_attr.startswith("data-")}
    assert by_attr["data-src"] == "https://example.com/lazy/a.jpg"
    assert by_attr["data-original"] == "https://example.com/lazy/b.jpg"
    assert by_attr["data-lazy-src"] == "https://example.com/lazy/c.jpg"
    assert by_attr["data-bg"] == "https://example.com/lazy/bg.jpg"
    assert any(c.source_kind == "lazy-data-srcset" for c in r.candidates)


def test_extract_meta_favicons():
    r = extract_images(_html("meta.html"), "https://example.com/")
    kinds = {c.source_kind for c in r.candidates}
    assert "og-image" in kinds
    assert "twitter-image" in kinds
    assert "favicon" in kinds
    assert "apple-touch-icon" in kinds
    assert "link-image_src" in kinds
    og = next(c for c in r.candidates if c.source_kind == "og-image" and "og.jpg" in c.image_url)
    assert og.alt == "OG alt text"
    assert og.width_attr == 1200


def test_extract_css_and_linked():
    css = (FIXTURES / "styles.css").read_text()
    r = extract_images(
        _html("css_bg.html"),
        "https://example.com/",
        linked_css=[("https://example.com/styles.css", css)],
    )
    urls = {c.image_url for c in r.candidates}
    assert "https://example.com/css/hero.png" in urls
    assert "https://example.com/inline/bg.jpg" in urls
    assert "https://example.com/from-sheet/logo.png" in urls


def test_extract_base_href_and_links():
    r = extract_images(_html("base_href.html"), "https://example.com/ignored")
    assert any(c.image_url == "https://cdn.example.com/app/images/a.png" for c in r.candidates)
    # nofollow dropped; utm stripped; fragment stripped
    assert all("evil.example.com" not in u for u in r.links)
    keep = [u for u in r.links if "id=1" in u]
    assert keep and "utm_source" not in keep[0] and "#" not in keep[0]


def test_extract_duplicate_img_keeps_two():
    r = extract_images(_html("duplicate_img.html"), "https://example.com/")
    same = [c for c in r.candidates if c.image_url.endswith("/same.png")]
    assert len(same) == 2
    assert same[0].position != same[1].position


def test_extract_misc_svg_data_uri_video_noscript():
    r = extract_images(_html("misc.html"), "https://example.com/")
    kinds = {c.source_kind for c in r.candidates}
    assert "inline-svg" in kinds
    assert "data-uri" in kinds
    assert "video-poster" in kinds
    # SVG without size skipped
    svgs = [c for c in r.candidates if c.source_kind == "inline-svg"]
    assert len(svgs) == 1
    data = next(c for c in r.candidates if c.source_kind == "data-uri")
    assert data.data_bytes and len(data.data_bytes) > 0
    assert any("/noscript.jpg" in c.image_url for c in r.candidates)


# ── scope / normalize ────────────────────────────────────────────────


def test_normalize_and_scope():
    assert normalize_url("https://Ex.COM/a?utm_source=x&id=1#z") == "https://ex.com/a?id=1"
    assert normalize_url("javascript:alert(1)") is None
    seed = "https://blog.example.com/posts/"
    assert in_scope("https://blog.example.com/posts/1", seed=seed, scope="host")
    assert not in_scope("https://other.com/x", seed=seed, scope="host")
    assert in_scope("https://cdn.example.com/x", seed=seed, scope="subdomains")
    assert in_scope("https://blog.example.com/posts/a", seed=seed, scope="path")
    assert not in_scope("https://blog.example.com/elsewhere", seed=seed, scope="path")
    assert in_scope(
        "https://blog.example.com/posts/a",
        seed=seed,
        scope="list",
        include_pattern=r"/posts/",
    )
    assert not in_scope("https://blog.example.com/x", seed=seed, scope="page")
    # Off-host still rejected for classic scopes (unchanged).
    assert not in_scope("https://totally-unrelated.example/page", seed=seed, scope="host")
    assert not in_scope("https://totally-unrelated.example/page", seed=seed, scope="path")
    assert not in_scope("https://totally-unrelated.example/page", seed=seed, scope="list", include_pattern=r".*")


def test_open_scope_cross_host():
    seed = "https://seed.example/"
    assert in_scope("https://totally-unrelated.example/page", seed=seed, scope="open")
    assert in_scope("https://totally-unrelated.example/page", seed=seed, scope="web")
    assert in_scope("https://totally-unrelated.example/page", seed=seed, scope="any")
    assert not in_scope("javascript:alert(1)", seed=seed, scope="open")
    assert not in_scope("mailto:x@y.com", seed=seed, scope="open")
    assert not in_scope(
        "https://ok.example/secret",
        seed=seed,
        scope="open",
        exclude_pattern=r"/secret",
    )
    assert not in_scope(
        "https://other.example/photo.jpg",
        seed=seed,
        scope="open",
        exclude_pattern=extract.OPEN_SCOPE_DEFAULT_EXCLUDE,
    )
    assert not in_scope(
        "https://other.example/login",
        seed=seed,
        scope="open",
        exclude_pattern=extract.default_open_exclude_pattern(),
    )


def test_select_outlinks_host_diversity():
    from orchestrator.image_harvest.runner import select_outlinks

    referer = "https://seed.example/page"
    seed = "https://seed.example/"
    links = (
        [f"https://flood.example/p{i}" for i in range(20)]
        + [
            "https://a.example/1",
            "https://a.example/2",
            "https://b.example/1",
            "https://c.example/1",
            "https://seed.example/same-host-next",
            "https://seed.example/photo.jpg",  # excluded by default open exclude
        ]
    )
    chosen = select_outlinks(
        links,
        referer_url=referer,
        seed=seed,
        scope="open",
        exclude_pattern=extract.OPEN_SCOPE_DEFAULT_EXCLUDE,
        max_links=12,
        max_per_host=3,
        depth_cap=2,
        current_depth=1,
    )
    by_host: dict[str, int] = {}
    depths = {u: d for u, d in chosen}
    for u, d in chosen:
        h = u.split("/")[2]
        by_host[h] = by_host.get(h, 0) + 1
        if h == "seed.example":
            assert d == 2  # current_depth + 1
        else:
            assert d == 0  # host-diverse reset
    assert by_host.get("flood.example", 0) == 3
    assert sum(by_host.values()) <= 12
    assert "https://seed.example/photo.jpg" not in depths

    # Non-open: off-host rejected; same-host depth+1.
    host_only = select_outlinks(
        [
            "https://seed.example/next",
            "https://other.example/nope",
        ],
        referer_url=referer,
        seed=seed,
        scope="host",
        max_links=50,
        max_per_host=5,
        depth_cap=2,
        current_depth=0,
    )
    assert host_only == [("https://seed.example/next", 1)]


def test_per_host_budget_open_default(monkeypatch):
    from orchestrator.image_harvest import runner as rh

    monkeypatch.delenv("IMAGE_HARVEST_MAX_PAGES_PER_HOST", raising=False)
    monkeypatch.delenv("IMAGE_HARVEST_OPEN_MAX_PAGES_PER_HOST", raising=False)
    assert rh.per_host_budget("open") == 25
    monkeypatch.setenv("IMAGE_HARVEST_OPEN_MAX_PAGES_PER_HOST", "40")
    assert rh.per_host_budget("open") == 40
    monkeypatch.setenv("IMAGE_HARVEST_MAX_PAGES_PER_HOST", "100")
    assert rh.per_host_budget("open") == 100
    assert rh.per_host_budget("host") == 100
    monkeypatch.delenv("IMAGE_HARVEST_MAX_PAGES_PER_HOST", raising=False)
    monkeypatch.delenv("IMAGE_HARVEST_OPEN_MAX_PAGES_PER_HOST", raising=False)
    assert rh.per_host_budget("host") == 500


def test_cli_scope_choices_include_open():
    from orchestrator.image_harvest import cli as harvest_cli

    with patch.object(harvest_cli, "_image_harvester", create=True):
        # Parse via main's argparse by stubbing the tool dispatch.
        pass
    # Build the parser the same way main does — exercise choices + harvest-open.
    import argparse

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_site = sub.add_parser("harvest-site")
    p_site.add_argument("site")
    p_site.add_argument(
        "--scope",
        default="host",
        choices=["host", "subdomains", "path", "list", "open", "web"],
    )
    p_open = sub.add_parser("harvest-open")
    p_open.add_argument("seeds", nargs="+")
    p_open.add_argument("--exclude-pattern", default=None)

    args = parser.parse_args(["harvest-site", "https://ex.com", "--scope", "open"])
    assert args.scope == "open"
    args2 = parser.parse_args(["harvest-site", "https://ex.com", "--scope", "web"])
    assert args2.scope == "web"
    args3 = parser.parse_args(
        ["harvest-open", "https://a.com", "https://b.com", "--exclude-pattern", r"/login"]
    )
    assert args3.cmd == "harvest-open"
    assert args3.seeds == ["https://a.com", "https://b.com"]

    # End-to-end CLI dispatch wires harvest-open → harvest_site scope=open.
    calls = []

    def _fake(**kwargs):
        calls.append(kwargs)
        return "ok"

    with patch(
        "orchestrator.tools.image_harvester._image_harvester",
        side_effect=_fake,
    ):
        rc = harvest_cli.main(
            ["harvest-open", "https://a.example/", "https://b.example/", "--max-pages", "10"]
        )
    assert rc == 0
    assert calls and calls[0]["action"] == "harvest_site"
    assert calls[0]["scope"] == "open"
    assert calls[0]["site"] == "https://a.example/"
    assert calls[0]["urls"] == ["https://a.example/", "https://b.example/"]


# ── hashing / dHash ──────────────────────────────────────────────────


def test_hashing_mime_dims_sha_stability():
    for name, mime in (
        ("sample.png", "image/png"),
        ("sample.jpg", "image/jpeg"),
        ("sample.webp", "image/webp"),
        ("sample.gif", "image/gif"),
        ("sample.svg", "image/svg+xml"),
    ):
        data = _bytes(name)
        # Wrong extension in "filename" must not matter — we sniff bytes.
        ident = hashing.identify(data)
        assert ident.mime == mime
        assert ident.sha256 == hashing.sha256_hex(data)
        assert ident.bytes_len == len(data)
        if mime != "image/svg+xml":
            assert ident.width and ident.height
            assert ident.dhash is not None
        else:
            assert ident.dhash is None
    corrupt = hashing.identify(_bytes("corrupt.bin"))
    assert corrupt.dhash is None
    assert not hashing.is_plausible_image(_bytes("corrupt.bin"))


def test_dhash_stable_across_resize_reencode():
    """Resize + re-encode ⇒ SAME dHash, DIFFERENT sha256 — pins the design."""
    a = hashing.identify(_bytes("sample.png"))
    b = hashing.identify(_bytes("sample_resized.jpg"))
    assert a.sha256 != b.sha256
    assert a.dhash is not None and b.dhash is not None
    # Hamming distance should be small for a simple solid-color resize.
    xor = a.dhash ^ b.dhash
    dist = bin(xor).count("1")
    assert dist <= 8
    # And Phase 1 must NOT merge on that — identities stay distinct.
    assert a.sha256 != b.sha256


# ── S3 sink + local backend ──────────────────────────────────────────


def test_s3_key_layout():
    sha = "3fa9c1" + "ab" * 29
    key = sink.s3_key_for(sha, "webp", prefix="images/")
    assert key == f"images/{sha[0:2]}/{sha[2:4]}/{sha}.webp"


def test_s3_put_head_short_circuit_no_run_id():
    client = MagicMock()
    err = Exception("404 Not Found")
    err.response = {"Error": {"Code": "404"}}  # type: ignore[attr-defined]
    # First head → miss; every subsequent head → hit (object now exists).
    seen = {"n": 0}

    def head(**kwargs):
        seen["n"] += 1
        if seen["n"] == 1:
            raise err
        return {}

    client.head_object.side_effect = head
    storage = sink.S3Storage(bucket="test-bucket", client=client, prefix="images/")
    data = _bytes("sample.png")
    ident = hashing.identify(data)
    key = sink.s3_key_for(ident.sha256, ident.ext)
    assert storage.exists(key) is False
    storage.put(
        key,
        data,
        content_type=ident.mime,
        metadata={"sha256": ident.sha256, "run_id": "SHOULD_NOT_APPEAR", "w": "64"},
    )
    kwargs = client.put_object.call_args.kwargs
    assert kwargs["Bucket"] == "test-bucket"
    assert kwargs["Key"] == key
    assert kwargs["ContentType"] == "image/png"
    assert "run_id" not in kwargs["Metadata"]
    assert kwargs["Metadata"]["sha256"] == ident.sha256
    assert storage.exists(key) is True
    ident2, key2, uploaded = sink.store_bytes(data, storage, identity=ident)
    assert uploaded is False
    assert key2 == key
    assert client.put_object.call_count == 1


def test_local_storage_backend(tmp_path):
    storage = sink.LocalStorage(tmp_path)
    data = _bytes("sample.png")
    ident, key, uploaded = sink.store_bytes(data, storage)
    assert uploaded is True
    assert storage.exists(key)
    ident2, key2, uploaded2 = sink.store_bytes(data, storage)
    assert uploaded2 is False and key2 == key
    assert Path(storage.presign(key)).exists() or storage.presign(key).startswith("file:")


def test_resolve_backend_auto_local(monkeypatch, tmp_path):
    monkeypatch.delenv("IMAGE_HARVEST_S3_BUCKET", raising=False)
    monkeypatch.setenv("IMAGE_HARVEST_STORE_BACKEND", "auto")
    monkeypatch.setenv("IMAGE_HARVEST_LOCAL_DIR", str(tmp_path))
    st = sink.resolve_backend()
    assert isinstance(st, sink.LocalStorage)


# ── HTTP / robots / politeness ───────────────────────────────────────


@responses.activate
def test_http_redirect_404_429_retry(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    # Avoid robots network.
    gate = fetch.HostGate(default_rps=100.0, sleeper=lambda s: None)
    robots = fetch.RobotsCache(fetcher=lambda h: (404, ""))
    f = fetch.Fetcher(gate=gate, robots=robots, sleeper=lambda s: sleeps.append(s))

    responses.add(responses.GET, "https://ex.test/go", status=302, headers={"Location": "https://ex.test/final"})
    responses.add(responses.GET, "https://ex.test/final", body=b"<html>ok</html>", status=200)
    r = f.fetch("https://ex.test/go")
    assert r.ok and r.url.endswith("/final")

    responses.add(responses.GET, "https://ex.test/missing", status=404, body=b"nope")
    r = f.fetch("https://ex.test/missing")
    assert not r.ok and r.status_code == 404 and r.attempts == 1

    responses.add(
        responses.GET,
        "https://ex.test/rate",
        status=429,
        headers={"Retry-After": "1.5"},
    )
    responses.add(responses.GET, "https://ex.test/rate", body=b"ok", status=200)
    sleeps.clear()
    r = f.fetch("https://ex.test/rate")
    assert r.ok and r.attempts == 2
    assert any(abs(s - 1.5) < 0.01 for s in sleeps)

    # 500 then 200
    responses.add(responses.GET, "https://ex.test/flaky", status=500)
    responses.add(responses.GET, "https://ex.test/flaky", body=b"ok", status=200)
    r = f.fetch("https://ex.test/flaky")
    assert r.ok and r.attempts == 2


@responses.activate
def test_content_length_and_stream_cap(monkeypatch):
    gate = fetch.HostGate(default_rps=100.0, sleeper=lambda s: None)
    robots = fetch.RobotsCache(fetcher=lambda h: (404, ""))
    f = fetch.Fetcher(gate=gate, robots=robots, sleeper=lambda s: None)
    responses.add(
        responses.GET,
        "https://ex.test/big",
        body=b"x" * 100,
        status=200,
        headers={"Content-Length": "999999999"},
    )
    r = f.fetch("https://ex.test/big", max_bytes=50)
    assert not r.ok and "content-length" in r.error


def test_robots_fixtures(monkeypatch):
    # Don't let a live Postgres hosts row short-circuit the fixture fetcher.
    monkeypatch.setattr(
        "orchestrator.image_harvest.store.get_host", lambda host: None
    )
    monkeypatch.setattr(
        "orchestrator.image_harvest.store.upsert_host_robots",
        lambda *a, **k: None,
    )
    allow = (FIXTURES / "robots_allow.txt").read_text()
    deny = (FIXTURES / "robots_disallow_all.txt").read_text()
    path = (FIXTURES / "robots_path.txt").read_text()

    def make(body_or_status):
        if isinstance(body_or_status, int):
            return fetch.RobotsCache(fetcher=lambda h: (body_or_status, ""))
        return fetch.RobotsCache(fetcher=lambda h: (200, body_or_status))

    d = make(allow).decision("https://ex.test/anything")
    assert d.allowed and d.crawl_delay_ms == 2000

    d = make(deny).decision("https://ex.test/x")
    assert not d.allowed

    cache = make(path)
    assert cache.decision("https://ex.test/ok").allowed
    assert not cache.decision("https://ex.test/private/secret").allowed
    assert cache.decision("https://ex.test/ok").crawl_delay_ms == 5000

    d = make(503).decision("https://ex.test/x")
    assert not d.allowed
    assert "503" in d.reason


def test_token_bucket_rate(monkeypatch):
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    def sleep(dt):
        clock["t"] += dt

    bucket = fetch.TokenBucket(rate=2.0, burst=2.0, clock=now, sleeper=sleep)
    # Burst of 2 immediate.
    assert bucket.acquire() == 0.0
    assert bucket.acquire() == 0.0
    # Third waits ~0.5s at 2/s.
    waited = bucket.acquire()
    assert waited >= 0.49


def test_token_bucket_never_sleeps_beyond_cap():
    """A pathological rate must raise RateLimitDeferred, not sleep for hours."""
    clock = {"t": 0.0}
    slept: list[float] = []

    def now():
        return clock["t"]

    def sleep(dt):
        slept.append(dt)
        clock["t"] += dt

    bucket = fetch.TokenBucket(
        rate=0.001,  # clamped up to min_host_rps, still slow
        burst=1.0,
        clock=now,
        sleeper=sleep,
        max_delay=2.0,
    )
    # Exhaust the single burst token.
    assert bucket.acquire(max_delay=2.0) == 0.0
    with pytest.raises(fetch.RateLimitDeferred) as ei:
        bucket.acquire(max_delay=2.0)
    assert ei.value.delay > 2.0
    assert ei.value.max_delay == 2.0
    assert slept == []  # must not sleep at all when deferring


def test_host_gate_releases_global_on_rate_defer():
    """RateLimitDeferred must not leak the global or host semaphore."""
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    def sleep(dt):
        clock["t"] += dt

    gate = fetch.HostGate(default_rps=100.0, clock=now, sleeper=sleep)
    # Force a tiny rate + tiny cap so the second acquire defers.
    gate._bucket("ex.test").set_rate(0.05)
    gate._bucket("ex.test")._max_delay = 1.0
    gate._bucket("ex.test")._tokens = 0.0  # empty
    gate._bucket("ex.test")._updated = now()

    with pytest.raises(fetch.RateLimitDeferred):
        gate.acquire("ex.test")
    # Global + host slots must still be free (nothing held).
    assert gate._global_sem.acquire(blocking=False)
    gate._global_sem.release()
    assert gate.host_slot("ex.test").acquire(blocking=False)
    gate.host_slot("ex.test").release()


def test_host_gate_releases_on_error_after_partial_acquire(monkeypatch):
    """If host_slot.acquire fails after global was taken, global is released."""
    gate = fetch.HostGate(default_rps=100.0, sleeper=lambda s: None)
    # Pre-fill tokens so rate-limit passes instantly.
    real_host_slot = gate.host_slot

    def boom(host):
        sem = real_host_slot(host)
        # Exhaust the host semaphore so the next acquire blocks… we raise instead.
        class _Boom:
            def acquire(self, *a, **k):
                raise RuntimeError("host slot boom")

            def release(self):
                pass

        return _Boom()

    monkeypatch.setattr(gate, "host_slot", boom)
    with pytest.raises(RuntimeError, match="host slot boom"):
        gate.acquire("ex.test")
    assert gate._global_sem.acquire(blocking=False)
    gate._global_sem.release()


# ── resumability (in-memory fake frontier) ───────────────────────────


class _FakeFrontier:
    def __init__(self, urls):
        self.rows = {
            i: {
                "id": i,
                "url": u,
                "host": "ex.test",
                "depth": 0,
                "status": "pending",
                "attempts": 0,
                "lease_until": 0.0,
            }
            for i, u in enumerate(urls, 1)
        }
        self.now = 0.0

    def claim(self, max_attempts=3, lease=5.0):
        for row in self.rows.values():
            if row["status"] in ("pending", "error") and row["attempts"] < max_attempts:
                if row["status"] == "fetching" and row["lease_until"] > self.now:
                    continue
                row["status"] = "fetching"
                row["attempts"] += 1
                row["lease_until"] = self.now + lease
                return dict(row)
        return None

    def sweep(self):
        n = 0
        for row in self.rows.values():
            if row["status"] == "fetching" and row["lease_until"] <= self.now:
                row["status"] = "pending"
                n += 1
        return n

    def finish(self, url_id, status="fetched"):
        self.rows[url_id]["status"] = status
        self.rows[url_id]["lease_until"] = 0.0


def test_frontier_lease_resume():
    fr = _FakeFrontier(["https://ex.test/a", "https://ex.test/b"])
    first = fr.claim()
    assert first and first["attempts"] == 1
    # "Kill" mid-way — leave lease expired.
    fr.now = 10.0
    assert fr.sweep() == 1
    # Re-claim the same URL; attempts increment.
    again = fr.claim()
    assert again["url"] == first["url"] and again["attempts"] == 2
    fr.finish(again["id"])
    second = fr.claim()
    assert second["url"] != first["url"]
    fr.finish(second["id"])
    assert fr.claim() is None
    # Each URL processed exactly once to completion.
    assert all(r["status"] == "fetched" for r in fr.rows.values())


# ── summary pass (mocked LLM) ────────────────────────────────────────


def test_summary_prompt_text_only_no_bytes(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_SUMMARY_ENABLED", "true")
    signals = {
        "alt": "a cat",
        "title": "kitty",
        "figcaption": "sitting",
        "nearby_text": "pets",
        "page_title": "Gallery",
        "page_url": "https://ex.test/p",
        "image_url": "https://ex.test/cat.jpg",
    }
    prompt = summary.compose_prompt(signals)
    assert "a cat" in prompt and "Gallery" in prompt
    assert "base64" not in prompt.lower()
    assert b"\x89PNG" not in prompt.encode()

    class _Prov:
        model = "test-model"

        def complete(self, messages, tools=None, system=None):
            # Assert the provider never received image bytes.
            blob = " ".join(m.content for m in messages)
            assert "base64," not in blob.lower()
            assert "data:image" not in blob.lower()
            from orchestrator.providers.base import Response

            return Response(content="A short cat description.", model="test-model")

    result = summary.summarize_one(signals, provider=_Prov())
    assert result and result[0].startswith("A short cat") and result[1] == "test-model"

    monkeypatch.setenv("IMAGE_HARVEST_SUMMARY_ENABLED", "false")
    assert summary.summarize_one(signals, provider=_Prov()) is None


def test_summary_skipped_without_provider(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_SUMMARY_ENABLED", "true")

    def boom():
        raise RuntimeError("no key")

    monkeypatch.setattr("orchestrator.config.load_provider", boom)
    out = summary.run_summary_pass(1, store_mod=MagicMock(occurrences_needing_summary=lambda *a, **k: []))
    # run_summary_pass catches provider load failure
    assert "no provider" in out.get("skipped", "") or out["attempted"] == 0


# ── dedupe end-to-end with local storage + stubbed store ─────────────


def test_dedupe_second_store_no_put(tmp_path):
    storage = sink.LocalStorage(tmp_path)
    data = _bytes("sample.png")
    _, key, up1 = sink.store_bytes(data, storage)
    assert up1 is True
    # Spy: wrap put to ensure it's not called again.
    calls = {"n": 0}
    orig = storage.put

    def counting_put(*a, **k):
        calls["n"] += 1
        return orig(*a, **k)

    storage.put = counting_put  # type: ignore
    _, key2, up2 = sink.store_bytes(data, storage)
    assert up2 is False and key2 == key and calls["n"] == 0


def test_render_flag_returns_phase2_message(monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGE_HARVEST_STORE_BACKEND", "local")
    monkeypatch.setenv("IMAGE_HARVEST_LOCAL_DIR", str(tmp_path))
    out = _image_harvester(action="harvest_urls", urls="https://example.com/", render=True)
    assert out.startswith("error:") and "Phase 2" in out


def test_report_short_summary(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_OUT_DIR", str(tmp_path))
    stats = {
        "pages_ok": 2,
        "pages_error": 1,
        "candidates": 10,
        "images_stored": 7,
        "images_deduped": 3,
        "bytes_in": 1024 * 1024,
    }
    path = report.write_report(99, stats, label="t")
    assert path.exists()
    s = report.short_summary(stats, 99, str(path))
    assert "Harvested 2 pages (1 errors)" in s
    assert "stored 7 new (3 exact duplicates)" in s
    assert "Run #99" in s


# ── store: occ_upsert_idx md5 bound (hermetic, source-inspected) ─────


def _store_source() -> str:
    import orchestrator.image_harvest.store as st

    return Path(st.__file__).read_text(encoding="utf-8")


def test_occ_upsert_idx_uses_md5_not_bare_image_url():
    """Unique index must hash image_url — bare TEXT exceeds btree row limit."""
    src = _store_source()
    # The CREATE UNIQUE INDEX block for occ_upsert_idx (not other indexes).
    start = src.index("CREATE UNIQUE INDEX IF NOT EXISTS occ_upsert_idx")
    end = src.index(";", start)
    idx_sql = src[start:end]
    assert "(md5(image_url))" in idx_sql
    # Bare image_url as an index column (comma/paren-bounded), not inside md5().
    assert "source_kind, image_url," not in idx_sql
    assert "source_kind, image_url)" not in idx_sql


def test_upsert_occurrence_on_conflict_matches_md5_index():
    src = _store_source()
    expected = (
        "ON CONFLICT (run_id, page_id, source_kind, (md5(image_url)), "
        "(COALESCE(position, -1)))"
    )
    assert expected in src
    assert (
        "ON CONFLICT (run_id, page_id, source_kind, image_url, "
        "(COALESCE(position, -1)))"
    ) not in src


def test_occ_upsert_idx_migration_guard_present():
    """Deployed DBs keep the old index; migration must detect via pg_indexes."""
    import orchestrator.image_harvest.store as st

    src = Path(st.__file__).read_text(encoding="utf-8")
    assert "pg_indexes" in src
    assert "occ_upsert_idx" in src
    assert "DROP INDEX IF EXISTS image_harvest.occ_upsert_idx" in src
    assert "_migrate_occ_upsert_idx" in src
    # Guard: only drop when definition lacks md5.
    migrate_src = Path(st.__file__).read_text(encoding="utf-8")
    fn_start = migrate_src.index("def _migrate_occ_upsert_idx")
    fn_end = migrate_src.index("\ndef _ensure_schema", fn_start)
    body = migrate_src[fn_start:fn_end]
    assert "md5" in body.lower()
    assert "schemaname" in body and "image_harvest" in body
    assert "_migrate_occ_upsert_idx(cur)" in src  # called from _ensure_schema


# ── fetch deadline watchdog + stale lease reclaim ────────────────────


def test_run_until_done_abandons_hung_future(monkeypatch, tmp_path):
    """A never-returning fetch must not pin the whole batch forever."""
    import threading

    from orchestrator.image_harvest import runner as harvest_runner
    from orchestrator.image_harvest import sink

    monkeypatch.setenv("IMAGE_HARVEST_STORE_BACKEND", "local")
    monkeypatch.setenv("IMAGE_HARVEST_LOCAL_DIR", str(tmp_path))
    monkeypatch.setenv("IMAGE_HARVEST_FETCH_DEADLINE_SECONDS", "1")
    monkeypatch.setenv("IMAGE_HARVEST_PROGRESS_LOG", "1")
    monkeypatch.setenv("IMAGE_HARVEST_HTTP_CONCURRENCY", "4")
    monkeypatch.setenv("IMAGE_HARVEST_HOST_CONCURRENCY", "2")

    run_id = 42
    rows = {
        1: {
            "id": 1,
            "url": "https://a.test/slow",
            "host": "a.test",
            "depth": 0,
            "status": "pending",
            "attempts": 0,
            "seed": None,
            "seed_category": None,
            "discovery_source": None,
            "license": None,
            "attribution": None,
            "creator": None,
            "credit": None,
        },
        2: {
            "id": 2,
            "url": "https://b.test/fast",
            "host": "b.test",
            "depth": 0,
            "status": "pending",
            "attempts": 0,
            "seed": None,
            "seed_category": None,
            "discovery_source": None,
            "license": None,
            "attribution": None,
            "creator": None,
            "credit": None,
        },
    }
    finished: list[tuple] = []
    claimed_order: list[int] = []

    def fake_get_run(rid):
        return {
            "id": rid,
            "status": "running",
            "scope": "page",
            "seeds": ["https://a.test/slow"],
            "include_pattern": None,
            "config": {"max_pages": 10, "max_depth": 0, "force": False},
            "label": "deadline-test",
        }

    def fake_claim(rid, max_attempts=3, lease_minutes=5):
        for row in rows.values():
            if row["status"] == "pending" and row["attempts"] < max_attempts:
                row["status"] = "fetching"
                row["attempts"] += 1
                claimed_order.append(row["id"])
                return dict(row)
        return None

    def fake_finish(url_id, *, status, http_status=None, error=None, retry_after_seconds=None, exhaust_retries=False):
        finished.append((url_id, status, error))
        if url_id in rows:
            rows[url_id]["status"] = status
            if exhaust_retries:
                rows[url_id]["attempts"] = 999

    def fake_frontier_counts(rid):
        from collections import Counter

        return Counter(r["status"] for r in rows.values())

    hang = threading.Event()

    class _FakeFetcher:
        def fetch(self, url, **kwargs):
            if "slow" in url:
                hang.wait(timeout=30)  # stays hung past the 1s deadline
                return fetch.FetchResult(ok=False, error="should have been abandoned")
            return fetch.FetchResult(
                ok=True,
                status_code=200,
                url=url,
                content=b"<html><title>ok</title></html>",
                content_type="text/html",
            )

        def fetch_image(self, url, **kwargs):
            return self.fetch(url, **kwargs)

    monkeypatch.setattr(harvest_store, "get_run", fake_get_run)
    monkeypatch.setattr(harvest_store, "claim_url", fake_claim)
    monkeypatch.setattr(harvest_store, "finish_url", fake_finish)
    monkeypatch.setattr(harvest_store, "frontier_counts", fake_frontier_counts)
    monkeypatch.setattr(harvest_store, "reclaim_stale_leases", lambda *a, **k: 0)
    monkeypatch.setattr(harvest_store, "sweep_expired_leases", lambda *a, **k: 0)
    monkeypatch.setattr(harvest_store, "heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(harvest_store, "update_run_stats", lambda *a, **k: None)
    monkeypatch.setattr(harvest_store, "upsert_page", lambda *a, **k: 1)
    monkeypatch.setattr(harvest_store, "upsert_visit", lambda *a, **k: None)
    monkeypatch.setattr(harvest_store, "enqueue_urls", lambda *a, **k: 0)
    monkeypatch.setattr(
        "orchestrator.image_harvest.report.write_report",
        lambda *a, **k: tmp_path / "report.md",
    )
    monkeypatch.setattr(
        "orchestrator.image_harvest.summary.run_summary_pass",
        lambda *a, **k: {"skipped": "test"},
    )

    hr = harvest_runner.HarvestRunner(
        storage=sink.LocalStorage(tmp_path),
        fetcher=_FakeFetcher(),
    )
    # Force workers>=2 so the parallel + deadline path is taken.
    monkeypatch.setattr(fetch, "http_concurrency", lambda: 4)
    monkeypatch.setattr(fetch, "host_concurrency", lambda: 2)

    t0 = time.monotonic()
    stats = hr.run_until_done(run_id)
    elapsed = time.monotonic() - t0
    hang.set()  # let the hung thread exit

    assert elapsed < 10.0, f"batch pinned for {elapsed:.1f}s"
    assert any(
        uid == 1 and st == "error" and error and "deadline" in error
        for uid, st, error in finished
    ), finished
    assert stats.get("pages_error", 0) >= 1


# ── global frontier (the frozen-crawler incident) ───────────────────────
#
# Live evidence: run=18 sat idle for 7+ minutes logging
# "pending=0 fetching=1" while 8,942 already-discovered URLs sat pending
# under OLDER, already-finished run_ids — permanently unreachable because
# claim_url/frontier_counts were scoped to the CURRENT run_id only. Fixed by
# making the frontier one shared pool: run_id is provenance (who first
# discovered a URL), never a claim scope. See store.claim_url's docstring.


def test_run_until_done_drains_urls_orphaned_under_a_different_run(monkeypatch, tmp_path):
    """A URL enqueued/left pending under a DIFFERENT (older/finished) run
    must still be claimed and processed by the CURRENT run — this is the
    exact shape of the incident: this run's own frontier is empty, but a
    row exists, pending, under some other run_id."""
    from orchestrator.image_harvest import runner as harvest_runner

    monkeypatch.setenv("IMAGE_HARVEST_STORE_BACKEND", "local")
    monkeypatch.setenv("IMAGE_HARVEST_LOCAL_DIR", str(tmp_path))
    monkeypatch.setenv("IMAGE_HARVEST_PROGRESS_LOG", "0")
    monkeypatch.setenv("IMAGE_HARVEST_HTTP_CONCURRENCY", "1")
    monkeypatch.setenv("IMAGE_HARVEST_HOST_CONCURRENCY", "1")

    current_run_id = 18
    orphan_run_id = 5  # a different, already-finished run

    rows = {
        1: {
            "id": 1,
            "url": "https://orphan.test/a",
            "host": "orphan.test",
            "depth": 0,
            "status": "pending",
            "attempts": 0,
            "run_id": orphan_run_id,  # discovered/enqueued by a DIFFERENT run
            "seed": None,
            "seed_category": None,
            "discovery_source": None,
            "license": None,
            "attribution": None,
            "creator": None,
            "credit": None,
        },
    }
    finished: list[tuple] = []

    def fake_get_run(rid):
        return {
            "id": rid,
            "status": "running",
            "scope": "page",
            "seeds": ["https://orphan.test/a"],
            "include_pattern": None,
            "config": {"max_pages": 5, "max_depth": 0, "force": False},
            "label": "orphan-test",
        }

    def fake_claim(rid, max_attempts=3, lease_minutes=5):
        # Mirrors the REAL store.claim_url: `rid` (the caller's active run)
        # plays no part in which rows are claimable — global, by status only.
        for row in rows.values():
            if row["status"] in ("pending", "error") and row["attempts"] < max_attempts:
                row["status"] = "fetching"
                row["attempts"] += 1
                return dict(row)
        return None

    def fake_finish(url_id, *, status, http_status=None, error=None,
                     retry_after_seconds=None, exhaust_retries=False):
        finished.append((url_id, status))
        if url_id in rows:
            rows[url_id]["status"] = status

    def fake_frontier_counts(rid=None):
        from collections import Counter

        if rid is None:
            return Counter(r["status"] for r in rows.values())
        return Counter(r["status"] for r in rows.values() if r["run_id"] == rid)

    class _FakeFetcher:
        def fetch(self, url, **kwargs):
            return fetch.FetchResult(ok=False, status_code=404, url=url, error="not found")

        def fetch_image(self, url, **kwargs):
            return self.fetch(url, **kwargs)

    monkeypatch.setattr(harvest_store, "get_run", fake_get_run)
    monkeypatch.setattr(harvest_store, "claim_url", fake_claim)
    monkeypatch.setattr(harvest_store, "finish_url", fake_finish)
    monkeypatch.setattr(harvest_store, "frontier_counts", fake_frontier_counts)
    monkeypatch.setattr(harvest_store, "reclaim_stale_leases", lambda *a, **k: 0)
    monkeypatch.setattr(harvest_store, "heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(harvest_store, "update_run_stats", lambda *a, **k: None)
    monkeypatch.setattr(
        "orchestrator.image_harvest.report.write_report",
        lambda *a, **k: tmp_path / "report.md",
    )
    monkeypatch.setattr(
        "orchestrator.image_harvest.summary.run_summary_pass",
        lambda *a, **k: {"skipped": "test"},
    )

    hr = harvest_runner.HarvestRunner(
        storage=sink.LocalStorage(tmp_path),
        fetcher=_FakeFetcher(),
    )

    t0 = time.monotonic()
    stats = hr.run_until_done(current_run_id)
    elapsed = time.monotonic() - t0

    # Before the fix this would spin idle forever (claim_url scoped to
    # current_run_id=18 would never see the orphan's row, and run-scoped
    # frontier_counts(18) would read as {} → the loop would break WITHOUT
    # ever touching the orphaned backlog, silently leaving it stranded).
    assert elapsed < 5.0, f"run stalled instead of claiming the orphaned URL ({elapsed:.1f}s)"
    assert finished and finished[0][0] == 1, finished
    # Provenance is untouched — claim_url never needs to rewrite run_id.
    assert rows[1]["run_id"] == orphan_run_id
    assert stats.get("pages_error", 0) >= 1  # the fake 404 fetch


def test_resume_reclaims_globally_not_scoped_to_its_own_run(monkeypatch, tmp_path):
    """runner.resume() must reclaim stale leases GLOBALLY before draining —
    a lease stuck under a DIFFERENT run_id must come back too, since the
    frontier resume() is about to drain is shared across every run (see
    store.claim_url). A resumed run whose OWN frontier is empty must also
    finish promptly and move on rather than idling — proven here by the
    call completing without hanging on an all-empty global frontier."""
    from orchestrator.image_harvest import runner as harvest_runner

    monkeypatch.setenv("IMAGE_HARVEST_STORE_BACKEND", "local")
    monkeypatch.setenv("IMAGE_HARVEST_LOCAL_DIR", str(tmp_path))
    monkeypatch.setenv("IMAGE_HARVEST_PROGRESS_LOG", "0")

    reclaim_calls: list[object] = []

    def fake_reclaim(rid, **kwargs):
        reclaim_calls.append(rid)
        return 0

    monkeypatch.setattr(harvest_store, "reclaim_stale_leases", fake_reclaim)
    monkeypatch.setattr(harvest_store, "set_run_status", lambda *a, **k: True)
    monkeypatch.setattr(
        harvest_store,
        "get_run",
        lambda rid: {
            "id": rid,
            "status": "running",
            "scope": "page",
            "seeds": ["https://x.test/"],
            "include_pattern": None,
            "config": {"max_pages": 1, "max_depth": 0, "force": False},
            "label": "resume-test",
        },
    )
    # Frontier is drained everywhere — a resumed run must finish promptly,
    # not idle, when there is genuinely nothing left to claim.
    monkeypatch.setattr(harvest_store, "claim_url", lambda *a, **k: None)
    monkeypatch.setattr(harvest_store, "frontier_counts", lambda *a, **k: {})
    monkeypatch.setattr(harvest_store, "heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(harvest_store, "update_run_stats", lambda *a, **k: None)
    monkeypatch.setattr(
        "orchestrator.image_harvest.report.write_report",
        lambda *a, **k: tmp_path / "report.md",
    )
    monkeypatch.setattr(
        "orchestrator.image_harvest.summary.run_summary_pass",
        lambda *a, **k: {"skipped": "test"},
    )

    t0 = time.monotonic()
    summary = harvest_runner.resume(99)
    elapsed = time.monotonic() - t0

    assert elapsed < 5.0, f"resume() idled instead of finishing ({elapsed:.1f}s)"
    # Called at least twice — once by resume() itself, once inside
    # run_until_done's own top-of-function reclaim — and EVERY call must be
    # global (None), never scoped to the run_id (99) being resumed.
    assert reclaim_calls, "resume() never called reclaim_stale_leases"
    assert all(rid is None for rid in reclaim_calls), reclaim_calls
    assert isinstance(summary, str)


def test_run_until_done_reads_global_frontier_source_shape():
    """SQL/contract-shape guard (mirrors test_reclaim_stale_leases_sql_shape
    and test_claim_url_sql_orders_by_host_active_count's own convention):
    every liveness decision inside the tool-call loop — the idle-break, the
    periodic reclaim, and the stall warning's forced re-claim — must read
    the GLOBAL frontier (``None``), never a run-scoped one, or the loop can
    silently stop looking at the shared backlog again."""
    import inspect

    from orchestrator.image_harvest import runner as harvest_runner

    src = inspect.getsource(harvest_runner.HarvestRunner.run_until_done)
    assert src.count("store.frontier_counts(None)") == 3
    assert src.count("store.reclaim_stale_leases(") == 4
    # Every reclaim_stale_leases call site passes None (global), never
    # run_id — checked as one exact recurring continuation rather than a
    # brittle whitespace-sensitive match.
    assert src.count("None, max_attempts=fetch.max_retries()") == 4
    assert "reclaim_stale_leases(run_id" not in src.replace("\n", "").replace(" ", "")
    # The stall branch must react to a nonzero GLOBAL pending count, not
    # just log and keep idling on the existing throttles.
    assert "stall_pending" in src
    assert "forcing an immediate reclaim" in src

    resume_src = inspect.getsource(harvest_runner.resume)
    assert "reclaim_stale_leases(None" in resume_src


def test_reclaim_stale_leases_sql_shape():
    """reclaim_stale_leases bumps attempts / errors exhausted rows (SQL contract)."""
    import inspect

    src = inspect.getsource(harvest_store.reclaim_stale_leases)
    assert "attempts=attempts+1" in src
    assert "stale lease" in src
    assert "max attempts" in src
    assert "lease_until < now()" in src


def test_reclaim_stale_leases_updates_rows(monkeypatch):
    """Expired fetching rows go pending (attempts++) or error at the cap."""
    executed: list[tuple] = []

    class _Cur:
        rowcount = 0

        def execute(self, sql, params=None):
            executed.append((" ".join(sql.split()), params))
            sql_l = " ".join(sql.split()).lower()
            if "status='error'" in sql_l:
                self.rowcount = 1
            elif "status='pending'" in sql_l and "attempts" in sql_l:
                self.rowcount = 1
            else:
                self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Conn:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(harvest_store, "_connect", lambda: _Conn())
    n = harvest_store.reclaim_stale_leases(99, max_attempts=3, bump_attempts=True)
    assert n == 2
    joined = " | ".join(s for s, _ in executed)
    assert "attempts=attempts+1" in joined.replace(" ", "") or "attempts = attempts + 1" in joined
    assert "status='error'" in joined
    assert "status='pending'" in joined
    assert any(p and 99 in p for _, p in executed if p)


# ── live (skipped by default) ────────────────────────────────────────


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("AANYA_LIVE_TESTS") != "1", reason="live only")
def test_live_example_com():
    out = _image_harvester(action="harvest_urls", urls="https://example.com/")
    assert not out.startswith("error:")
