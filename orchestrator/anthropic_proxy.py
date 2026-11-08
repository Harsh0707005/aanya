"""A loopback proxy that lends the server's Anthropic credential to a
sandboxed Claude Code run without ever handing it the key.

A confined user's agent runs in a sandbox with a minimal environment (see
agent_sandbox.py). It still has to call the Anthropic API, and Claude Code
reads its credential from the environment — so anything placed there could
be printed by a `cat`/`env` the user asks for. Instead the sandbox gets
``ANTHROPIC_BASE_URL=http://127.0.0.1:<port>`` and a placeholder key; this
proxy strips whatever credential arrives, adds the real one and forwards the
request to api.anthropic.com, streaming the response back as it comes (the
API streams SSE, so bodies are relayed chunk by chunk, never buffered).

Credential, in order: ``CLAUDE_CODE_OAUTH_TOKEN`` (a long-lived token from
`claude setup-token`, sent as a Bearer) else ``ANTHROPIC_API_KEY`` (sent as
x-api-key). One server per process, started lazily, bound to 127.0.0.1 on an
ephemeral port. Not reachable from the network; a sandboxed process can only
spend the credential, not read it.
"""

from __future__ import annotations

import http.client
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

PLACEHOLDER_KEY = "aanya-sandbox-proxy"
_UPSTREAM_DEFAULT = "https://api.anthropic.com"
_HOP_BY_HOP = {
    "host", "connection", "keep-alive", "transfer-encoding", "content-length",
    "authorization", "x-api-key", "proxy-authorization", "te", "trailer", "upgrade",
}
_CHUNK = 64 * 1024

_lock = threading.Lock()
_server: ThreadingHTTPServer | None = None
_base_url: str | None = None


def upstream() -> str:
    return (os.environ.get("AANYA_ANTHROPIC_UPSTREAM") or _UPSTREAM_DEFAULT).rstrip("/")


def credential_headers() -> dict[str, str]:
    """The real credential as request headers, or {} when none is configured."""
    token = (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
    if token:
        return {"Authorization": f"Bearer {token}"}
    key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if key:
        return {"x-api-key": key}
    return {}


def has_credential() -> bool:
    return bool(credential_headers())


OAUTH_BETA = "oauth-2025-04-20"


def with_credential(headers: dict[str, str]) -> dict[str, str]:
    """Add the real credential to an outgoing header dict. A subscription
    token is only accepted by the API alongside the ``oauth-2025-04-20`` beta
    flag, which Claude Code sends itself when it knows it is in OAuth mode —
    but inside the sandbox it holds a placeholder API key and does not, so the
    proxy adds the flag to whatever ``anthropic-beta`` list arrived."""
    cred = credential_headers()
    headers.update(cred)
    if "Authorization" in cred:
        key = next((k for k in headers if k.lower() == "anthropic-beta"), "anthropic-beta")
        flags = [f.strip() for f in (headers.get(key) or "").split(",") if f.strip()]
        if OAUTH_BETA not in flags:
            flags.append(OAUTH_BETA)
        headers[key] = ",".join(flags)
    return headers


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "aanya-anthropic-proxy"

    def log_message(self, *_args):  # noqa: D401 — quiet
        return

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP_BY_HOP}
        with_credential(headers)
        parts = urlsplit(upstream())
        conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(parts.hostname, parts.port, timeout=600)
        try:
            headers["Host"] = parts.netloc
            if body is not None:
                headers["Content-Length"] = str(len(body))
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in {"transfer-encoding", "content-length", "connection"}:
                    continue
                self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = resp.read(_CHUNK)
                if not chunk:
                    break
                self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception as exc:  # noqa: BLE001 — report upstream trouble as a 502
            try:
                payload = f'{{"type":"error","error":{{"type":"proxy_error","message":"{type(exc).__name__}: {exc}"}}}}'.encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
            except Exception:  # noqa: BLE001
                pass
        finally:
            conn.close()
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _forward


def start() -> str | None:
    """Start (once) and return the base URL, or None when no credential is
    configured — the caller then leaves the agent to its own auth."""
    global _server, _base_url
    if not has_credential():
        return None
    with _lock:
        if _base_url:
            return _base_url
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        srv.daemon_threads = True
        t = threading.Thread(target=srv.serve_forever, name="anthropic-proxy", daemon=True)
        t.start()
        _server = srv
        _base_url = f"http://127.0.0.1:{srv.server_address[1]}"
        return _base_url


def stop() -> None:
    global _server, _base_url
    with _lock:
        if _server is not None:
            _server.shutdown()
            _server.server_close()
        _server, _base_url = None, None
