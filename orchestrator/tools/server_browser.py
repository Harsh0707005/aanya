"""aanya's own Chrome on the browser server, for looking things up.

When a plain web search or fetch is not enough (a page that needs real
rendering, a site that blocks simple requests, a form to read), aanya can drive
a real Chrome that runs on a separate small server. It is the same set of
actions as the desktop browser tools (open a page, read its structure, click by
label, fill a form) but it is aanya's own browser, signed out, never anybody's
account.

How it differs from the ``browser_*`` tools:
  - those drive the person's own computer and stay exactly as they are;
  - these run on the server side (``runs_on="server"``), so they work from the
    phone and when no computer is connected, and every user may use them.

One Chrome serves everyone: up to three runs at once, each with its own tab(s), and a total tab cap (six). When a run
finishes, or its lease runs out, the browser is wiped (cookies, cache, tabs) so
nothing one person looked at is visible to the next.

Off unless AANYA_SERVER_BROWSER_CDP points at the browser server's control
address (for example http://10.0.0.21:9300).
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from pathlib import Path

from .. import mcp_client
from .base import Tool
from .registry import register

PREFIX = "server_browser_"
_FAMILY = "server_browser"
_OUTPUT_DIR = Path.home() / ".aanya" / "server_browser"

# Not offered here: they reach for files on the machine running the brain.
_LEFT_OUT = frozenset({"browser_file_upload", "browser_drop", "browser_take_screenshot"})

_MAX_TABS = int(os.environ.get("AANYA_SERVER_BROWSER_MAX_TABS", "6") or 6)  # open tabs at once, all runs together
_LEASE_SECONDS = 90.0      # a run that goes quiet this long loses the browser
_WAIT_SECONDS = 60.0       # how long another run waits for it before giving up


def endpoint() -> str:
    return os.environ.get("AANYA_SERVER_BROWSER_CDP", "").strip().rstrip("/")


def enabled() -> bool:
    return bool(endpoint())


# ---------------------------------------------------------------------------
# Cleaning the browser between people
# ---------------------------------------------------------------------------

def _http(path: str, method: str = "GET", timeout: float = 6.0) -> bytes:
    req = urllib.request.Request(endpoint() + path, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def reset_browser() -> None:
    """Close every tab but one blank one and clear cookies and cache. Best effort:
    a browser that cannot be reached is the next call's problem, not this one's."""
    try:
        tabs = json.loads(_http("/json/list"))
        pages = [t for t in tabs if t.get("type") == "page"]
        for t in pages[1:]:
            try:
                _http("/json/close/" + t["id"])
            except Exception:
                pass
        if pages:
            _clear_site_data(json.loads(_http("/json/version"))["webSocketDebuggerUrl"])
            _http("/json/activate/" + pages[0]["id"])
    except Exception:
        pass


def _clear_site_data(ws_url: str) -> None:
    import asyncio

    import websockets

    async def go():
        async with websockets.connect(ws_url, max_size=2**22, open_timeout=6) as ws:
            for i, method in enumerate(("Storage.clearCookies", "Network.clearBrowserCache"), 1):
                await ws.send(json.dumps({"id": i, "method": method}))
                await asyncio.wait_for(ws.recv(), 6)

    asyncio.run(go())


# ---------------------------------------------------------------------------
# Several runs at once, each with its own tab(s)
# ---------------------------------------------------------------------------

_MAX_RUNS = int(os.environ.get("AANYA_SERVER_BROWSER_MAX_RUNS", "3") or 3)   # people using it at once


def _new_server() -> "mcp_client.MCPServer":
    """One Playwright server per run, so each run has its own current tab."""
    from . import browser_mcp

    _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    return mcp_client.MCPServer(
        name="playwright-server",
        command="npx",
        args=[
            "-y", f"{browser_mcp.PACKAGE}@{browser_mcp.PINNED_VERSION}",
            "--cdp-endpoint", endpoint(),
            "--image-responses", "omit",
            "--output-dir", str(_OUTPUT_DIR),
            "--timeout-action", "15000",
            "--timeout-navigation", "45000",
        ],
    )


class _Lease:
    """Up to _MAX_RUNS runs share the browser, each with its own Playwright
    server (so its own current tab). A run that goes quiet loses its place; the
    browser is wiped only when the last run leaves."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._slots: dict[str, list] = {}   # owner -> [last_used, server]

    def acquire(self, owner: str, wait: float = _WAIT_SECONDS, lease: float = _LEASE_SECONDS) -> bool:
        deadline = time.monotonic() + wait
        expired: list = []
        first = False
        with self._cond:
            while True:
                now = time.monotonic()
                if owner in self._slots:
                    self._slots[owner][0] = now
                    return True
                for k in [k for k, v in self._slots.items() if now - v[0] > lease]:
                    expired.append(self._slots.pop(k)[1])
                if len(self._slots) < _MAX_RUNS:
                    first = not self._slots
                    self._slots[owner] = [now, None]
                    break
                left = deadline - now
                if left <= 0:
                    break
                self._cond.wait(min(left, 2.0))
            got = owner in self._slots
        for srv in expired:
            _stop(srv)
        if got and first:
            reset_browser()          # nobody else is using it: start clean
        return got

    def server(self, owner: str):
        with self._cond:
            slot = self._slots.get(owner)
            if slot is None:
                return None
            if slot[1] is None:
                slot[1] = _new_server()
                slot[2:] = [True]      # needs its own tab before the first action
            return slot[1]

    def needs_own_tab(self, owner: str) -> bool:
        with self._cond:
            slot = self._slots.get(owner)
            if slot and len(slot) > 2 and slot[2]:
                slot[2] = False
                return True
            return False

    def release(self, owner: str) -> None:
        with self._cond:
            slot = self._slots.pop(owner, None)
            empty = not self._slots
            self._cond.notify_all()
        if slot is not None:
            _stop(slot[1])
        if empty and slot is not None:
            reset_browser()          # the last one out wipes tabs, cookies, cache


def _stop(srv) -> None:
    try:
        if srv is not None:
            srv.stop()
    except Exception:
        pass


_LEASE = _Lease()


def _owner() -> str:
    try:
        from ..memory import scratchpad

        key = scratchpad._current_key.get()
        if key:
            return str(key)
    except Exception:
        pass
    return f"thread-{threading.get_ident()}"


def open_tabs() -> int:
    try:
        return len([t for t in json.loads(_http("/json/list")) if t.get("type") == "page"])
    except Exception:
        return 0


def tab_limit_message() -> str:
    return (
        f"error: {_MAX_TABS} tabs are already open, which is the most the shared browser allows. "
        "Close one you are finished with (server_browser_tabs with action 'close'), then open the new one."
    )


BUSY = (
    "error: the shared browser is full (other requests are using it). Try again in a "
    "minute, or answer without it."
)


def _make_handler(original: str):
    def handler(cancel_event=None, **arguments) -> str:
        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"
        who = _owner()
        if not _LEASE.acquire(who):
            return BUSY
        from . import browser_mcp

        if original == "browser_tabs" and arguments.get("action") == "new" and open_tabs() >= _MAX_TABS:
            return tab_limit_message()
        try:
            srv = _LEASE.server(who)
            if srv is None:
                return BUSY
            if _LEASE.needs_own_tab(who):
                # Every run works in its own tab, never one another run is using.
                if open_tabs() >= _MAX_TABS:
                    return tab_limit_message()
                srv.call("browser_tabs", {"action": "new"})
            outcome = srv.call(original, arguments)
        except mcp_client.MCPServerError as exc:
            return f"error: the shared browser is unavailable: {exc}"
        return browser_mcp.decorate_result(original, arguments, outcome.text, outcome.is_error)

    handler.__name__ = f"server_browser_{original}"
    return handler


def _done(**_) -> str:
    """Hand the browser back (and wipe it) as soon as the lookup is finished."""
    _LEASE.release(_owner())
    return "ok: the shared browser was cleaned and handed back."


_INTRO = (
    " This is aanya's OWN browser on the server, signed out: use it to look things up "
    "when a normal web search or fetch is not enough. It never has the user's accounts; "
    "for their own logged-in sites use the browser_* tools on their computer instead. "
    "Open extra tabs only when pages can be read side by side (at most a few at once), and close "
    "every tab as soon as you are done with it."
)


def mount() -> list[str]:
    from . import browser_mcp

    names: list[str] = []
    for spec in browser_mcp.load_cached_tools():
        original = spec["name"]
        if original in _LEFT_OUT:
            continue
        name = PREFIX + original[len("browser_"):]
        description = (spec.get("description") or "").rstrip(".") + "." + browser_mcp._DESCRIPTION_HINTS.get(original, "")
        register(Tool(
            name=name,
            description=description + _INTRO,
            parameters=browser_mcp._sanitize_schema(spec.get("inputSchema")),
            handler=_make_handler(original),
            parallel_safe=False,
            family=_FAMILY,
        ))
        names.append(name)
    register(Tool(
        name=PREFIX + "done",
        description=(
            "Hand the shared server browser back and wipe it (tabs, cookies, cache). Call it "
            "when the lookup is finished so the next request gets a clean browser straight away."
        ),
        parameters={"type": "object", "properties": {}},
        handler=_done,
        parallel_safe=False,
        family=_FAMILY,
    ))
    names.append(PREFIX + "done")
    return names


if enabled():
    mount()
