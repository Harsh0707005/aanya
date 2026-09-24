"""web_api_probe — see the API behind what a website actually does.

The reverse-engineering assist for the site map. After you do something in the
browser (click a button, send a message, submit a form), the page fires the
real work off to an API in the background. This tool reads the browser's own
network log and distills the firehose (a real page fires 100+ requests —
scripts, images, fonts, telemetry) down to the handful of genuine API calls,
ranked so the data-changing action request rises to the top. Then, on one
specific request, it returns a clean, secret-masked recipe: method, URL, the
auth-relevant headers, and the request/response body shape — ready to save to
the site map with `site_note(kind='api', ...)` so next time you call the API
directly instead of clicking through the UI again.

Two modes:
  - list (no `index`): the ranked candidate API calls that fired, each with the
    number to inspect it.
  - detail (`index=N`): the full cleaned recipe for candidate N.

Works only while the automation browser is on the page whose traffic you want
(the network log is per page-load). Generic over any site.
"""

from __future__ import annotations

import re
import urllib.parse

from . import browser_mcp
from .base import Tool
from .registry import register

# Static assets and telemetry never carry the action — drop them so the real
# API calls aren't buried. Deliberately broad; a false drop just means the
# model inspects one more candidate, never a wrong answer.
_ASSET_EXT = re.compile(
    r"\.(?:js|mjs|css|png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|otf|eot|map|mp4|webm|m4s|wasm)"
    r"(?:\?|$)", re.I
)
_NOISE_HOST = re.compile(
    r"(?:google-analytics|googletagmanager|doubleclick|analytics|/collect|/beacon|"
    r"/pixel|hotjar|segment\.|mixpanel|fullstory|sentry|/li/track|/platform-telemetry|"
    r"licdn\.com|gstatic|fonts\.googleapis|cdn\.)", re.I
)
# Path shapes that mark a real API endpoint (boost these).
_API_PATH = re.compile(r"(?:/api/|/graphql|/gql|/voyager/|/rest/|/ajax/|/v\d+/)", re.I)
_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}

# Header values that must never be dumped into the conversation/logs verbatim.
_SECRET_HEADER = re.compile(r"^(?:cookie|authorization|x-.*-token|.*-token|.*csrf.*|set-cookie)$", re.I)

_LINE_RE = re.compile(r"^\s*(\d+)\.\s*\[(\w+)\]\s*(\S+)")


def _mask(value: str) -> str:
    v = (value or "").strip()
    if len(v) <= 10:
        return "<redacted>"
    return f"{v[:4]}…{v[-3:]} (redacted, {len(v)} chars)"


def _mask_headers_text(text: str) -> str:
    """Mask secret header VALUES in a 'Name: value' block, keeping the shape so
    the recipe still says WHICH headers are needed without leaking the token."""
    out = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*([A-Za-z0-9-]+)\s*:\s*(.*)$", line)
        if m and _SECRET_HEADER.match(m.group(1)):
            out.append(f"{m.group(1)}: {_mask(m.group(2))}")
        else:
            out.append(line)
    return "\n".join(out)


def _score(method: str, url: str) -> int:
    s = 0
    if method.upper() in _CHANGING:
        s += 3
    path = urllib.parse.urlparse(url).path or ""
    if _API_PATH.search(url):
        s += 2
    if "?" in url:
        s += 1
    if path.count("/") >= 3:  # deep paths are usually resources, not the doc
        s += 1
    return s


def _is_candidate(method: str, url: str) -> bool:
    if _ASSET_EXT.search(url) or _NOISE_HOST.search(url):
        return False
    # Keep anything that changes data, or looks like an API path, or is an XHR
    # to a JSON-ish endpoint. A plain top-level GET to an html page is dropped.
    if method.upper() in _CHANGING:
        return True
    if _API_PATH.search(url):
        return True
    return False


def _parse_list(text: str) -> list[tuple[int, str, str]]:
    rows = []
    for line in (text or "").splitlines():
        m = _LINE_RE.match(line)
        if m:
            rows.append((int(m.group(1)), m.group(2).upper(), m.group(3)))
    return rows


def _server_call(name: str, args: dict) -> tuple[str, bool]:
    problem = browser_mcp.ensure_browser_reachable()
    if problem:
        return problem, True
    try:
        outcome = browser_mcp._server().call(name, args)
    except Exception as exc:  # MCPServerError etc.
        return f"error: browser automation unavailable: {exc}", True
    return (outcome.text or ""), bool(outcome.is_error)


def probe(fetch, filter: str = "", index: int | None = None, top: int = 8) -> str:
    """Distil the network log into ranked candidates / one masked recipe.

    ``fetch(tool_name, args) -> (text, is_error)`` is the ONLY thing that
    touches a browser — it reads the network log. Everything else (candidate
    filtering, ranking, secret masking, formatting) is pure and lives here, so
    running the browser on the user's Mac (``device_exec.execute_web_api_probe``
    supplies a fetch that goes over the device link) changes nothing about what
    the model is shown."""
    # ---- detail mode -------------------------------------------------------
    if index is not None:
        recipe = {"request": {}, "response": {}}
        for part, key in (
            ("request-headers", "headers"),
            ("request-body", "body"),
            ("response-headers", "resp_headers"),
            ("response-body", "resp_body"),
        ):
            text, is_err = fetch("browser_network_request", {"index": int(index), "part": part})
            if is_err:
                # index out of range / no such request — return the raw error
                return text or f"error: could not read request #{index}."
            text = text.strip()
            if part.endswith("headers"):
                text = _mask_headers_text(text)
            text = text[:1500]
            (recipe["request"] if part.startswith("request") else recipe["response"])[key] = text
        lines = [
            f"API recipe for request #{index} (secret header values masked — save the useful "
            "parts with site_note(kind='api')):",
            "",
            "REQUEST headers:",
            recipe["request"].get("headers", "(none)"),
            "",
            "REQUEST body:",
            recipe["request"].get("body", "(none)"),
            "",
            "RESPONSE headers:",
            recipe["response"].get("resp_headers", "(none)"),
            "",
            "RESPONSE body (preview):",
            recipe["response"].get("resp_body", "(none)"),
        ]
        return "\n".join(lines)

    # ---- list mode ---------------------------------------------------------
    args = {"static": False}
    if (filter or "").strip():
        args["filter"] = filter.strip()
    text, is_err = fetch("browser_network_requests", args)
    if is_err:
        return text or "error: could not read the network log."
    rows = _parse_list(text)
    if not rows:
        return (
            "No network requests captured on this page. The log is per page-load — "
            "navigate to the page and perform the action first, then probe."
        )
    cands = [(i, m, u) for (i, m, u) in rows if _is_candidate(m, u)]
    if not cands:
        return (
            "No API-like requests stood out from "
            f"{len(rows)} network events (mostly assets/telemetry). If the action fired "
            "an XHR you can still inspect a specific number with index=N, or pass a "
            "`filter` (e.g. 'api', 'graphql', a path fragment) to narrow the log."
        )
    cands.sort(key=lambda r: (-_score(r[1], r[2]), r[0]))
    lines = [
        f"Candidate API calls behind what just happened ({len(cands)} of {len(rows)} requests, "
        "ranked; data-changing calls first). Inspect one with web_api_probe(index=N), then save "
        "the useful ones with site_note(kind='api'):",
    ]
    for i, m, u in cands[: max(1, int(top))]:
        # trim very long URLs for the list; the detail view has the full one.
        shown = u if len(u) <= 140 else u[:137] + "…"
        lines.append(f"  #{i}  [{m}] {shown}")
    return "\n".join(lines)


def _web_api_probe(filter: str = "", index: int | None = None, top: int = 8) -> str:
    return probe(_server_call, filter=filter, index=index, top=top)


register(
    Tool(
        name="web_api_probe",
        description=(
            "Reverse-engineer the API behind a website action. After you do something in "
            "the browser (send a message, click submit, load a list), call this to see the "
            "REAL API request the page fired — it reads the browser's network log and "
            "distills the noise (scripts, images, telemetry) down to the ranked candidate "
            "API calls. With no index it lists them; with index=N it returns the full "
            "recipe for one (method, URL, the headers it needs, request/response body "
            "shape), with secret header values masked. Save the useful recipe to your site "
            "map with site_note(kind='api', ...) so next time you call the API directly "
            "instead of clicking through the UI. Needs the automation browser to be on the "
            "page whose traffic you want (the log is per page-load). Optional `filter` "
            "narrows the log by a substring (e.g. 'graphql', 'api', a path fragment)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "filter": {
                    "type": "string",
                    "description": "Optional substring to narrow the network log (e.g. 'api', 'graphql', a URL path fragment). List mode only.",
                },
                "index": {
                    "type": "integer",
                    "description": "The number of a specific request (from the list) to get its full cleaned recipe. Omit to list candidates.",
                },
                "top": {
                    "type": "integer",
                    "description": "How many top candidates to show in list mode (default 8).",
                },
            },
            "required": [],
        },
        handler=_web_api_probe,
        # Reads the USER'S Mac's automation browser network log. With a remote
        # brain that log is fetched over the device link and parsed here — see
        # device_exec.execute_web_api_probe.
        runs_on="device",
        bridgeable=False,
        # Drives the one shared browser session (its network log) — same as the
        # other browser_* tools, and part of the same family for schema
        # disclosure so it unlocks together with them.
        parallel_safe=False,
        family="browser",
    )
)
