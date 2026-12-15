"""Fetch a web address on behalf of a person without letting them reach the
server's own network.

Why: on the shared server, anything that fetches "a URL the person named" can
be pointed at the machine itself (127.0.0.1: the app, the web server's admin
port), at its private network, or at the cloud's metadata address
(169.254.169.254, which holds the machine's cloud credentials). The person
names the address, the server fetches it, and they read the answer. This is
called server-side request forgery.

What this does, for an ordinary person on the production server (the owner,
and development, are not restricted, so a local page can still be fetched):

- only http and https;
- the address that is actually connected to must be a public one. The check
  runs on the connection itself, after the name has been resolved, so a name
  that answers a public address to a check and a private one to the real
  connection (DNS rebinding) is refused too;
- every redirect is checked again, since a public page can redirect to
  http://127.0.0.1/;
- no proxies, and the body is capped.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request

from . import deployment, user_scope

MAX_BYTES_DEFAULT = 5_000_000
_MAX_REDIRECTS = 5


class Refused(Exception):
    """The address may not be fetched from this server."""


def applies() -> bool:
    """Is the restriction on for the person making this call?"""
    if not deployment.is_production():
        return False
    try:
        return not user_scope.is_owner(user_scope.effective_user_id())
    except Exception:
        return True  # when in doubt, restrict


def _blocked_ip(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # "Not globally routable" covers loopback, private ranges, link-local (the
    # metadata address), carrier-grade NAT, reserved, multicast and unspecified.
    return not ip.is_global


def _check_scheme_and_host(url: str) -> tuple[str, int]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise Refused("only http and https addresses can be fetched")
    host = parts.hostname
    if not host:
        raise Refused("that address has no host")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise Refused("that address has an invalid port") from None
    return host, port


def _connect_checked(host: str, port: int, timeout, source_address):
    """Resolve once, refuse non-public answers, and connect to an address we
    checked (not to the name again)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise urllib.error.URLError(f"could not resolve {host}") from exc
    last: Exception | None = None
    for family, socktype, proto, _canon, sockaddr in infos:
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if _blocked_ip(ip):
            raise Refused("that address is a private or local one, which can't be fetched from aanya's server")
        try:
            return socket.create_connection(sockaddr[:2], timeout, source_address)
        except OSError as exc:
            last = exc
    raise urllib.error.URLError(str(last) if last else f"could not connect to {host}")


class _HTTPConn(http.client.HTTPConnection):
    def connect(self):
        self.sock = _connect_checked(self.host, self.port, self.timeout, self.source_address)


class _HTTPSConn(http.client.HTTPSConnection):
    def connect(self):
        sock = _connect_checked(self.host, self.port, self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConn, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConn, req)


class _Redirects(urllib.request.HTTPRedirectHandler):
    max_redirections = _MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_scheme_and_host(urllib.parse.urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener() -> urllib.request.OpenerDirector:
    # Built by hand so there is no proxy handler and nothing else in the way.
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.HTTPDefaultErrorHandler(), _Redirects(), _HTTPHandler(),
                    _HTTPSHandler(), urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def fetch_bytes(url: str, *, timeout: float = 20, max_bytes: int = MAX_BYTES_DEFAULT,
                headers: dict | None = None, enforce: bool | None = None,
                method: str | None = None, data: bytes | None = None) -> bytes:
    """GET `url` (or send `data` with `method`). With the restriction on, a
    private address raises Refused. With it off this is an ordinary capped request."""
    enforce = applies() if enforce is None else enforce
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    if not enforce:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (owner / development)
            return resp.read(max_bytes)
    _check_scheme_and_host(url)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            return resp.read(max_bytes)
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, Refused):
            raise exc.reason from None
        raise


def fetch_text(url: str, **kw) -> str:
    return fetch_bytes(url, **kw).decode("utf-8", errors="replace")
