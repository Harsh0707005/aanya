"""Keeping people on the shared server away from the server's own network when
a feature fetches a web address they named (server-side request forgery)."""

import http.server
import threading
import urllib.error

import pytest

from orchestrator import net_guard


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/to-metadata":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
            return
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/final")
            self.end_headers()
            return
        body = b"hello from a local page"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # silence
        pass


@pytest.fixture
def local_server():
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",       # the cloud's credentials
    "http://127.0.0.1:9/",
    "http://localhost:9/",
    "http://[::1]:9/",
    "http://[::ffff:127.0.0.1]:9/",                   # loopback dressed as IPv6
    "http://10.0.0.5/",
    "http://192.168.1.1/",
    "http://172.16.0.1/",
    "http://100.64.0.1/",                              # carrier-grade NAT
    "http://0.0.0.0:9/",
])
def test_internal_addresses_are_refused(url):
    with pytest.raises(net_guard.Refused):
        net_guard.fetch_bytes(url, enforce=True, timeout=3)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/x", "gopher://x/", "javascript:alert(1)", "http:///nohost"])
def test_only_http_and_https_with_a_host(url):
    with pytest.raises(net_guard.Refused):
        net_guard.fetch_bytes(url, enforce=True, timeout=3)


def test_other_spellings_of_loopback_are_refused():
    # decimal and short forms resolve to 127.0.0.1 on this machine; either the
    # guard refuses or the name doesn't resolve. It must never connect.
    for url in ("http://2130706433:9/", "http://0x7f.0.0.1:9/", "http://127.1:9/"):
        with pytest.raises((net_guard.Refused, urllib.error.URLError)):
            net_guard.fetch_bytes(url, enforce=True, timeout=3)


def test_a_redirect_to_a_non_web_address_is_refused():
    import urllib.request

    req = urllib.request.Request("http://example.com/start")
    for target in ("file:///etc/passwd", "ftp://example.com/x", "gopher://x/"):
        with pytest.raises(net_guard.Refused):
            net_guard._Redirects().redirect_request(req, None, 302, "Found", {}, target)


def test_a_public_page_that_redirects_to_the_metadata_address_is_refused(local_server, monkeypatch):
    # The first page counts as "public" (only 127.0.0.1 is allowed through, as a
    # stand-in); its redirect to the cloud metadata address must still be stopped
    # when the connection to it is made.
    monkeypatch.setattr(net_guard, "_blocked_ip",
                        lambda ip: str(ip) != "127.0.0.1" and not ip.is_global)
    with pytest.raises(net_guard.Refused):
        net_guard.fetch_bytes(local_server + "/to-metadata", enforce=True, timeout=3)


def test_the_opener_has_no_proxy_handler():
    names = {type(h).__name__ for h in net_guard._opener().handlers}
    assert "ProxyHandler" not in names


def test_an_allowed_fetch_follows_redirects_and_is_capped(local_server, monkeypatch):
    monkeypatch.setattr(net_guard, "_blocked_ip", lambda ip: False)   # stand in for a public address
    assert net_guard.fetch_text(local_server + "/redirect", enforce=True) == "hello from a local page"
    assert len(net_guard.fetch_bytes(local_server + "/", enforce=True, max_bytes=5)) == 5


def test_without_the_restriction_a_local_page_can_be_fetched(local_server):
    assert net_guard.fetch_text(local_server + "/", enforce=False) == "hello from a local page"


def test_the_restriction_is_for_ordinary_people_on_the_production_server(monkeypatch):
    from orchestrator import deployment, user_scope

    monkeypatch.setattr(deployment, "is_production", lambda: False)
    assert net_guard.applies() is False
    monkeypatch.setattr(deployment, "is_production", lambda: True)
    monkeypatch.setattr(user_scope, "is_owner", lambda uid=None: False)
    assert net_guard.applies() is True
    monkeypatch.setattr(user_scope, "is_owner", lambda uid=None: True)
    assert net_guard.applies() is False


def test_web_search_fetch_refuses_the_metadata_address(monkeypatch):
    from orchestrator.tools import web_search

    monkeypatch.setattr(net_guard, "applies", lambda: True)
    out = web_search._plain_http_fetch("http://169.254.169.254/latest/meta-data/iam/", "test")
    assert out.startswith("error:") and "private or local" in out


def test_learn_references_refuse_the_metadata_address(monkeypatch):
    from orchestrator.learn import references

    monkeypatch.setattr(net_guard, "applies", lambda: True)
    got = references._gather_url("http://127.0.0.1:9/secret")
    assert got["ok"] is False and "private or local" in got["error"]
