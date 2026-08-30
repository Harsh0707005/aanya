"""web_api_call — actually CALL the API you reverse-engineered, with the site's
live session.

This is the acting half of the reverse-engineering loop. web_api_probe LEARNS
the API behind a website action (method, URL, the headers it needs) and you save
it to the site map with site_note(kind='api'). This tool then USES it: it makes
that HTTP request directly, automatically attaching the automation browser's
live cookies for the host (including httpOnly auth cookies like li_at that
document.cookie can't see) — so the call is authenticated as the signed-in user,
exactly as if the page had fired it. Next time you need that data or action you
hit the API in one call instead of navigating and clicking through the whole UI
again.

Reads (GET) are the sweet spot — fast, robust, no per-request nonce. A write
(POST/PUT/PATCH/DELETE) performs a REAL action on the user's account through
their live session (sending a message, submitting a form) — treat it exactly
like sending: do it only when the user asked for that action, VERIFY the result,
and if it fails, make ONE clean attempt and then fall back to the browser UI
rather than hammering it. Some writes carry a per-request nonce (a trackingId,
an idempotency key) that a blind replay won't have — those genuinely need the
UI; recognise that and fall back rather than retrying.

Nothing here is specific to any site — the mechanism is generic over any host
the browser is signed into.
"""

from __future__ import annotations

import json

import requests

from .. import site_memory
from . import browser_mcp
from .base import Tool
from .registry import register

_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}
_METHODS = {"GET", "HEAD", "OPTIONS"} | _CHANGING
_TIMEOUT = 25
_BODY_PREVIEW = 4000

# A recent, real-desktop UA so the endpoint sees the same client the browser is.
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)

# Location fragments that mean "you got bounced to a login / block wall" — a
# redirect to one of these is a session-expired / blocked signal, not success.
_AUTHWALL = ("login", "signin", "sign-in", "checkpoint", "authwall", "uas/login", "/auth")


def _cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def _preview(text: str) -> str:
    t = text or ""
    if len(t) <= _BODY_PREVIEW:
        return t
    return t[:_BODY_PREVIEW] + f"\n… (truncated, {len(t)} chars total)"


def _web_api_call(
    url: str,
    method: str = "GET",
    headers: dict | None = None,
    body: str = "",
    csrf_from_cookie: str = "",
    host: str = "",
    allow_no_session: bool = False,
) -> str:
    u = (url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        return "error: 'url' must be a full http(s) URL."
    m = (method or "GET").strip().upper()
    if m not in _METHODS:
        return f"error: unsupported method {method!r}. Use one of {', '.join(sorted(_METHODS))}."

    target_host = site_memory.host_of(host) if host else site_memory.host_of(u)

    # --- attach the live browser session -----------------------------------
    if not browser_mcp.cdp_alive():
        return (
            "error: the automation browser isn't running, so there's no session to use. "
            "Start it and sign into the site first, then retry — or do this through the browser UI."
        )
    cookies = browser_mcp.session_cookies(target_host)
    if not cookies and not allow_no_session:
        return (
            f"error: no live session for {target_host} in the automation browser (not signed in, "
            "or the session expired). Sign in there once in the browser UI, then retry. If this is "
            "a public endpoint that needs no login, pass allow_no_session=true."
        )

    req_headers = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
    }
    if cookies:
        req_headers["Cookie"] = _cookie_header(cookies)
    # csrf-token is a cookie value on many sites (e.g. LinkedIn's JSESSIONID).
    # The recipe masks the value, so the caller names the SOURCE cookie instead.
    csrf_name = (csrf_from_cookie or "").strip()
    if csrf_name and csrf_name in cookies:
        req_headers["csrf-token"] = cookies[csrf_name].strip('"')
    # Caller-supplied headers win (content-type, accept overrides, x-restli-…),
    # but never let them override the Cookie we just built from the live session.
    for k, v in (headers or {}).items():
        if str(k).strip().lower() == "cookie":
            continue
        req_headers[str(k)] = str(v)

    data = body.encode("utf-8") if (body and m in _CHANGING) else None

    try:
        resp = requests.request(
            m, u, headers=req_headers, data=data, timeout=_TIMEOUT, allow_redirects=False
        )
    except requests.Timeout:
        return f"error: request to {target_host} timed out after {_TIMEOUT}s. Try once more or use the browser UI."
    except requests.RequestException as exc:
        return f"error: request failed: {exc}"

    status = resp.status_code
    attached = f"(session: {len(cookies)} cookie(s) attached for {target_host})"

    # --- classify -----------------------------------------------------------
    if 300 <= status < 400:
        loc = resp.headers.get("Location", "")
        if any(frag in loc.lower() for frag in _AUTHWALL):
            return (
                f"session expired / blocked: {m} {u} redirected ({status}) to a login or checkpoint "
                f"page. The saved API still exists but your session is no longer valid — sign in "
                f"again in the automation browser, then retry (or use the browser UI). {attached}"
            )
        return f"{status} redirect to {loc or '(no Location)'} {attached}\n(not followed)"

    if status == 429:
        return (
            f"429 rate limited on {m} {u}. Do NOT retry in a loop — back off, and if you need this "
            f"now, get it through the browser UI instead. {attached}"
        )
    if status in (401, 403):
        return (
            f"{status} {'unauthorized' if status == 401 else 'forbidden'}: {m} {u}. {attached}\n"
            "Likely a missing/expired auth header (e.g. a csrf-token — pass csrf_from_cookie), an "
            "expired session, or the endpoint is protected. Make ONE corrected attempt, then fall "
            "back to the browser UI — don't hammer it.\nbody: " + _preview(resp.text)
        )

    body_text = _preview(resp.text)
    # Pretty-print JSON so the model can read the shape; fall back to raw text.
    ctype = resp.headers.get("Content-Type", "")
    if "json" in ctype.lower():
        try:
            body_text = _preview(json.dumps(resp.json(), indent=2)[: _BODY_PREVIEW * 2])
        except ValueError:
            pass

    ok = 200 <= status < 300
    verb = "OK" if ok else "returned an error status"
    note = "" if ok else "\nThis is a non-2xx response — read the body; don't assume it worked."
    if ok and m in _CHANGING:
        note = "\nWrite succeeded at the HTTP level — now VERIFY the actual effect (the change is real), don't just trust the 2xx."
    return f"{status} {verb} — {m} {u} {attached}{note}\nbody:\n{body_text}"


register(
    Tool(
        name="web_api_call",
        description=(
            "Call an API directly using the automation browser's live signed-in session — the "
            "acting half of reverse-engineering a site. After web_api_probe shows you the API "
            "behind an action and you save it with site_note(kind='api'), use THIS to hit that "
            "endpoint straight, instead of navigating and clicking the UI again. It auto-attaches "
            "the browser's real cookies for the host (including httpOnly auth cookies), so the "
            "request is authenticated as the signed-in user. Reads (GET) are fast and reliable. A "
            "write (POST/PUT/PATCH/DELETE) is a REAL action on the user's account — treat it like "
            "sending: only when the user asked for that action, verify the result, one clean try "
            "then fall back to the browser UI (never loop on a failure). If a write needs a "
            "per-request nonce the recipe can't provide (a trackingId etc.), use the UI instead. "
            "csrf-token is often a cookie value — name that cookie via csrf_from_cookie and it's "
            "attached automatically. Requires the automation browser to be running and signed into "
            "the site."
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Full https URL of the API endpoint to call (from your saved recipe).",
                },
                "method": {
                    "type": "string",
                    "description": "HTTP method (default GET). GET for reads; POST/PUT/PATCH/DELETE perform a real action.",
                },
                "headers": {
                    "type": "object",
                    "description": "Extra request headers the endpoint needs (e.g. content-type, accept, x-restli-protocol-version). The live Cookie is attached for you and can't be overridden here.",
                },
                "body": {
                    "type": "string",
                    "description": "Request body for a write method (raw string, e.g. a JSON payload). Ignored for GET.",
                },
                "csrf_from_cookie": {
                    "type": "string",
                    "description": "Name of a cookie whose value should also be sent as the csrf-token header (common pattern, e.g. JSESSIONID). Attached only if that cookie exists in the live session.",
                },
                "host": {
                    "type": "string",
                    "description": "Optional: which host's cookies to attach, if different from the URL's host. Defaults to the URL's host.",
                },
                "allow_no_session": {
                    "type": "boolean",
                    "description": "Set true only for a genuinely public endpoint that needs no login. Default false, so a logged-out call errors clearly instead of silently fetching a login page.",
                },
            },
            "required": ["url"],
        },
        handler=_web_api_call,
        # Uses the one shared browser session (its cookies) and performs outward
        # writes — keep it off the parallel path, and group it with the browser
        # family so it unlocks alongside web_api_probe / browser_* schemas.
        parallel_safe=False,
        family="browser",
    )
)
