"""Browser automation via Microsoft's Playwright MCP server, mounted as
ordinary aanya tools (browser_snapshot, browser_click, browser_fill_form, …).

This replaced the in-house `browse_chrome` extension on 2026-08-23. That tool
gave the model no way to SEE a page — only raw HTML, a text dump, or a
screenshot it couldn't look at — so every click was a guessed CSS selector,
its `eval_js` was blocked by any site with a Content-Security-Policy, and its
typing was synthetic (`isTrusted: false`) events that real forms ignore. A
three-field Google signup burned ~70 tool calls and hit the turn cap.
Playwright MCP is the same recipe Claude's own browser extension uses:
an accessibility-tree SNAPSHOT with stable element refs (`e12`), act-by-ref,
whole-form fills in one call, and real CDP input indistinguishable from a
human's.

How it connects — aanya's OWN Chrome, not the user's daily browser:
a Google Chrome instance launched on demand with a persistent profile under
~/.aanya/chrome-profile and a remote-debugging port that Playwright attaches
to. Two reasons it is deliberately not the user's Opera GX:
  1. Measured: in Opera GX attached over CDP, requestAnimationFrame never
     fires in the page, so Playwright's "element is stable" actionability
     check can never pass and EVERY click times out — links included, window
     frontmost or not — while text entry still works. The identical click
     against Chrome succeeds in ~0.6s. Most likely Opera's GX CPU-limiter/
     throttling; not something we can fix from this side.
  2. A dedicated profile means automation never fights the user's open
     tabs, never needs their browser restarted, and keeps its own logins
     (sign in once, it persists) — the model is told to ask the user to
     sign in inside that window when a site needs an account.
Attaching (rather than letting Playwright launch Chrome itself) keeps the
browser free of automation flags that some sites, Google's sign-in
included, refuse to work with. AANYA_BROWSER_APP / AANYA_BROWSER_PROFILE /
AANYA_BROWSER_CDP override all of this, e.g. to point at a browser the
user has started with --remote-debugging-port themselves.

Startup cost is zero: tools register from a checked-in schema cache
(mcp/playwright_tools.json) and the MCP server subprocess is only spawned on
the first real call. `python -m orchestrator.tools.browser_mcp refresh`
regenerates the cache after bumping the pinned Playwright MCP version.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .. import cdp_relay, mcp_client
from ..device_routing import brain_is_remote
from .base import Tool
from .registry import register

PACKAGE = "@playwright/mcp"
PINNED_VERSION = "0.0.79"
CACHE_PATH = Path(__file__).resolve().parent / "mcp" / "playwright_tools.json"

# Arbitrary Playwright code execution — unnecessary for the model's job and a
# far larger blast radius than the rest of the surface. Never mounted.
EXCLUDED_TOOLS = frozenset({"browser_run_code_unsafe"})

_DEFAULT_CDP = "http://127.0.0.1:9222"
_DEFAULT_APP = "Google Chrome"
_DEFAULT_PROFILE = Path.home() / ".aanya" / "chrome-profile"
_MAX_RESULT_CHARS = 30_000
_OUTPUT_DIR = Path.home() / ".aanya" / "browser"
_FAMILY = "browser"  # Tool.family for every tool mounted here

# Playwright's own descriptions are terse. A little steering on the calls that
# matter most keeps the model from reverting to selector-guessing.
_DESCRIPTION_HINTS = {
    "browser_snapshot": (
        " CALL THIS FIRST on any page before clicking or typing: it returns every "
        "interactive element with a stable ref like `e12`, which is what `target` "
        "takes in the other browser_* tools. Never guess CSS selectors. On a huge "
        "page, pass `depth` or use browser_find instead of re-snapshotting."
    ),
    "browser_click": (
        " `target` is a ref from browser_snapshot (e.g. 'e12'), not a CSS guess. If a "
        "click TIMES OUT, the element is covered by an overlay/mask or has moved — do "
        "not retry the same click: browser_snapshot again, or click it with "
        "browser_evaluate (`document.querySelector(...).click()`)."
    ),
    "browser_type": (
        " Parameters: `target` (a ref from browser_snapshot) and `text` (the text to "
        "type — the parameter is `text`, not `value`). For several fields at once use "
        "browser_fill_form (one call instead of one per field)."
    ),
    "browser_select_option": (
        " Parameters: `target` (a ref from browser_snapshot) and `values` — a LIST of "
        "option values/labels, e.g. values=['PhD'] (the parameter is `values`, not "
        "`value`)."
    ),
    "browser_find": (
        " Parameters: `text` (the string to look for) or `regex` — the parameter is "
        "`text`, not `query`/`find`. Returns refs you can act on."
    ),
    "browser_evaluate": (
        " Parameter: `function` — a JavaScript function source like `() => {...}` "
        "(not `expression`/`script`). Optional `target` to run it against one element."
    ),
    "browser_file_upload": (
        " Its ONLY parameter is `paths` (a list of absolute file paths). Two "
        "preconditions or it fails: (1) a file chooser must be OPEN — click the "
        "page's upload/attach control first, THEN call this; (2) the files must live "
        "under ~/.aanya/browser/ (e.g. copy them into ~/.aanya/browser/uploads/ with "
        "run_shell first) — paths elsewhere are denied."
    ),
    "browser_navigate": (
        " After it returns, call browser_snapshot to see the page. If a control you "
        "expect (Apply, Submit, Sign in) is missing from that first snapshot, the page "
        "is probably still rendering it — browser_wait_for(text=...) then snapshot "
        "again before concluding it doesn't exist."
    ),
    "browser_fill_form": (
        " Preferred way to fill any form: one call for all fields. Each field needs "
        "`name` (label), `type` (textbox/checkbox/radio/combobox/slider), `target` "
        "(a ref from browser_snapshot) and `value`. Then snapshot again to confirm "
        "before submitting."
    ),
    "browser_wait_for": (
        " Parameters: `text` (wait until it appears), `textGone` (until it disappears), "
        "or `time` (a number of SECONDS — the parameter is `time`, not `seconds`/"
        "`timeout`). Use this instead of the shell `wait_for` tool for anything "
        "happening inside the page."
    ),
}


# ---------------------------------------------------------------------------
# Enablement + connection
# ---------------------------------------------------------------------------


def enabled() -> bool:
    """Mounted on macOS by default (that is where a desktop browser is); a
    headless Linux server would only ever fail the preflight, so it is off
    there unless AANYA_BROWSER=1 says otherwise."""
    flag = os.environ.get("AANYA_BROWSER", "").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    if flag in {"1", "true", "yes", "on"}:
        return True
    return sys.platform == "darwin"


def cdp_endpoint() -> str:
    return os.environ.get("AANYA_BROWSER_CDP", "").strip() or _DEFAULT_CDP


def browser_app() -> str:
    return os.environ.get("AANYA_BROWSER_APP", "").strip() or _DEFAULT_APP


def profile_dir() -> Path:
    raw = os.environ.get("AANYA_BROWSER_PROFILE", "").strip()
    return Path(raw).expanduser() if raw else _DEFAULT_PROFILE


def _cdp_port() -> int:
    try:
        return int(cdp_endpoint().rsplit(":", 1)[1].split("/")[0])
    except (ValueError, IndexError):
        return 9222


def cdp_alive(timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(f"{cdp_endpoint()}/json/version", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _cookie_domain_matches(host: str, cookie_domain: str) -> bool:
    """Standard cookie-domain rule: a cookie with domain d (leading dot
    ignored) applies to host h when h == d or h ends with '.' + d. So a
    '.linkedin.com' cookie applies to www.linkedin.com."""
    h = (host or "").lower().lstrip(".")
    d = (cookie_domain or "").lower().lstrip(".")
    return bool(d) and (h == d or h.endswith("." + d))


def session_cookies(host: str, timeout: float = 8.0) -> dict[str, str]:
    """The live cookies (INCLUDING httpOnly ones like li_at) the automation
    browser currently holds for `host`, read straight from the running browser
    over CDP — NOT from the on-disk cookie DB (which is encrypted and version-
    fragile). This is the enabling piece for replaying a captured API call with
    the site's real session. Returns {name: value}; empty dict if the browser
    isn't up or the read fails (best-effort — a caller degrades to the browser
    UI). Values are secrets: never print them.

    Uses CDP Network.getAllCookies over the browser-level WebSocket. document.
    cookie is NOT enough — it can't see httpOnly cookies, which is exactly the
    auth cookie on most sites.
    """
    import asyncio
    import json as _json

    h = (host or "").strip().lower()
    if not h:
        return {}

    async def _fetch() -> dict:
        import websockets

        info = _json.loads(
            urllib.request.urlopen(f"{cdp_endpoint()}/json/version", timeout=timeout).read()
        )
        ws_url = info["webSocketDebuggerUrl"]
        async with websockets.connect(ws_url, max_size=50 * 1024 * 1024) as ws:
            await ws.send(_json.dumps({"id": 1, "method": "Network.getAllCookies"}))
            while True:
                msg = _json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
                if msg.get("id") == 1:
                    if "error" in msg:
                        return {}
                    out = {}
                    for c in msg.get("result", {}).get("cookies", []):
                        if _cookie_domain_matches(h, c.get("domain", "")):
                            out[c["name"]] = c["value"]
                    return out

    try:
        return asyncio.run(asyncio.wait_for(_fetch(), timeout=timeout + 2))
    except Exception as exc:
        print(f"[browser] warning: could not read session cookies for {h}: {exc}", file=sys.stderr)
        return {}


def instance_running() -> bool:
    """Is OUR automation instance (identified by its profile dir) alive? The
    user's own copy of the same browser, with its own profile, never matches."""
    try:
        out = subprocess.run(
            ["pgrep", "-f", f"--user-data-dir={profile_dir()}"],
            capture_output=True, text=True, timeout=5,
        )
        return bool(out.stdout.strip())
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Server-side browser is OFF by default
# ---------------------------------------------------------------------------
#
# The automation browser is the USER'S Mac's Chrome. When the brain runs on
# aanya-server (Linux), a "browser" that launched on the server would be a
# different machine with none of the user's logins — and worse, would look like
# it worked. So on a remote brain every browser tool is declared
# runs_on="device" (routed over the app-native device link; see
# device_routing/device_exec) and THIS module refuses to launch, attach to, or
# spawn anything on the server itself. AANYA_ALLOW_SERVER_BROWSER=1 is the one
# explicit opt-out, for a developer deliberately running a headless browser on
# the server box (it restores the old behaviour, including attaching to
# AANYA_BROWSER_CDP).

SERVER_BROWSER_REFUSAL = (
    "error: the automation browser must run on the user's own Mac, not on this "
    "server. Browser tools are routed to the connected Mac through the device "
    "link; nothing was launched or attached to on the server. Ask the user to "
    "open the aanya desktop app and sign in, then retry. (Developers only: set "
    "AANYA_ALLOW_SERVER_BROWSER=1 to deliberately run a browser on the server.)"
)


def server_browser_allowed() -> bool:
    return os.environ.get("AANYA_ALLOW_SERVER_BROWSER", "").strip().lower() in {"1", "true", "yes", "on"}


def server_browser_refusal() -> str | None:
    """The loud error to return when this process is a remote brain and was not
    explicitly told to run a browser itself; None when a local browser is fine
    (the brain IS the Mac, or AANYA_ALLOW_SERVER_BROWSER=1)."""
    if brain_is_remote() and not server_browser_allowed():
        return SERVER_BROWSER_REFUSAL
    return None


def _extension_args() -> list[str]:
    """Unpacked extensions to force-load on every launch (comma-separated dirs
    in AANYA_BROWSER_EXTENSIONS). A developer-mode/unpacked extension already
    in the profile can get dropped on an automation launch, so naming it here
    guarantees it loads — e.g. a site's own Run/Notes widget that only exists
    as an extension. Off by default; only existing directories are passed."""
    import os as _os
    raw = (_os.environ.get("AANYA_BROWSER_EXTENSIONS") or "").strip()
    if not raw:
        return []
    dirs = [d.strip() for d in raw.split(",") if d.strip() and _os.path.isdir(_os.path.expanduser(d.strip()))]
    return [f"--load-extension={','.join(_os.path.expanduser(d) for d in dirs)}"] if dirs else []


def launch_instance() -> None:
    """Start a separate instance of the browser on our profile with remote
    debugging on. `-n` forces a new instance even if the user already has the
    same app open on their own profile.

    Refuses (raises) on a remote brain — see the block above: launching a
    browser on the server is never what a Mac-purposed tool wants."""
    refusal = server_browser_refusal()
    if refusal:
        raise RuntimeError(refusal)
    profile_dir().mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            # -g: open behind whatever the user is working in.
            "open", "-g", "-na", browser_app(), "--args",
            f"--remote-debugging-port={_cdp_port()}",
            f"--user-data-dir={profile_dir()}",
            "--no-first-run", "--no-default-browser-check",
            *_extension_args(),
            "about:blank",
        ],
        check=False, capture_output=True, timeout=15,
    )


def is_automation_browser_pid(pid: int) -> bool:
    """True when pid is OUR browser instance (matched by its profile dir), never
    the user's own browser."""
    from .. import macos_focus

    return f"--user-data-dir={profile_dir()}" in macos_focus.pid_command(pid)


def kill_instance() -> None:
    """Stop only OUR instance — matched by profile dir, so the user's own
    browser windows are never touched."""
    subprocess.run(["pkill", "-f", f"--user-data-dir={profile_dir()}"], check=False, capture_output=True, timeout=10)
    for _ in range(40):
        if not instance_running():
            return
        time.sleep(0.25)


def _wait_cdp(seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cdp_alive():
            return True
        time.sleep(0.5)
    return False


def ensure_browser_reachable(wait: float = 20.0) -> str | None:
    """None if the CDP endpoint answers; otherwise an error string that tells
    the model exactly what to do next. Launches our own instance when nothing
    is listening — that is always safe, it is a separate profile.

    On a remote brain this NEVER launches anything, spawns anything, or falls
    back to a CDP endpoint on the server: it returns a loud error saying the
    browser belongs on the user's Mac (see SERVER_BROWSER_REFUSAL)."""
    refusal = server_browser_refusal()
    if refusal:
        return refusal
    if cdp_alive():
        return None
    if sys.platform != "darwin" and not os.environ.get("AANYA_BROWSER_CDP"):
        return (
            f"error: browser not reachable at {cdp_endpoint()} — no browser with remote "
            "debugging is running on this host (set AANYA_BROWSER_CDP to attach to one)"
        )
    if not instance_running():
        launch_instance()
    if _wait_cdp(wait):
        return None
    if instance_running():
        return (
            f"error: the automation browser ({browser_app()}) is running but {cdp_endpoint()} "
            "is not answering. Call browser_connect with relaunch=true to restart it."
        )
    return (
        f"error: could not launch {browser_app()} for automation. Check the app is installed "
        "(AANYA_BROWSER_APP names it) and is a Chromium-family browser."
    )


def _connect(relaunch: bool = False, **_) -> str:
    refusal = server_browser_refusal()
    if refusal:
        return refusal
    if relaunch:
        kill_instance()
        launch_instance()
        if _wait_cdp(25):
            return f"connected: relaunched the automation browser; {cdp_endpoint()} is up."
        return f"error: relaunched {browser_app()} but {cdp_endpoint()} never answered."
    problem = ensure_browser_reachable()
    return problem or (
        f"connected: automation browser reachable at {cdp_endpoint()} "
        f"(own profile at {profile_dir()} — logins made in that window persist)."
    )


# ---------------------------------------------------------------------------
# The MCP server + per-tool handlers
# ---------------------------------------------------------------------------

_SERVER: mcp_client.MCPServer | None = None


def _server() -> mcp_client.MCPServer:
    global _SERVER
    if _SERVER is None:
        _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        _SERVER = mcp_client.MCPServer(
            name="playwright",
            command="npx",
            args=[
                "-y", f"{PACKAGE}@{PINNED_VERSION}",
                # Through the relay that keeps Chrome in the background (cdp_relay.py).
                "--cdp-endpoint", cdp_relay.endpoint_for(cdp_endpoint()),
                "--image-responses", "omit",       # screenshots go to files; providers here are text-first
                "--output-dir", str(_OUTPUT_DIR),
                # Playwright's defaults (5s action / 60s navigation) are tuned
                # for test suites on fast fixtures; a real site over a real
                # network needs more slack before an action counts as failed.
                "--timeout-action", "15000",
                "--timeout-navigation", "45000",
            ],
        )
    return _SERVER


def _truncate(text: str, limit: int = _MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return (
        text[:limit]
        + f"\n…[truncated: {len(text) - limit:,} more chars — narrow it with browser_find, "
        "a `target`, or a smaller `depth`]"
    )


def decorate_result(tool_name: str, arguments: dict, text: str, is_error: bool = False) -> str:
    """What the model finally sees for one browser tool call: the MCP text plus
    aanya's own additions. Shared by the local handler and the device executor
    (``device_exec.execute_browser_mcp_tool``) so a call made on the Mac's
    Chrome and one made on a local Chrome produce byte-identical results.

    Site memory: navigating to a page is aanya arriving somewhere she may
    already have a map for. Record the page (builds the sitemap on its own)
    and, if she has learned anything about this host before, surface the whole
    map right here so she goes straight to what she needs instead of
    re-crawling. Best-effort — a store hiccup must not affect the navigation
    result. Finally the 30k truncation.
    """
    text = text or "(no output)"
    if tool_name == "browser_navigate" and not is_error:
        url = (arguments or {}).get("url") or ""
        try:
            from .. import site_memory
            site_memory.note_visit(url)
            site_map = site_memory.render_map(url)
        except Exception:
            site_map = ""
        if site_map:
            text = f"[site memory] {site_map}\n\n{text}"
    return _truncate(text)


def _make_handler(tool_name: str):
    def handler(cancel_event=None, **arguments) -> str:
        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"
        problem = ensure_browser_reachable()
        if problem:
            return problem
        from .. import macos_focus

        try:
            # The relay already stops Chrome coming forward on new or selected
            # tabs; this is the backstop for a page opening a popup itself.
            # It only acts when aanya's own browser is what took the front.
            with macos_focus.user_keeps_focus(culprit=is_automation_browser_pid):
                outcome = _server().call(tool_name, arguments)
        except mcp_client.MCPServerError as exc:
            return f"error: browser automation unavailable: {exc}"
        return decorate_result(tool_name, arguments, outcome.text, outcome.is_error)

    handler.__name__ = f"browser_mcp_{tool_name}"
    return handler


def _sanitize_schema(schema: dict | None) -> dict:
    schema = dict(schema or {})
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    return schema


def load_cached_tools() -> list[dict]:
    try:
        data = json.loads(CACHE_PATH.read_text())
    except (OSError, ValueError) as exc:
        print(f"[browser_mcp] warning: schema cache unreadable ({exc}); browser tools not mounted", file=sys.stderr)
        return []
    return [t for t in data.get("tools", []) if t.get("name") not in EXCLUDED_TOOLS]


def mount() -> list[str]:
    """Register every cached Playwright tool. Returns the names mounted."""
    names: list[str] = []
    for spec in load_cached_tools():
        name = spec["name"]
        description = (spec.get("description") or "").rstrip(".") + "." + _DESCRIPTION_HINTS.get(name, "")
        register(Tool(
            name=name,
            description=description,
            parameters=_sanitize_schema(spec.get("inputSchema")),
            handler=_make_handler(name),
            # All of these act on ONE shared browser/page; concurrent calls
            # would race each other on the same tab.
            parallel_safe=False,
            # One family: these are used together, so once any of them earns
            # a full parameter schema in a turn, all of them get one — see
            # Tool.family for the incident this prevents.
            family=_FAMILY,
            # The browser is the user's Mac's Chrome. With a remote brain the
            # call is executed there over the device link (never on the
            # server) — see device_exec.execute_browser_mcp_tool. On a Mac
            # brain plan_route says "local" and this handler runs as before.
            runs_on="device",
            bridgeable=False,
        ))
        names.append(name)
    register(Tool(
        name="browser_connect",
        description=(
            "Check that the automation browser is reachable (it is aanya's own Chrome "
            "window with a persistent profile — logins made there stick; if a site needs "
            "the user's account, try its sign-in page yourself with an account this "
            "browser already holds, and ask them only for a password or a code). With "
            "relaunch=true, restarts that browser instance — use it when another "
            "browser_* tool reports the browser is running but not answering."
        ),
        parameters={
            "type": "object",
            "properties": {
                "relaunch": {
                    "type": "boolean",
                    "description": "Kill and relaunch aanya's automation browser instance (never the user's own browser).",
                }
            },
        },
        handler=_connect,
        parallel_safe=False,
        family=_FAMILY,
        runs_on="device",
        bridgeable=False,
    ))
    names.append("browser_connect")
    return names


def refresh() -> int:
    """Regenerate the schema cache from a live server (dev-time command)."""
    srv = _server()
    tools = [
        {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
        for t in srv.tools()
        if t.name not in EXCLUDED_TOOLS
    ]
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps({
        "_comment": (
            "Schema cache for the Playwright MCP server, generated by "
            "`python -m orchestrator.tools.browser_mcp refresh`. Lets the browser tools "
            "register at startup without spawning the server; the server is only started "
            "on the first real call."
        ),
        "server": {"package": PACKAGE, "version": PINNED_VERSION},
        "tools": tools,
    }, indent=1))
    srv.stop()
    return len(tools)


if enabled():
    mount()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "refresh":
        print(f"cache refreshed: {refresh()} tools -> {CACHE_PATH}")
    else:
        print("usage: python -m orchestrator.tools.browser_mcp refresh")
