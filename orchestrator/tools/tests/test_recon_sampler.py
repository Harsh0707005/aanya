"""Hermetic tests for recon_sampler. No live browser and no external network —
plain HTTP is a localhost server, browser mode is a fake page fetch."""

from __future__ import annotations

import gzip
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from orchestrator.tools import recon_sampler as rs
from orchestrator.tools.registry import get_schemas

_TEMPLATE = """# <Brand> \u2014 reverse-engineering notes

Status: **not started**

Storefront kind: `brand` | `retailer`

Adapter this would be: `BrandAdapter` | `RetailerAdapter`

## 1. Storefront kind

Finding:
"""


def _plant_template(root):
    brands = root / "docs" / "brands"
    brands.mkdir(parents=True)
    (brands / "_TEMPLATE.md").write_text(_TEMPLATE, encoding="utf-8")
    return brands


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return


def _serve(handler):
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


@pytest.fixture
def catalogue_payload():
    products = [{"sku": f"H{i}", "name": "Coat"} for i in range(20)]
    return json.dumps({"products": products}).encode()


def test_tool_schema_lists_every_action():
    schema = get_schemas(["recon_sampler"])[0]
    assert schema["name"] == "recon_sampler"
    params = schema["parameters"]
    assert params["required"] == ["action", "slug"]
    assert set(params["properties"]["action"]["enum"]) == {
        "fetch", "replay", "save_text", "scaffold", "list",
    }
    assert "Acme Reports" in schema["description"]


def test_save_harrods_catalogue_sample(monkeypatch, tmp_path, catalogue_payload):
    """Concrete request: save the Harrods catalogue API response under samples/harrods/."""
    seen = {}

    def fake_browser(url, method, headers, body, timeout):
        seen["url"] = url
        seen["headers"] = headers
        return rs._Fetched(
            200,
            {"content-type": "application/json", "set-cookie": "sid=COOKIESECRET99"},
            catalogue_payload,
            url,
        )

    def fail_plain(*_a, **_k):
        raise AssertionError("plain was used")

    monkeypatch.setattr(rs, "_fetch_browser", fake_browser)
    monkeypatch.setattr(rs, "_fetch_plain", fail_plain)
    out = rs._recon_sampler(
        action="fetch",
        slug="harrods",
        name="category-wall-page-1",
        url="https://www.harrods.com/api/catalogue",
        headers={"authorization": "Bearer SUPERSECRET", "accept": "application/json"},
        repo_root=str(tmp_path),
    )
    assert "plain was used" not in out
    assert "action: fetch" in out
    assert "status: 200" in out
    assert "https://www.harrods.com/api/catalogue" in out
    sample = tmp_path / "docs" / "brands" / "samples" / "harrods" / "category-wall-page-1.json"
    headers = sample.with_suffix(".headers")
    raw_gz = tmp_path / "docs" / "brands" / "samples" / "harrods" / "category-wall-page-1.raw.json.gz"
    assert sample.is_file() and headers.is_file() and raw_gz.is_file()
    assert str(sample.resolve()) in out
    saved = json.loads(sample.read_text())
    assert len(saved["products"]) == 3
    assert saved["_trimmed"]["$.products"] == 20
    assert gzip.decompress(raw_gz.read_bytes()) == catalogue_payload
    header_text = headers.read_text()
    assert "HTTP 200" in header_text
    assert "request-header-names:" in header_text
    assert "authorization" in header_text
    assert "accept" in header_text
    assert "set-cookie: [redacted]" in header_text
    log = (sample.parent / "REQUESTS.txt").read_text()
    assert "browser GET https://www.harrods.com/api/catalogue 200" in log
    assert "category-wall-page-1.json" in log
    blob = "\n".join(p.read_text(errors="replace") if p.suffix != ".gz" else "" for p in sample.parent.iterdir())
    assert "SUPERSECRET" not in blob
    assert "COOKIESECRET99" not in blob
    assert "SUPERSECRET" not in gzip.decompress(raw_gz.read_bytes()).decode()
    assert "preview:" in out
    assert seen["url"].endswith("/api/catalogue")
    # The live page is allowed to send the cookie header; only the disk copy is scrubbed.
    assert "authorization" in {k.lower() for k in seen["headers"]}


def test_replay_harrods_pdp_plain_http_bot_wall(monkeypatch, tmp_path):
    """Concrete request: replay the Harrods product-detail endpoint over plain HTTP."""
    body = b"<html>Access Denied cloudflare just a moment captcha</html>"

    class Handler(_Quiet):
        def do_GET(self):
            type(self).user_agent = self.headers.get("User-Agent", "")
            self.send_response(403)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "sid=SUPERSECRET")
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setattr(
        rs, "_fetch_browser", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("browser used"))
    )
    server = _serve(Handler)
    try:
        port = server.server_address[1]
        out = rs._recon_sampler(
            action="replay",
            slug="harrods",
            name="pdp-product-display",
            url=f"http://127.0.0.1:{port}/product-detail",
            mode="plain",
            repo_root=str(tmp_path),
            timeout=5,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert "browser used" not in out
    assert "action: replay" in out
    assert "plain HTTP: BLOCKED (HTTP 403)" in out
    assert "bot page: yes" in out
    assert "access denied" in out
    assert "Chrome" in Handler.user_agent
    assert "Python-urllib" not in Handler.user_agent
    sample = tmp_path / "docs" / "brands" / "samples" / "harrods" / "pdp-product-display.html"
    assert sample.is_file()
    header_text = sample.with_suffix(".headers").read_text()
    assert "HTTP 403" in header_text
    assert "SUPERSECRET" not in header_text
    assert "set-cookie: [redacted]" in header_text
    raw = gzip.decompress(
        (sample.parent / "pdp-product-display.raw.html.gz").read_bytes()
    )
    assert raw == body
    log = (sample.parent / "REQUESTS.txt").read_text()
    assert "plain GET" in log and "403" in log and "pdp-product-display.html" in log


def test_scaffold_harrods_as_retailer(tmp_path):
    """Concrete request: scaffold the recon doc for Harrods as a retailer."""
    brands = _plant_template(tmp_path)
    out = rs._recon_sampler(
        action="scaffold",
        slug="harrods",
        kind="retailer",
        notes="Department store.",
        repo_root=str(tmp_path),
    )
    dest = brands / "harrods.md"
    text = dest.read_text()
    assert "action: scaffold" in out
    assert str(dest.resolve()) in out
    assert text.startswith("# Harrods \u2014 reverse-engineering notes\n")
    assert "Status: **recon in progress**" in text
    assert "Storefront kind: `retailer`" in text
    assert text.index("Storefront kind:") < text.index("Department store.") < text.index("## 1. Storefront kind")
    assert (brands / "_TEMPLATE.md").read_text() == _TEMPLATE

    again = rs._recon_sampler(
        action="scaffold", slug="harrods", kind="brand", repo_root=str(tmp_path)
    )
    assert "not overwritten" in again
    assert "Storefront kind: `retailer`" in dest.read_text()

    other = rs._recon_sampler(action="scaffold", slug="cos", repo_root=str(tmp_path))
    assert "action: scaffold" in other
    cos = (brands / "cos.md").read_text()
    assert cos.startswith("# Cos \u2014 reverse-engineering notes\n")
    assert "Storefront kind: `brand` | `retailer`" in cos


def test_list_harrods_samples(tmp_path):
    """Concrete request: list the samples captured so far for harrods."""
    missing = rs._recon_sampler(action="list", slug="harrods", repo_root=str(tmp_path))
    assert not missing.startswith("error:")
    assert "does not exist" in missing
    assert "count: 0" in missing

    directory = tmp_path / "docs" / "brands" / "samples" / "harrods"
    directory.mkdir(parents=True)
    (directory / "category-wall-page-1.json").write_text("{}\n", encoding="utf-8")
    out = rs._recon_sampler(action="list", slug="harrods", repo_root=str(tmp_path))
    assert "action: list" in out
    assert "count: 1" in out
    assert "category-wall-page-1.json" in out
    assert "bytes" in out


def test_save_text_writes_a_sample_without_fetching(monkeypatch, tmp_path):
    """save_text stores a body already in hand — no browser and no HTTP."""
    def boom(*_a, **_k):
        raise AssertionError("network was used")

    monkeypatch.setattr(rs, "_fetch_browser", boom)
    monkeypatch.setattr(rs, "_fetch_plain", boom)
    out = rs._recon_sampler(
        action="save_text",
        slug="harrods",
        name="country-switch-call",
        body='{"country":"GB"}',
        repo_root=str(tmp_path),
    )
    assert "network was used" not in out
    assert "action: save_text" in out
    sample = tmp_path / "docs" / "brands" / "samples" / "harrods" / "country-switch-call.json"
    assert json.loads(sample.read_text()) == {"country": "GB"}
    assert not (sample.parent / "REQUESTS.txt").exists()

    listed = json.dumps([{"id": i} for i in range(12)])
    rs._recon_sampler(
        action="save_text",
        slug="harrods",
        name="root-list",
        body=listed,
        repo_root=str(tmp_path),
    )
    wrapped = json.loads(
        (sample.parent / "root-list.json").read_text()
    )
    assert len(wrapped["items"]) == 3
    assert wrapped["_trimmed"]["$"] == 12


def test_browser_down_does_not_fall_back_to_plain(monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "_browser_reachable", lambda timeout=1.5: False)
    monkeypatch.setattr(
        rs, "_fetch_plain", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("plain fallback"))
    )
    out = rs._recon_sampler(
        action="fetch",
        slug="harrods",
        name="category-wall-page-1",
        url="https://www.harrods.com/api/catalogue",
        mode="browser",
        repo_root=str(tmp_path),
    )
    assert out.startswith("error:")
    assert "browser_connect" in out
    assert "localhost:9222" in out
    assert "Not falling back" in out
    assert "plain fallback" not in out
    assert not (tmp_path / "docs").exists()


def test_browser_fetch_does_not_navigate(monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "_browser_reachable", lambda timeout=1.5: True)

    class _Resp:
        status = 200

        def read(self):
            return json.dumps([{
                "type": "page",
                "url": "https://www.example.com/shopping",
                "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/1",
            }]).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def fake_urlopen(url, timeout=None):
        assert str(url).rstrip("/").endswith("/json")
        return _Resp()

    monkeypatch.setattr(rs.urllib.request, "urlopen", fake_urlopen)
    out = rs._recon_sampler(
        action="fetch",
        slug="harrods",
        name="category-wall-page-1",
        url="https://www.harrods.com/api/catalogue",
        mode="browser",
        repo_root=str(tmp_path),
    )
    assert out.startswith("error:")
    assert "will not navigate" in out
    assert "https://www.harrods.com" in out
    assert not (tmp_path / "docs" / "brands" / "samples").exists()


def test_browser_injection_does_not_change_the_page():
    import inspect

    js = rs._BROWSER_FETCH_JS
    source = inspect.getsource(rs._fetch_browser)
    assert "fetch(" in js
    for banned in ("location.href", "location.assign", "Page.navigate", "window.open"):
        assert banned not in js
        assert banned not in source


def test_existing_sample_is_not_clobbered_unless_forced(monkeypatch, tmp_path):
    bodies = [
        b'{"products":[{"sku":"A"}]}',
        b'{"products":[{"sku":"B"}]}',
        b'{"products":[{"sku":"C"}]}',
    ]

    def fake_browser(url, method, headers, body, timeout):
        return rs._Fetched(200, {"content-type": "application/json"}, bodies.pop(0), url)

    monkeypatch.setattr(rs, "_fetch_browser", fake_browser)
    kwargs = dict(
        action="fetch",
        slug="harrods",
        name="category-wall-page-1",
        url="https://www.harrods.com/api/catalogue",
        repo_root=str(tmp_path),
    )
    rs._recon_sampler(**kwargs)
    directory = tmp_path / "docs" / "brands" / "samples" / "harrods"
    original = directory / "category-wall-page-1.json"
    first = original.read_text()
    second = rs._recon_sampler(**kwargs)
    assert "already existed" in second
    assert "category-wall-page-1-2.json" in second
    assert original.read_text() == first
    assert (directory / "category-wall-page-1-2.json").is_file()
    forced = rs._recon_sampler(**kwargs, force=True)
    assert "already existed" not in forced
    assert '"C"' in original.read_text()


def test_html_trim_keeps_full_bytes_in_the_gzip(monkeypatch, tmp_path):
    raw = b"<html>" + (b"x" * (250 * 1024)) + b"TAILMARKER</html>"

    def fake_plain(url, method, headers, body, timeout):
        return rs._Fetched(200, {"content-type": "text/html"}, raw, url)

    monkeypatch.setattr(rs, "_fetch_plain", fake_plain)
    out = rs._recon_sampler(
        action="replay",
        slug="harrods",
        name="home",
        url="https://www.harrods.com/",
        mode="plain",
        repo_root=str(tmp_path),
    )
    assert "plain HTTP: OK" in out
    assert "bot page: no" in out
    sample = tmp_path / "docs" / "brands" / "samples" / "harrods" / "home.html"
    text = sample.read_text()
    assert "TAILMARKER" not in text
    assert "trimmed" in text
    assert gzip.decompress((sample.parent / "home.raw.html.gz").read_bytes()) == raw


def test_missing_url_is_an_error(tmp_path):
    out = rs._recon_sampler(
        action="fetch", slug="harrods", name="category-wall-page-1", repo_root=str(tmp_path)
    )
    assert out.startswith("error:")
    assert "url" in out
    bad = rs._recon_sampler(action="frobnicate", slug="harrods", repo_root=str(tmp_path))
    assert bad.startswith("error:")
    assert "action" in bad
