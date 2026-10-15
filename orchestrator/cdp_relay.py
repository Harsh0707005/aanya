"""A relay between Playwright and aanya's Chrome that keeps Chrome in the background.

Measured on macOS (Chrome 155): three DevTools commands bring Chrome to the
front and take keyboard focus from whatever the user is doing:

    Target.createTarget            a new tab (even with background: true)
    Target.activateTarget          switching tabs
    Page.bringToFront              switching tabs

Navigating, reading the page, clicking and typing in an existing tab do not.
And `Target.createTarget` with `newWindow: true, background: true` opens the
tab without taking focus. Playwright always uses the focus-taking forms.

So Playwright talks to this relay instead of Chrome. It forwards everything
unchanged except: new tabs are opened as background windows, and the two
"bring forward" commands are answered here without reaching Chrome. Nothing is
lost by skipping them: Playwright only needs a tab to be the one it works on,
and screenshots and input work on a background tab.

`macos_focus.user_keeps_focus()` stays around each call as a backstop for the
one case the relay can't see: a page opening a popup itself (window.open).

AANYA_BROWSER_FOREGROUND=1 turns the relay off (Playwright then talks to
Chrome directly). AANYA_BROWSER_RELAY_PORT picks its port (default 9223).
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import urllib.request
from urllib.parse import urlsplit

KEEPS_FOCUS = {"Target.activateTarget", "Page.bringToFront"}
_MARK = "/aanya-cdp-relay"

_lock = threading.Lock()
_started: dict[str, str] = {}  # upstream http endpoint -> relay http endpoint


def enabled() -> bool:
    return os.environ.get("AANYA_BROWSER_FOREGROUND", "").strip() != "1"


def relay_port() -> int:
    try:
        return int(os.environ.get("AANYA_BROWSER_RELAY_PORT", "9223"))
    except ValueError:
        return 9223


def rewrite_client_message(raw: str) -> tuple[str | None, str | None]:
    """(message to send to Chrome, or None) and (reply to send back, or None).

    Pure, so it can be tested without a browser.
    """
    try:
        msg = json.loads(raw)
    except ValueError:
        return raw, None
    if not isinstance(msg, dict):
        return raw, None
    method = msg.get("method")
    if method in KEEPS_FOCUS:
        reply = {"id": msg.get("id"), "result": {}}
        if msg.get("sessionId"):
            reply["sessionId"] = msg["sessionId"]
        return None, json.dumps(reply)
    if method == "Target.createTarget":
        params = dict(msg.get("params") or {})
        params["background"] = True
        params["newWindow"] = True
        msg["params"] = params
        return json.dumps(msg), None
    return raw, None


def _rewrite_ws_url(url: str, relay_host: str) -> str:
    parts = urlsplit(url)
    return parts._replace(netloc=relay_host).geturl()


async def _serve(upstream_http: str, port: int, ready: threading.Event) -> None:
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    up = urlsplit(upstream_http)
    relay_host = f"127.0.0.1:{port}"

    def http_reply(status: int, body: bytes, ctype: str = "application/json") -> Response:
        # Connection: close matters: Playwright fetches /json/version over a
        # keep-alive socket and would otherwise try to reuse it, after this
        # server has closed it, for the WebSocket ("socket hang up").
        return Response(status, "OK" if status == 200 else "Error",
                        Headers([("Content-Type", ctype), ("Content-Length", str(len(body))),
                                 ("Connection", "close")]), body)

    def process_request(connection, request):
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return None
        path = request.path
        if path.startswith(_MARK):
            return http_reply(200, b'{"relay":"aanya"}')
        try:
            with urllib.request.urlopen(f"{upstream_http}{path}", timeout=5) as r:
                body = r.read()
        except Exception as exc:  # Chrome not up yet
            return http_reply(502, json.dumps({"error": str(exc)}).encode())
        try:
            data = json.loads(body)
        except ValueError:
            return http_reply(200, body, "text/plain")

        def fix(obj):
            if isinstance(obj, dict) and isinstance(obj.get("webSocketDebuggerUrl"), str):
                obj["webSocketDebuggerUrl"] = _rewrite_ws_url(obj["webSocketDebuggerUrl"], relay_host)
            return obj

        data = [fix(o) for o in data] if isinstance(data, list) else fix(data)
        return http_reply(200, json.dumps(data).encode())

    async def handler(client):
        target = f"ws://{up.netloc}{client.request.path}"
        try:
            async with connect(target, max_size=None, ping_interval=None) as chrome:
                async def to_chrome():
                    async for raw in client:
                        if isinstance(raw, bytes):
                            await chrome.send(raw)
                            continue
                        forward, reply = rewrite_client_message(raw)
                        if forward is not None:
                            await chrome.send(forward)
                        if reply is not None:
                            await client.send(reply)

                async def to_client():
                    async for raw in chrome:
                        await client.send(raw)

                tasks = [asyncio.create_task(to_chrome()), asyncio.create_task(to_client())]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in tasks:
                    t.cancel()
        except Exception:
            pass

    async with serve(handler, "127.0.0.1", port, process_request=process_request,
                     max_size=None, ping_interval=None):
        ready.set()
        await asyncio.Future()


def _is_our_relay(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{_MARK}", timeout=1) as r:
            return b"aanya" in r.read()
    except Exception:
        return False


def endpoint_for(upstream_http: str) -> str:
    """The endpoint Playwright should use: the relay, started on first use.

    Falls back to Chrome itself if the relay is switched off or can't start,
    so the browser tools keep working either way.
    """
    upstream_http = upstream_http.rstrip("/")
    if not enabled():
        return upstream_http
    with _lock:
        if upstream_http in _started:
            return _started[upstream_http]
        port = relay_port()
        relay = f"http://127.0.0.1:{port}"
        if _is_our_relay(port):  # another aanya process already runs one
            _started[upstream_http] = relay
            return relay
        ready = threading.Event()

        def run():
            try:
                asyncio.run(_serve(upstream_http, port, ready))
            except Exception:
                pass

        threading.Thread(target=run, name="cdp-relay", daemon=True).start()
        if not ready.wait(5):
            return upstream_http
        _started[upstream_http] = relay
        return relay
