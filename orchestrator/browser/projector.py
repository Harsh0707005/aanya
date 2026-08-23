"""Live CDP screencast from aanya's automation Chrome.

Connects **directly** to the browser's remote-debugging port (default
``127.0.0.1:9222``) — not through Playwright MCP or the ``browser_*`` tools.
Chrome allows multiple CDP clients per target, so this rides beside the
existing automation without interfering.

API (thread-safe):
  * ``start()`` / ``stop()`` — daemon reconnect loop
  * ``latest_frame()`` — most recent JPEG bytes (or ``None``)
  * ``current_url()`` — URL of the tab being cast (best-effort)
  * ``is_active()`` — connected and has received at least one frame
  * ``add_listener(cb)`` / ``remove_listener(cb)`` — ``cb(jpeg|None, url|None)``
    on each new frame; ``(None, None)`` when the cast goes inactive

No Screen Recording permission: localhost CDP only. Works while the Chrome
window is occluded, minimized, or hidden.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

# Optional at import time so unit tests can still exercise the pure logic
# without the websocket dependency. The live connect path checks at start().
try:
    from websockets.sync.client import connect as _ws_connect
except ImportError:  # pragma: no cover
    _ws_connect = None  # type: ignore[assignment]

FrameListener = Callable[[bytes | None, str | None], None]

_DEFAULT_CDP = "http://127.0.0.1:9222"
_LIST_TIMEOUT_S = 1.5
_RECV_TIMEOUT_S = 2.0
_RECONNECT_DELAY_S = 1.5

# Screencast knobs — small JPEG, every Nth frame, enough for a HUD thumbnail.
_JPEG_QUALITY = 65
_MAX_WIDTH = 800
_EVERY_NTH_FRAME = 2


def cdp_base_url() -> str:
    """Same endpoint the browser_* tools attach to (env-overridable)."""
    return os.environ.get("AANYA_BROWSER_CDP", "").strip() or _DEFAULT_CDP


def list_targets(base_url: str | None = None, timeout: float = _LIST_TIMEOUT_S) -> list[dict]:
    """GET ``/json/list``. Empty list when the browser isn't reachable."""
    root = (base_url or cdp_base_url()).rstrip("/")
    try:
        with urllib.request.urlopen(f"{root}/json/list", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def pick_page_target(targets: list[dict]) -> dict | None:
    """Choose the page tab most likely being driven.

    Prefers ``type == "page"`` with a websocket URL, skips chrome/devtools UI
    and extension pages. Among remaining pages, prefers a non-blank http(s)
    URL; Chrome's ``/json/list`` usually lists the active tab first among
    equal scores.
    """
    pages: list[dict] = []
    for t in targets:
        if not isinstance(t, dict):
            continue
        if t.get("type") != "page":
            continue
        if not t.get("webSocketDebuggerUrl"):
            continue
        url = str(t.get("url") or "")
        low = url.lower()
        if low.startswith((
            "chrome://",
            "chrome-extension://",
            "devtools://",
            "edge://",
            "about:devtools",
        )):
            continue
        pages.append(t)
    if not pages:
        return None

    def _score(t: dict) -> int:
        url = str(t.get("url") or "")
        parsed = urlparse(url)
        if url in ("", "about:blank"):
            return 0
        if parsed.scheme in ("http", "https"):
            return 2
        return 1

    # Stable: highest score wins; tie keeps list order (active tab bias).
    best = max(_score(t) for t in pages)
    for t in pages:
        if _score(t) == best:
            return t
    return pages[0]


def short_url(url: str | None, max_len: int = 42) -> str:
    """Compact host+path for the HUD's LIVE label."""
    if not url:
        return ""
    try:
        p = urlparse(url)
        host = p.netloc or ""
        path = p.path or ""
        if path == "/":
            path = ""
        text = host + path
        if p.query:
            text += "…"
        if len(text) > max_len:
            return text[: max_len - 1] + "…"
        return text
    except Exception:
        return (url or "")[:max_len]


class BrowserProjector:
    """Background CDP screencast client. Safe to construct anywhere.

    ``start()`` is idempotent. ``stop()`` joins the worker briefly. Listeners
    run on the worker thread — callers that touch AppKit must marshal.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        quality: int = _JPEG_QUALITY,
        max_width: int = _MAX_WIDTH,
        every_nth_frame: int = _EVERY_NTH_FRAME,
    ) -> None:
        self._base_url_override = base_url
        self._quality = quality
        self._max_width = max_width
        self._every_nth = every_nth_frame

        self._lock = threading.Lock()
        self._listeners: list[FrameListener] = []
        self._latest_jpeg: bytes | None = None
        self._latest_url: str | None = None
        self._active = False

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._msg_id = 0

    # ---- public API -------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="browser-projector",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = None
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        self._set_inactive()

    def latest_frame(self) -> bytes | None:
        with self._lock:
            return self._latest_jpeg

    def current_url(self) -> str | None:
        with self._lock:
            return self._latest_url

    def is_active(self) -> bool:
        with self._lock:
            return self._active and self._latest_jpeg is not None

    def add_listener(self, callback: FrameListener) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: FrameListener) -> None:
        with self._lock:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    # ---- internals --------------------------------------------------------

    def _base(self) -> str:
        return (self._base_url_override or cdp_base_url()).rstrip("/")

    def _next_id(self) -> int:
        self._msg_id += 1
        return self._msg_id

    def _notify(self, jpeg: bytes | None, url: str | None) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(jpeg, url)
            except Exception:
                pass

    def _store_frame(self, jpeg: bytes, url: str | None) -> None:
        with self._lock:
            self._latest_jpeg = jpeg
            if url:
                self._latest_url = url
            self._active = True
            url_out = self._latest_url
        self._notify(jpeg, url_out)

    def _set_inactive(self) -> None:
        with self._lock:
            was = self._active or self._latest_jpeg is not None
            self._active = False
            self._latest_jpeg = None
            self._latest_url = None
        if was:
            self._notify(None, None)

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._session()
            except Exception:
                pass
            self._set_inactive()
            if self._stop.is_set():
                break
            self._stop.wait(_RECONNECT_DELAY_S)

    def _session(self) -> None:
        if _ws_connect is None:
            raise RuntimeError("websockets package is required for live projection")

        target = pick_page_target(list_targets(self._base()))
        if target is None:
            return

        ws_url = target["webSocketDebuggerUrl"]
        page_url = str(target.get("url") or "") or None
        with self._lock:
            self._latest_url = page_url

        with _ws_connect(
            ws_url, open_timeout=3, close_timeout=2, max_size=8_000_000
        ) as ws:
            self._cdp(ws, "Page.enable")
            self._cdp(
                ws,
                "Page.startScreencast",
                {
                    "format": "jpeg",
                    "quality": self._quality,
                    "maxWidth": self._max_width,
                    "everyNthFrame": self._every_nth,
                },
            )
            while not self._stop.is_set():
                try:
                    raw = ws.recv(timeout=_RECV_TIMEOUT_S)
                except TimeoutError:
                    # Connected but quiet — keep last frame (static page).
                    continue
                except Exception:
                    break

                try:
                    msg = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue

                method = msg.get("method")
                if method == "Page.screencastFrame":
                    params = msg.get("params") or {}
                    session_id = params.get("sessionId")
                    data_b64 = params.get("data")
                    # ACK immediately — skipping ACKs makes Chrome stop sending.
                    if session_id is not None:
                        try:
                            self._cdp(
                                ws,
                                "Page.screencastFrameAck",
                                {"sessionId": session_id},
                            )
                        except Exception:
                            break
                    if not data_b64:
                        continue
                    try:
                        jpeg = base64.b64decode(data_b64)
                    except Exception:
                        continue
                    self._store_frame(jpeg, page_url)
                elif method == "Page.frameNavigated":
                    frame = (msg.get("params") or {}).get("frame") or {}
                    if frame.get("parentId") in (None, ""):
                        nav = frame.get("url")
                        if nav:
                            page_url = str(nav)
                            with self._lock:
                                self._latest_url = page_url

            try:
                self._cdp(ws, "Page.stopScreencast")
            except Exception:
                pass

    def _cdp(self, ws: Any, method: str, params: dict | None = None) -> None:
        payload: dict[str, Any] = {"id": self._next_id(), "method": method}
        if params is not None:
            payload["params"] = params
        ws.send(json.dumps(payload))


_singleton: BrowserProjector | None = None
_singleton_lock = threading.Lock()


def get_projector() -> BrowserProjector:
    """Process-wide projector used by the HUD."""
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = BrowserProjector()
        return _singleton
