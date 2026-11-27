"""Hermetic tests for sitemap_recon. No live storefronts."""

import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from orchestrator.tools import sitemap_recon as rs
from orchestrator.tools.registry import get_schemas, parallel_safe

_NAP = "https://www.net-a-porter.com"
_SAKS = "https://www.saksfifthavenue.com"
_SECRET = "SUPERSECRET99"
_AKAMAI_A = "SECRETCOOKIEVALUE"
_AKAMAI_B = "OTHERSECRET99"


def _xml_header():
    return '<?xml version="1.0" encoding="UTF-8"?>'


def _index(locs):
    body = "".join(f"<sitemap><loc>{loc}</loc></sitemap>" for loc in locs)
    return (
        _xml_header()
        + '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + body
        + "</sitemapindex>"
    )


def _product(loc, langs):
    links = "".join(
        f'<xhtml:link rel="alternate" hreflang="{lang}" href="{loc}"/>'
        for lang in langs
    )
    return f"<url><loc>{loc}</loc>{links}</url>"


def _page(loc):
    return f"<url><loc>{loc}</loc></url>"


def _urlset(parts):
    return (
        _xml_header()
        + '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        + 'xmlns:xhtml="http://www.w3.org/1999/xhtml">'
        + "".join(parts)
        + "</urlset>"
    )


def _nap_en_gb():
    base = f"{_NAP}/en-gb/shop/product"
    return _urlset(
        [
            _product(f"{base}/gucci/dress/1001001", ["en-gb", "en-us"]),
            _product(f"{base}/prada/bag/1001002", ["en-gb"]),
            _product(f"{base}/loewe/coat/1001004", ["en-gb", "en-us"]),
            _product(f"{base}/gucci/shoe/1001005", ["en-gb", "en-us"]),
            _page(f"{_NAP}/en-gb/shop/clothing"),
            _page(f"{_NAP}/account/secret"),
        ]
    )


def _nap_en_us():
    base = f"{_NAP}/en-us/shop/product"
    return _urlset(
        [
            _product(f"{base}/gucci/dress/1001001", ["en-gb", "en-us"]),
            _product(f"{base}/loewe/shoe/1001003", ["en-us"]),
        ]
    )


def _nap_routes():
    headers = {
        "server": "nginx",
        "content-type": "application/xml",
        "set-cookie": f"sid={_SECRET}",
    }
    robots = (
        "User-agent: *\n"
        "Disallow: /account\n"
        f"Sitemap: {_NAP}/sitemap.xml\n"
    )
    return {
        f"{_NAP}/robots.txt": {"status": 200, "body": robots, "headers": {"server": "nginx", "content-type": "text/plain"}},
        f"{_NAP}/sitemap.xml": {
            "status": 200,
            "body": _index([f"{_NAP}/sitemap_en-gb.xml", f"{_NAP}/sitemap_en-us.xml"]),
            "headers": headers,
        },
        f"{_NAP}/sitemap_en-gb.xml": {"status": 200, "body": _nap_en_gb(), "headers": headers},
        f"{_NAP}/sitemap_en-us.xml": {"status": 200, "body": _nap_en_us(), "headers": headers},
        f"{_NAP}/en-gb/shop/product/gucci/dress/1001001": {
            "status": 200,
            "body": "<html><body>dress page</body></html>",
            "headers": {"server": "nginx", "content-type": "text/html"},
        },
    }


def _install(monkeypatch, routes, default=None):
    calls = []

    def fake(url, timeout, impersonate=None):
        calls.append((url, impersonate))
        spec = routes(url, impersonate) if callable(routes) else routes.get(url)
        if spec is None:
            spec = default or {
                "status": 404,
                "body": "<html>nginx 404 not found</html>",
                "headers": {"server": "nginx", "content-type": "text/html"},
            }
        body = spec["body"]
        if isinstance(body, str):
            body = body.encode("utf-8")
        mode = "plain" if impersonate is None else f"curlcffi:{impersonate}"
        return rs._Resp(
            spec.get("status", 200),
            spec.get("headers") or {},
            body,
            url,
            mode,
            spec.get("error", ""),
        )

    monkeypatch.setattr(rs, "_http_get", fake)
    return calls


def _called(calls):
    return [url for url, _imp in calls]


def _walk_kwargs(tmp_path, **extra):
    base = {
        "slug": "net-a-porter",
        "repo_root": str(tmp_path),
        "concurrency": 1,
        "timeout": 5,
    }
    base.update(extra)
    return base


def test_source_is_ascii():
    Path(rs.__file__).read_text(encoding="utf-8").encode("ascii")


def test_schema_registers_five_actions():
    schemas = get_schemas(["sitemap_recon"])
    assert len(schemas) == 1
    schema = schemas[0]
    assert schema["parameters"]["required"] == ["action"]
    assert schema["parameters"]["properties"]["action"]["enum"] == [
        "access",
        "walk",
        "compare",
        "search_ids",
        "list",
    ]
    assert "Acme Reports" in schema["description"]
    assert "curl_cffi" in schema["description"]
    assert parallel_safe("sitemap_recon") is False


def test_walk_net_a_porter_en_gb_catalogue_brand_and_join_key(monkeypatch, tmp_path):
    calls = _install(monkeypatch, _nap_routes())
    text = rs._sitemap_recon(
        action="walk",
        url=f"{_NAP}/sitemap.xml",
        locale="en-gb",
        **_walk_kwargs(tmp_path),
    )
    assert text.startswith("action: walk")
    assert "catalogue size: 4 unique product ids" in text
    assert "join key: last path segment" in text
    assert "gucci: 2" in text
    assert "prada: 1" in text
    assert "loewe: 1" in text
    assert "sets vary per product: yes" in text
    assert "over-counts availability" in text
    assert "sitemap XML carries no price, stock, or currency" in text
    assert "id lengths uniform: yes" in text
    assert f"{_NAP}/sitemap_en-us.xml" not in _called(calls)
    assert f"{_NAP}/sitemap_en-gb.xml" in _called(calls)
    sample_dir = tmp_path / "docs" / "brands" / "samples" / "net-a-porter"
    requests = (sample_dir / "REQUESTS.txt").read_text(encoding="utf-8")
    assert "curlcffi:chrome131" in requests
    assert "GET" in requests
    assert f"{_NAP}/sitemap_en-gb.xml" in requests
    assert " 200 " in requests
    raws = list(sample_dir.glob("*.raw.xml.gz"))
    assert raws
    joined = b"".join(gzip.decompress(path.read_bytes()) for path in raws)
    assert b"1001001" in joined
    blob = "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in sample_dir.iterdir() if path.suffix != ".gz")
    assert _SECRET not in text
    assert _SECRET not in blob
    assert _SECRET not in gzip.decompress(raws[0].read_bytes()).decode("utf-8", "replace")
    headers = next(sample_dir.glob("sitemap_en-gb.headers")).read_text(encoding="utf-8")
    assert "set-cookie-names: sid" in headers
    assert _SECRET not in headers


def test_access_then_walk_net_a_porter_sitemap_en_gb(monkeypatch, tmp_path):
    calls = _install(monkeypatch, _nap_routes())
    access = rs._sitemap_recon(
        action="access",
        host="www.net-a-porter.com",
        locale="en-gb",
        slug="net-a-porter",
        repo_root=str(tmp_path),
        save=False,
        timeout=5,
    )
    assert access.startswith("action: access")
    assert "sitemap tree: browserless-plain" in access
    assert "plain: 200" in access
    assert "curlcffi:chrome131: 200" in access
    called = access.split("urls called:", 1)[1]
    assert f"{_NAP}/robots.txt" in called
    assert f"{_NAP}/sitemap.xml" in called
    assert f"{_NAP}/sitemap_en-gb.xml" in called
    assert f"{_NAP}/en-gb/shop/product/gucci/dress/1001001" in called
    assert "/account" not in called
    assert f"{_NAP}/sitemap_en-us.xml" not in called
    calls.clear()
    walk = rs._sitemap_recon(
        action="walk",
        url=f"{_NAP}/sitemap_en-gb.xml",
        **_walk_kwargs(tmp_path, save=False),
    )
    assert "catalogue size: 4 unique product ids" in walk
    assert "join key: last path segment" in walk
    assert "gucci: 2" in walk
    assert "/shop/product/" not in "\n".join(_called(calls)).replace(f"{_NAP}/sitemap_en-gb.xml", "")


def test_compare_net_a_porter_locales_and_proof_pair(monkeypatch, tmp_path):
    _install(monkeypatch, _nap_routes())
    text = rs._sitemap_recon(
        action="compare",
        host="www.net-a-porter.com",
        locales=["en-gb", "en-us"],
        **_walk_kwargs(tmp_path),
    )
    assert "locale en-gb: 4 unique ids" in text
    assert "locale en-us: 2 unique ids" in text
    assert "pairwise en-gb vs en-us: intersection 1, only en-gb 3, only en-us 1" in text
    assert "all-locales intersection: 1" in text
    assert "union: 5" in text
    assert "proof product id: 1001001" in text
    assert f"{_NAP}/en-gb/shop/product/gucci/dress/1001001" in text
    assert f"{_NAP}/en-us/shop/product/gucci/dress/1001001" in text
    assert "sitemap XML carries no price, stock, or currency" in text
    proof_line = next(line for line in text.splitlines() if line.startswith("proof sample:"))
    proof = Path(proof_line.split("proof sample:", 1)[1].strip())
    body = proof.read_text(encoding="utf-8")
    assert "<url" in body
    assert body.count("1001001") >= 2
    assert "/en-gb/" in body
    assert "/en-us/" in body
    assert _SECRET not in text
    assert _SECRET not in body


def test_selfridges_access_posture_blocks_walk(monkeypatch, tmp_path):
    def routes(url, impersonate):
        if "selfridges.com" not in url:
            return None
        return {
            "status": 403,
            "body": "errors.edgesuite.net Reference denied",
            "headers": {
                "server": "AkamaiGHost",
                "server-timing": "ak_p; desc=1",
                "set-cookie": f"_abck={_AKAMAI_A}\nbm_sz={_AKAMAI_B}",
            },
        }

    calls = _install(monkeypatch, routes)
    access = rs._sitemap_recon(
        action="access",
        host="www.selfridges.com",
        slug="selfridges",
        repo_root=str(tmp_path),
        save=False,
        timeout=5,
    )
    assert "browser-required for the sitemap tree" in access
    assert "signature: akamai" in access
    assert "edge 403" in access
    assert "origin 404" not in access
    assert _AKAMAI_A not in access
    assert _AKAMAI_B not in access
    assert "_abck" in access
    assert "bm_sz" in access
    assert "/product/" not in access
    assert len(calls) == 4
    calls.clear()
    walk = rs._sitemap_recon(
        action="walk",
        url="https://www.selfridges.com/sitemap.xml",
        slug="selfridges",
        repo_root=str(tmp_path),
        save=False,
        concurrency=1,
        timeout=5,
    )
    assert "browser-required for the sitemap tree" in walk
    assert "catalogue size: 0 unique product ids" in walk
    assert "/product/" not in "\n".join(_called(calls))
    assert len(calls) == 2


def test_walk_saks_brand_segment_and_product_id_counts(monkeypatch, tmp_path):
    a_urls = [
        f"{_SAKS}/product/gucci/5005001",
        f"{_SAKS}/product/gucci/5005002",
        f"{_SAKS}/product/prada/5005003",
        f"{_SAKS}/product/loewe/5005004",
    ]
    b_urls = [f"{_SAKS}/product/gucci/5005005"]
    routes = {
        f"{_SAKS}/sitemap.xml": {
            "status": 200,
            "body": _index([f"{_SAKS}/sitemap-products-a.xml", f"{_SAKS}/sitemap-products-b.xml"]),
            "headers": {"content-type": "application/xml"},
        },
        f"{_SAKS}/sitemap-products-a.xml": {
            "status": 200,
            "body": _urlset([_page(url) for url in a_urls]),
            "headers": {"content-type": "application/xml"},
        },
        f"{_SAKS}/sitemap-products-b.xml": {
            "status": 200,
            "body": _urlset([_page(url) for url in b_urls]),
            "headers": {"content-type": "application/xml"},
        },
    }
    _install(monkeypatch, routes)
    text = rs._sitemap_recon(
        action="walk",
        url=f"{_SAKS}/sitemap.xml",
        slug="saksfifthavenue",
        repo_root=str(tmp_path),
        concurrency=1,
        save=False,
        timeout=5,
    )
    assert "catalogue size: 5 unique product ids" in text
    assert "join key: last path segment" in text
    assert "gucci: 3" in text
    assert "prada: 1" in text
    assert "loewe: 1" in text
    assert "id lengths uniform: yes" in text
    assert "child sitemaps walked: 2" in text
    assert "max per child: 4" in text
    assert "min per child: 1" in text
    assert "sitemap-products-b.xml" in text
    assert "the partition is not uniform" in text
    assert "hreflang alternates: none present" in text
    assert "sitemap XML carries no price, stock, or currency" in text


def test_search_ids_returns_loc_and_hreflang(monkeypatch, tmp_path):
    _install(monkeypatch, _nap_routes())
    text = rs._sitemap_recon(
        action="search_ids",
        url=f"{_NAP}/sitemap_en-gb.xml",
        product_id="1001001",
        product_ids=["1001999"],
        slug="net-a-porter",
        repo_root=str(tmp_path),
        save=False,
        concurrency=1,
        timeout=5,
    )
    assert "action: search_ids" in text
    assert f"product id 1001001: {_NAP}/en-gb/shop/product/gucci/dress/1001001" in text
    assert "hreflang: en-gb, en-us" in text
    assert "product id 1001999: not found" in text
    assert "sitemap XML carries no price, stock, or currency" in text


def test_list_samples_missing_then_present(monkeypatch, tmp_path):
    missing = rs._sitemap_recon(action="list", slug="net-a-porter", repo_root=str(tmp_path))
    assert not missing.startswith("error:")
    assert "does not exist" in missing
    assert "count: 0" in missing
    _install(monkeypatch, _nap_routes())
    rs._sitemap_recon(
        action="walk",
        url=f"{_NAP}/sitemap_en-gb.xml",
        **_walk_kwargs(tmp_path),
    )
    listed = rs._sitemap_recon(action="list", slug="net-a-porter", repo_root=str(tmp_path))
    assert "REQUESTS.txt" in listed
    assert "bytes" in listed
    assert "count: 0" not in listed
    assert not listed.startswith("error:")


def test_plain_blocked_curlcffi_and_extra_impersonation(monkeypatch, tmp_path):
    host = "https://shop.example"
    sitemap = _urlset([_page(f"{host}/product/gucci/42")])

    def curl_opens(url, impersonate):
        if impersonate:
            return {"status": 200, "body": sitemap, "headers": {"content-type": "application/xml", "server": "nginx"}}
        return {
            "status": 403,
            "body": "<html>just a moment</html>",
            "headers": {"server": "cloudflare", "content-type": "text/html"},
        }

    def only_extra(url, impersonate):
        if impersonate == "chrome120":
            return {"status": 200, "body": sitemap, "headers": {"content-type": "application/xml", "server": "nginx"}}
        return {
            "status": 403,
            "body": "<html>just a moment</html>",
            "headers": {"server": "cloudflare", "content-type": "text/html"},
        }

    _install(monkeypatch, curl_opens)
    blocked = rs._sitemap_recon(
        action="access",
        host="shop.example",
        slug="shop",
        repo_root=str(tmp_path),
        save=False,
        timeout=5,
    )
    assert "sitemap tree: browserless-curlcffi" in blocked
    assert "signature: cloudflare" in blocked
    _install(monkeypatch, only_extra)
    opened = rs._sitemap_recon(
        action="access",
        host="shop.example",
        impersonate="chrome131",
        impersonate_list=["chrome120"],
        slug="shop",
        repo_root=str(tmp_path),
        save=False,
        timeout=5,
    )
    assert "sitemap tree: browserless-curlcffi" in opened
    assert "curlcffi:chrome120: 200" in opened


def test_curl_cffi_missing_falls_back(monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "_curl_requests", lambda: None)
    _install(
        monkeypatch,
        {
            "https://shop.example/robots.txt": {"status": 200, "body": "User-agent: *\n", "headers": {"content-type": "text/plain"}},
            "https://shop.example/sitemap.xml": {
                "status": 200,
                "body": _urlset([_page("https://shop.example/product/gucci/42")]),
                "headers": {"content-type": "application/xml"},
            },
        },
    )
    text = rs._sitemap_recon(
        action="access",
        host="shop.example",
        slug="shop",
        repo_root=str(tmp_path),
        save=False,
        timeout=5,
    )
    assert "curl_cffi is not installed" in text
    assert "impersonation posture could not be tested" in text
    assert "sitemap tree: browserless-plain" in text
    assert "browser-required" not in text


def test_origin_404_is_not_an_edge_block(monkeypatch, tmp_path):
    _install(
        monkeypatch,
        {
            "https://shop.example/robots.txt": {
                "status": 404,
                "body": "<html>nginx 404 not found</html>",
                "headers": {"server": "nginx", "content-type": "text/html"},
            },
            "https://shop.example/sitemap.xml": {
                "status": 404,
                "body": "<html>apache 404 not found</html>",
                "headers": {"server": "Apache", "content-type": "text/html"},
            },
        },
    )
    text = rs._sitemap_recon(
        action="access",
        host="shop.example",
        slug="shop",
        repo_root=str(tmp_path),
        save=False,
        timeout=5,
    )
    assert "origin 404" in text
    assert "browser-required" not in text
    assert "verdict: blocked" in text


def test_existing_sample_gets_suffix(monkeypatch, tmp_path):
    routes = {
        "https://shop.example/sitemap.xml": {
            "status": 200,
            "body": _urlset([_page("https://shop.example/product/gucci/42")]),
            "headers": {"content-type": "application/xml"},
        }
    }
    _install(monkeypatch, routes)
    kwargs = {
        "action": "walk",
        "url": "https://shop.example/sitemap.xml",
        "slug": "shop",
        "repo_root": str(tmp_path),
        "concurrency": 1,
        "timeout": 5,
    }
    first = rs._sitemap_recon(**kwargs)
    original = (tmp_path / "docs" / "brands" / "samples" / "shop" / "sitemap.xml").read_bytes()
    second = rs._sitemap_recon(**kwargs)
    assert "already existed" in second
    renamed = tmp_path / "docs" / "brands" / "samples" / "shop" / "sitemap-2.xml"
    assert renamed.is_file()
    assert (tmp_path / "docs" / "brands" / "samples" / "shop" / "sitemap.xml").read_bytes() == original
    assert "catalogue size: 1" in first


def test_gzip_child_is_parsed(monkeypatch, tmp_path):
    xml = _urlset([_page("https://shop.example/product/gucci/424242")]).encode("utf-8")
    routes = {
        "https://shop.example/sitemap.xml": {
            "status": 200,
            "body": _index(["https://shop.example/products.xml.gz"]),
            "headers": {"content-type": "application/xml"},
        },
        "https://shop.example/products.xml.gz": {
            "status": 200,
            "body": gzip.compress(xml),
            "headers": {"content-type": "application/gzip"},
        },
    }
    _install(monkeypatch, routes)
    text = rs._sitemap_recon(
        action="walk",
        url="https://shop.example/sitemap.xml",
        slug="shop",
        repo_root=str(tmp_path),
        concurrency=1,
        save=False,
        timeout=5,
    )
    assert "catalogue size: 1 unique product ids" in text
    assert "424242" not in text or "gucci: 1" in text
    assert "gucci: 1" in text


def test_plain_urllib_fetches_gzip_child_with_contactable_ua(monkeypatch, tmp_path):
    seen = []
    xml = _urlset([_page("http://127.0.0.1/product/gucci/777")]).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("User-Agent", ""))
            if self.path == "/sitemap.xml":
                port = self.server.server_address[1]
                body = _index([f"http://127.0.0.1:{port}/products.xml.gz"]).encode("utf-8")
                ctype = "application/xml"
            elif self.path == "/products.xml.gz":
                body = gzip.compress(xml.replace(b"http://127.0.0.1/product", f"http://127.0.0.1:{self.server.server_address[1]}/product".encode()))
                ctype = "application/gzip"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(rs, "_curl_requests", lambda: None)
    try:
        port = server.server_address[1]
        text = rs._sitemap_recon(
            action="walk",
            url=f"http://127.0.0.1:{port}/sitemap.xml",
            slug="local",
            repo_root=str(tmp_path),
            concurrency=1,
            save=False,
            timeout=5,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert "catalogue size: 1 unique product ids" in text
    assert "gucci: 1" in text
    assert "curl_cffi is not installed" in text
    assert seen
    assert all("Chrome/131" in ua and "AanyaSitemapRecon/1.0" in ua for ua in seen)
    assert all("Python-urllib" not in ua for ua in seen)


def test_three_consecutive_failures_stop(monkeypatch, tmp_path):
    index = _index([f"https://shop.example/c{n}.xml" for n in range(1, 5)])
    routes = {
        "https://shop.example/sitemap.xml": {
            "status": 200,
            "body": index,
            "headers": {"content-type": "application/xml"},
        }
    }
    for n in range(1, 5):
        routes[f"https://shop.example/c{n}.xml"] = {
            "status": 500,
            "body": "nope",
            "headers": {"content-type": "text/plain"},
        }
    calls = _install(monkeypatch, routes)
    text = rs._sitemap_recon(
        action="walk",
        url="https://shop.example/sitemap.xml",
        slug="shop",
        repo_root=str(tmp_path),
        concurrency=1,
        save=False,
        timeout=5,
    )
    assert "stopped after 3 consecutive failures" in text
    assert "https://shop.example/c4.xml" not in _called(calls)
    assert "https://shop.example/c3.xml" in _called(calls)


def test_nonuniform_id_lengths_are_not_coerced(monkeypatch, tmp_path):
    routes = {
        "https://shop.example/sitemap.xml": {
            "status": 200,
            "body": _urlset(
                [
                    _page("https://shop.example/product/acme/12"),
                    _page("https://shop.example/product/acme/1234567"),
                ]
            ),
            "headers": {"content-type": "application/xml"},
        }
    }
    _install(monkeypatch, routes)
    text = rs._sitemap_recon(
        action="walk",
        url="https://shop.example/sitemap.xml",
        slug="shop",
        repo_root=str(tmp_path),
        concurrency=1,
        save=False,
        timeout=5,
    )
    assert "not uniform" in text
    assert "not coerced to int" in text
    assert "catalogue size: 2 unique product ids" in text


def test_missing_arguments_return_errors(tmp_path):
    assert rs._sitemap_recon(action="walk", repo_root=str(tmp_path)).startswith("error:")
    assert rs._sitemap_recon(action="nope").startswith("error:")
    assert rs._sitemap_recon(
        action="compare",
        host="www.net-a-porter.com",
        locales=["en-gb"],
        repo_root=str(tmp_path),
        save=False,
    ).startswith("error:")
    assert rs._sitemap_recon(action="search_ids", url=f"{_NAP}/sitemap.xml", save=False).startswith("error:")
