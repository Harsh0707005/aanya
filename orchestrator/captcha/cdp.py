"""Raw Chrome DevTools Protocol client for talking directly to a page's own
execution contexts — including CROSS-ORIGIN iframes that Playwright's own
API and host-page JS cannot reach (an iframe's `contentDocument` is null
across origins, so hCaptcha's checkbox and challenge frames are invisible to
ordinary page JS).

This mirrors the pattern already used in `tools/browser_mcp.session_cookies`
(connect a websocket straight to a CDP target, correlate requests by id) but
generalizes it: a single-consumer `send`/`drain` loop, matching exactly what
was interactively validated against the real
https://accounts.hcaptcha.com/demo target before this module was written
(see docs/captcha.md for the verified mechanics). Kept deliberately simple —
one connection per solve attempt, no persistent background thread — since a
CAPTCHA solve is one short, bounded, sequential flow.
"""
from __future__ import annotations

import asyncio
import base64
import json
import random
import time
from typing import Any

_WS_MAX_SIZE = 100 * 1024 * 1024  # canvas toDataURL PNGs can be 1-2MB+ as base64
_HTTP_TIMEOUT = 8.0


class CDPError(RuntimeError):
    """Raised for any CDP-level failure: can't reach the endpoint, no
    matching page target, a command timed out, or the page threw a JS
    exception. Callers (solve.py) turn this into a clear `needs_human:` /
    `failed:` result rather than letting it propagate as a crash."""


def _http_json(cdp_endpoint: str, path: str) -> Any:
    import urllib.request

    try:
        with urllib.request.urlopen(f"{cdp_endpoint}{path}", timeout=_HTTP_TIMEOUT) as r:
            return json.loads(r.read())
    except Exception as exc:  # noqa: BLE001
        raise CDPError(f"could not reach CDP endpoint {cdp_endpoint}{path}: {exc}") from exc


def list_page_targets(url_substr: str, cdp_endpoint: str) -> list[dict]:
    """Every `type: page` target whose URL contains `url_substr`
    (case-insensitive substring match). Used only for diagnostics — e.g.
    warning when the SAME url is open in more than one tab, which is
    exactly the situation that let a solve read one tab and click another
    (see `find_page_target`'s docstring)."""
    targets = _http_json(cdp_endpoint, "/json")
    needle = (url_substr or "").lower()
    return [t for t in targets if t.get("type") == "page" and needle in (t.get("url") or "").lower()]


def find_page_target(url_substr: str, cdp_endpoint: str) -> dict:
    """The full `type: page` target dict (id, url, title,
    webSocketDebuggerUrl) for the FIRST target whose URL contains
    `url_substr` (case-insensitive substring match — deliberately not an
    exact match, since the same demo/page can carry query params or
    redirects). Raises CDPError if nothing matches.

    **Single-channel contract**: whichever target this picks, EVERY read
    and click for that solve must go over the SAME `Conn` opened against
    THIS target's `webSocketDebuggerUrl` — never re-resolved mid-solve via
    a separate channel (e.g. Playwright MCP's own "active tab", which has
    no relationship to whichever target this function picked and can be a
    genuinely different browser tab). Mixing channels was the root cause of
    every prior live solve failure: clicks landed on the target THIS
    function resolved, while host-page reads (rects, the response token)
    came back from Playwright MCP's separately-tracked active tab — often a
    second, still-parked copy of the same demo page. See
    `detect.detect_host_via_conn`, which reads the host page over a
    caller-supplied `Conn` for exactly this reason, and
    `list_page_targets`, for surfacing when more than one tab could have
    caused this ambiguity."""
    targets = _http_json(cdp_endpoint, "/json")
    needle = (url_substr or "").lower()
    for t in targets:
        if t.get("type") == "page" and needle in (t.get("url") or "").lower() and t.get("webSocketDebuggerUrl"):
            return t
    raise CDPError(
        f"no page target matching {url_substr!r} found at {cdp_endpoint}/json "
        "(is the automation browser open on that page?)"
    )


def find_page_ws_url(url_substr: str, cdp_endpoint: str) -> str:
    """webSocketDebuggerUrl of the first matching page target — see
    `find_page_target` for the selection rule and why it matters."""
    return find_page_target(url_substr, cdp_endpoint)["webSocketDebuggerUrl"]


class Conn:
    """One CDP websocket to a single page target. NOT thread-safe — use from
    one asyncio task at a time, same convention as mcp_client.MCPServer's own
    private event loop.

    `target_id`/`target_url` are purely informational (set by
    `solve._open_connection` from the target dict this connection was
    opened against) — carried along so debug output can always say exactly
    which tab is being driven, without needing a second lookup."""

    def __init__(self, ws, target_id: str | None = None, target_url: str | None = None):
        self._ws = ws
        self._id = 0
        self.events: list[dict] = []
        self.target_id = target_id
        self.target_url = target_url

    @classmethod
    async def connect(
        cls,
        ws_url: str,
        max_size: int = _WS_MAX_SIZE,
        open_timeout: float = 15.0,
        target_id: str | None = None,
        target_url: str | None = None,
    ) -> "Conn":
        import websockets

        try:
            ws = await asyncio.wait_for(websockets.connect(ws_url, max_size=max_size), timeout=open_timeout)
        except Exception as exc:  # noqa: BLE001
            raise CDPError(f"could not open CDP websocket {ws_url}: {exc}") from exc
        return cls(ws, target_id=target_id, target_url=target_url)

    async def send(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        """Send one CDP command and wait for its matching response, buffering
        any events seen along the way into `self.events` for later
        inspection (e.g. Runtime.executionContextCreated)."""
        self._id += 1
        mid = self._id
        await self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CDPError(f"{method} timed out after {timeout:.0f}s")
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise CDPError(f"{method} timed out after {timeout:.0f}s") from exc
            except Exception as exc:  # noqa: BLE001 — connection dropped mid-call
                raise CDPError(f"{method}: connection closed ({exc})") from exc
            msg = json.loads(raw)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise CDPError(f"{method} failed: {msg['error']}")
                return msg.get("result", {})
            self.events.append(msg)

    async def drain(self, seconds: float) -> None:
        """Passively collect events for a bit with no outstanding command —
        used right after an action that's expected to spawn a new execution
        context (e.g. clicking the checkbox opens the challenge frame)."""
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            except Exception:  # noqa: BLE001 — timeout or closed: nothing more to drain
                return
            try:
                self.events.append(json.loads(raw))
            except (json.JSONDecodeError, TypeError):
                continue

    async def close(self) -> None:
        try:
            await self._ws.close()
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass


async def evaluate(
    conn: Conn,
    expression: str,
    context_id: int | None = None,
    await_promise: bool = False,
    timeout: float = 20.0,
) -> Any:
    """Runtime.evaluate with returnByValue=True, raising CDPError on a JS
    exception instead of handing back a raw exceptionDetails blob."""
    params: dict = {
        "expression": expression,
        "returnByValue": True,
        "awaitPromise": bool(await_promise),
    }
    if context_id is not None:
        params["contextId"] = context_id
    result = await conn.send("Runtime.evaluate", params, timeout=timeout)
    if "exceptionDetails" in result:
        detail = result["exceptionDetails"]
        text = (
            (detail.get("exception") or {}).get("description")
            or detail.get("text")
            or str(detail)
        )
        raise CDPError(f"JS exception: {text[:300]}")
    return (result.get("result") or {}).get("value")


async def evaluate_host(conn: Conn, expression: str, timeout: float = 20.0) -> Any:
    """`Runtime.evaluate` against the HOST PAGE's own main-frame execution
    context — i.e. with NO `contextId`, which CDP resolves to the page
    target's default (main) frame. Thin wrapper over `evaluate()`, named
    separately so every call site that reads the top-level page (as opposed
    to a specific cross-origin iframe context) says so explicitly.

    This is the fix for the bug where host-page reads (iframe rects, the
    hidden response-token field) went through a SEPARATE channel — Playwright
    MCP's `browser_evaluate`, which acts on whichever tab MCP considers its
    own "active" one — while clicks went through this module's raw CDP
    `conn` against a specific, independently-resolved page target. When two
    tabs both matched the target URL (verified live: three simultaneous
    `accounts.hcaptcha.com/demo` tabs open at once), those could be, and
    were, two DIFFERENT tabs: the challenge frame really did open on the
    tab this module's `conn` was driving, but every rect used to decide
    WHERE to click came back from Playwright MCP's still-parked copy on a
    different tab — so every computed click coordinate was for a frame that
    was never actually opened, landing off-screen (observed: iframe y
    around -9600..-9800, the frame's parked/idle position). Calling
    `evaluate_host` on the SAME `conn` a solve's clicks already go through
    makes this structurally impossible: there is only ever one channel."""
    return await evaluate(conn, expression, context_id=None, timeout=timeout)


async def find_frame_context(
    conn: Conn,
    hash_contains: str,
    origin_contains: str = "hcaptcha",
    timeout: float = 10.0,
    poll_interval: float = 0.3,
    prefer_latest: bool = True,
) -> int | None:
    """Find the executionContext whose `location.hash` contains
    `hash_contains` (case-insensitive), among contexts whose origin contains
    `origin_contains`. `Runtime.enable` MUST already have been called on
    `conn` BEFORE the frame was created, or its context-creation event is
    missed entirely (verified — this is why solve.py enables Runtime once,
    up front, before ever clicking the checkbox).

    **Why "latest", not "first"**: hCaptcha's challenge iframe already sits
    parked in the DOM (off-screen, `src` already containing
    `#frame=challenge...`) BEFORE the checkbox is ever clicked. Since
    `Runtime.enable` is called up front, that parked frame's execution
    context is created and recorded first — so a naive "return the first
    match" hands back a STALE, pre-render context whose document never
    updates, and every subsequent read against it just keeps reporting the
    initial (no-canvas) state forever. Verified live: the click actually
    causes the frame to navigate/re-render, which creates a NEW execution
    context matching the same hash pattern; the real, current challenge is
    always the newest one. When `prefer_latest` is True (the default), every
    currently-known matching context is scanned each pass, keeping whichever
    one was created most recently rather than stopping at the first hit —
    this deliberately does NOT return early even once a match is found,
    since a still-newer context can appear a moment later (e.g. a refresh).
    Set `prefer_latest=False` for the old fast-return-on-first-hit behavior
    (still occasionally useful — e.g. just confirming *something* opened).

    Every distinct context is only evaluated once *within this call*, then
    this polls for new ones via `conn.drain()` until `timeout` elapses —
    bounding this function even in `prefer_latest` mode: it returns the best
    (newest) match found so far once the deadline passes, never hangs
    waiting for one that never shows up. The challenge iframe's document
    (and its context) doesn't meaningfully re-render until the checkbox
    click opens it.
    """
    checked: set[int] = set()
    best: int | None = None
    deadline = time.monotonic() + timeout
    needle_hash = hash_contains.lower()
    needle_origin = origin_contains.lower()
    while True:
        for evt in conn.events:
            if evt.get("method") != "Runtime.executionContextCreated":
                continue
            ctx = evt["params"]["context"]
            cid = ctx["id"]
            if cid in checked:
                continue
            checked.add(cid)
            if needle_origin not in (ctx.get("origin") or "").lower():
                continue
            if ctx.get("name"):
                # A named context is an isolated world/extension, not the
                # frame's own main world — skip it.
                continue
            try:
                value = await evaluate(conn, "location.hash", context_id=cid, timeout=5.0)
            except CDPError:
                continue
            if needle_hash in (value or "").lower():
                # Contexts are appended to `conn.events` in creation order,
                # so scanning forward and simply overwriting `best` on every
                # match leaves the NEWEST one standing once the scan ends.
                best = cid
                if not prefer_latest:
                    return best
        if time.monotonic() >= deadline:
            return best
        await conn.drain(poll_interval)


def _jitter_path(x: float, y: float, steps: int = 3, spread: float = 40.0) -> list[tuple[float, float]]:
    """A short, slightly randomized approach path ending at (x, y). A real
    click carries a path and hCaptcha collects mouse telemetry, so jumping
    straight to the target with no lead-in is itself a signal worth avoiding
    even though it isn't required for the demo to accept a click."""
    start_x = x - random.uniform(spread * 0.5, spread)
    start_y = y - random.uniform(spread * 0.5, spread)
    path = []
    for i in range(1, steps + 1):
        t = i / steps
        jx = random.uniform(-3, 3) if i < steps else 0.0
        jy = random.uniform(-3, 3) if i < steps else 0.0
        path.append((start_x + (x - start_x) * t + jx, start_y + (y - start_y) * t + jy))
    return path


async def click(conn: Conn, x: float, y: float, jitter: bool = True) -> None:
    """A move-press-release click at PAGE VIEWPORT (x, y). Real CDP input
    events hit-test through cross-origin iframes exactly like a human click
    would — this is what makes clicking work for the checkbox, canvas grid
    cells, and submit/refresh buttons with no element refs available at all
    (verified live: this exact sequence landed a selection mark precisely on
    the intended grid cell). Kept as the simple/default click for call sites
    that don't need `click_humanlike`'s longer approach path (currently just
    the initial checkbox click)."""
    common = {"button": "left", "clickCount": 1, "modifiers": 0, "pointerType": "mouse"}
    if jitter:
        for mx, my in _jitter_path(x, y):
            await conn.send("Input.dispatchMouseEvent", {**common, "type": "mouseMoved", "x": mx, "y": my, "buttons": 0})
            await asyncio.sleep(0.02)
    await conn.send("Input.dispatchMouseEvent", {**common, "type": "mouseMoved", "x": x, "y": y, "buttons": 0})
    await conn.send("Input.dispatchMouseEvent", {**common, "type": "mousePressed", "x": x, "y": y, "buttons": 1})
    await asyncio.sleep(0.05)
    await conn.send("Input.dispatchMouseEvent", {**common, "type": "mouseReleased", "x": x, "y": y, "buttons": 0})


async def click_humanlike(
    conn: Conn,
    x: float,
    y: float,
    min_steps: int = 6,
    max_steps: int = 10,
    min_delay: float = 0.010,
    max_delay: float = 0.015,
    press_delay: float = 0.05,
) -> None:
    """A richer move-press-release click than `click()`'s default 3-step
    jitter: a longer (6-10 step), more tightly-timed (~10-15ms/step)
    jittered approach path ending at the exact target before pressing.

    Why this exists (see docs/captcha.md and the click-verify/retry logic in
    solve.py): a live experiment against a real animated hCaptcha challenge
    showed that `.button-submit`'s own label is a live selection counter
    ("Skip" == zero selections registered, "Next"/"Verify" == at least one
    registered) — and a click sent with only a single terse `mouseMoved`
    lead-in registered NOTHING even though it landed on the intended target,
    while an otherwise-identical click preceded by a real multi-step
    `mouseMoved` path (several intermediate points, ~10-15ms apart) DID
    register. hCaptcha collects mouse telemetry and appears to use it as
    part of deciding whether a click is a genuine pointer interaction.

    Used for every challenge-grid-cell and animated-character selection
    click (and, since it costs at most ~150ms extra, submit/refresh too) —
    `click()` remains the plain/cheap option for call sites (the checkbox)
    that were never implicated by this failure mode.
    """
    steps = random.randint(min_steps, max_steps)
    common = {"button": "left", "clickCount": 1, "modifiers": 0, "pointerType": "mouse"}
    for mx, my in _jitter_path(x, y, steps=steps):
        await conn.send("Input.dispatchMouseEvent", {**common, "type": "mouseMoved", "x": mx, "y": my, "buttons": 0})
        await asyncio.sleep(random.uniform(min_delay, max_delay))
    await conn.send("Input.dispatchMouseEvent", {**common, "type": "mouseMoved", "x": x, "y": y, "buttons": 0})
    await conn.send("Input.dispatchMouseEvent", {**common, "type": "mousePressed", "x": x, "y": y, "buttons": 1})
    await asyncio.sleep(press_delay)
    await conn.send("Input.dispatchMouseEvent", {**common, "type": "mouseReleased", "x": x, "y": y, "buttons": 0})


async def capture_clip(conn: Conn, clip: dict, scale: float = 1.0) -> bytes:
    """PNG bytes of a viewport-relative clip {x,y,width,height} via
    Page.captureScreenshot. Used as the fallback capture path when a
    challenge's canvas turns out to be cross-origin-tainted (toDataURL
    throws) — not needed on hCaptcha's own demo (verified pristine), but
    kept as a safety net for other pages."""
    result = await conn.send(
        "Page.captureScreenshot",
        {
            "format": "png",
            "captureBeyondViewport": True,
            "clip": {
                "x": clip["x"],
                "y": clip["y"],
                "width": clip["width"],
                "height": clip["height"],
                "scale": scale,
            },
        },
        timeout=20.0,
    )
    data = result.get("data")
    if not data:
        raise CDPError("Page.captureScreenshot returned no image data")
    return base64.b64decode(data)


async def get_data_url_png(conn: Conn, expression: str, context_id: int | None, timeout: float = 20.0) -> bytes:
    """Evaluate `expression` (must resolve to a `data:image/...;base64,...`
    URL string, e.g. `canvas.toDataURL('image/png')`) and return the decoded
    image bytes."""
    value = await evaluate(conn, expression, context_id=context_id, timeout=timeout)
    if not isinstance(value, str) or not value.startswith("data:image"):
        raise CDPError(f"expression did not return a data:image URL (got {type(value).__name__})")
    _, _, b64 = value.partition(",")
    return base64.b64decode(b64)


def run_sync(coro):
    """Run one async captcha operation from ordinary synchronous tool-handler
    code. Each solve is one short, self-contained flow (open a websocket, do
    everything, close it) with no need for a persistent background loop —
    unlike mcp_client's MCPServer, a fresh `asyncio.run()` per call is enough
    here."""
    return asyncio.run(coro)
