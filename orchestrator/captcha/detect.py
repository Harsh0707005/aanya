"""Detect an hCaptcha (or reCAPTCHA) on the current page and read its state.

Host-page-visible signals (iframe rects, the hidden response token) are read
via one of TWO channels — **never mixed within a single solve**:

- `detect_host_via_conn(conn)` — raw CDP `Runtime.evaluate` against the SAME
  `cdp.Conn` (i.e. the same page target/websocket) a solve's clicks and
  challenge-frame reads already go through. This is what `solve.py` uses
  for every in-flow check, and it's the fix for a real, confirmed live bug:
  reading the host page via a channel independent of the one driving clicks
  (previously: Playwright MCP's `browser_evaluate`, which acts on whichever
  tab MCP itself considers "active") can silently read a DIFFERENT browser
  tab than the one being clicked in, whenever more than one tab matches the
  same URL — verified live with three simultaneous
  `accounts.hcaptcha.com/demo` tabs open, where the checkbox click really
  did open the challenge on the tab CDP was driving, while every rect used
  to compute where to click came back from a different, still-parked tab —
  guaranteeing every click landed off-screen. See `cdp.evaluate_host`'s
  docstring for the full incident.
- `detect_host(url_substr)` — the original Playwright-MCP-based path.
  Correct and fine to use ONLY when no CDP connection is open yet at all
  (the two standalone, read-only actions `solve.status_text` and
  `solve.wait_for_human`, neither of which drives any clicks) — there is no
  "other channel" for it to disagree with in that case. Do NOT call this
  once a solve has opened a `cdp.Conn` and started clicking; use
  `detect_host_via_conn` with that same connection instead.

Anything INSIDE the challenge frame (a genuinely cross-origin iframe, where
`contentDocument` is null and host-page JS can't reach in at all) always
goes through raw CDP against that frame's own execution context — see
`read_challenge_frame` — regardless of which of the two host-detection paths
above was used.

Verified live against https://accounts.hcaptcha.com/demo (see docs/captcha.md
for the full mechanics this was built against): both hCaptcha iframes carry
"hCaptcha" in their title, and — a real bug caught by testing this live, not
assumed — the CHECKBOX iframe's real title is "Widget containing checkbox
for hCaptcha security challenge", which itself contains the substring
"challenge". So matching on `/challenge/i` independently picks the checkbox
iframe by mistake (array order wins the `.find()`). Fixed by matching
"checkbox" first (verified unique to that iframe) and treating "challenge"
as simply THE OTHER hCaptcha iframe, not a second independent keyword match.
An area-based fallback (challenge = the larger iframe) only applies if no
title contains "checkbox" at all. The challenge iframe is always present in
the DOM, parked at y=-9999 when idle.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .. import mcp_client
from ..tools import browser_mcp
from . import cdp

# Runs via Playwright MCP's browser_evaluate `function` parameter (a plain
# JS function source — NOT self-invoked, Playwright calls it itself).
_HOST_DETECT_JS = r"""() => {
  const iframes = Array.from(document.querySelectorAll('iframe'));
  const rectOf = (el) => { const r = el.getBoundingClientRect(); return {x: r.x, y: r.y, width: r.width, height: r.height}; };
  const hc = iframes.filter(f => /hcaptcha/i.test(f.title || ''));
  const rc = iframes.filter(f => /recaptcha/i.test(f.title || '') || /recaptcha/i.test(f.src || ''));
  let vendor = 'none';
  let checkbox = null, challenge = null;
  if (hc.length) {
    vendor = 'hcaptcha';
    // "checkbox" only ever appears in the checkbox iframe's own title, so
    // match on it first. Do NOT independently match "challenge" — the
    // checkbox iframe's real title ("Widget containing checkbox for
    // hCaptcha security challenge") also contains that word.
    checkbox = hc.find(f => /checkbox/i.test(f.title || ''));
    if (checkbox) {
      const rest = hc.filter(f => f !== checkbox);
      challenge = rest.length === 1 ? rest[0] : rest.slice().sort((a, b) => {
        const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
        return (rb.width * rb.height) - (ra.width * ra.height);
      })[0] || null;
    } else {
      // No title matched "checkbox" at all — fall back to area (checkbox is
      // the smaller of the two).
      const sorted = hc.slice().sort((a, b) => {
        const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
        return (ra.width * ra.height) - (rb.width * rb.height);
      });
      checkbox = sorted[0] || null;
      challenge = sorted[sorted.length - 1] || null;
    }
  } else if (rc.length) {
    vendor = 'recaptcha';
  }
  const tokenEl = document.querySelector('textarea[name="h-captcha-response"]') ||
                  document.querySelector('textarea[name="g-recaptcha-response"]');
  return {
    vendor: vendor,
    checkbox_rect: checkbox ? rectOf(checkbox) : null,
    challenge_rect: challenge ? rectOf(challenge) : null,
    token_present: !!(tokenEl && tokenEl.value && tokenEl.value.length > 0),
    token_field: tokenEl ? tokenEl.getAttribute('name') : null,
    hcaptcha_iframe_count: hc.length,
  };
}"""

# The exact same JS body as `_HOST_DETECT_JS`, wrapped as a self-invoked
# expression rather than a bare function literal — this is the form raw CDP
# `Runtime.evaluate` needs (it evaluates an EXPRESSION, it doesn't call a
# function value the way Playwright's `browser_evaluate` does). Deliberately
# derived from `_HOST_DETECT_JS` itself (not a second hand-copy) so the two
# channels can never silently drift onto different detection logic.
_HOST_DETECT_EXPR = f"({_HOST_DETECT_JS})()"

# Runs via raw CDP Runtime.evaluate as a self-invoked expression, directly
# against the cross-origin challenge frame's own execution context.
_CHALLENGE_FRAME_JS = r"""(() => {
  const cv = document.querySelector('canvas');
  const pt = document.querySelector('.prompt-text');
  const err = document.querySelector('.display-error');
  const submit = document.querySelector('.button-submit');
  const refresh = document.querySelector('.refresh');
  const rectOf = (el) => { if (!el) return null; const r = el.getBoundingClientRect(); return {x: r.x, y: r.y, width: r.width, height: r.height}; };
  return {
    has_canvas: !!cv,
    canvas_rect: rectOf(cv),
    canvas_device: cv ? [cv.width, cv.height] : null,
    prompt_text: pt ? pt.innerText.trim() : null,
    error_visible: err ? (getComputedStyle(err).display !== 'none') : false,
    error_text: err ? err.innerText.trim() : null,
    submit_rect: rectOf(submit),
    submit_label: submit ? submit.innerText.trim() : null,
    refresh_rect: rectOf(refresh),
  };
})()"""


@dataclass
class DetectResult:
    present: bool
    vendor: str  # "hcaptcha" | "recaptcha" | "none"
    checkbox_rect: dict | None
    challenge_rect: dict | None
    challenge_visible: bool
    solved: bool
    token_field: str | None
    error: str | None = None


def _extract_json(text: str):
    """Playwright MCP's browser_evaluate wraps its return value in prose —
    typically '### Result\\n{...}' followed by a '### Ran Playwright code'
    section that ECHOES THE SOURCE (itself full of braces), then '### Open
    tabs' / '### Page'. A naive find("{")/rfind("}") grabs everything up to
    the LAST brace anywhere in that trailing appendix, not the JSON object's
    own closing brace — verified live: it silently swallowed the whole
    "Ran Playwright code" section this way. Balanced-brace scanning from the
    first "{" (respecting string literals, so a brace inside a JS string in
    that trailing section can't matter anyway since we stop before reaching
    it) finds the JSON object's own true end instead."""
    raw = (text or "").strip()
    if not raw:
        return None
    start = raw.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape = False
    end = None
    for i in range(start, len(raw)):
        ch = raw[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end is None:
        return None
    try:
        return json.loads(raw[start : end + 1])
    except (json.JSONDecodeError, TypeError):
        return None


def _host_evaluate(function_js: str) -> tuple[dict | None, str | None]:
    problem = browser_mcp.ensure_browser_reachable()
    if problem:
        return None, problem
    try:
        outcome = browser_mcp._server().call("browser_evaluate", {"function": function_js})
    except mcp_client.MCPServerError as exc:
        return None, f"error: browser automation unavailable: {exc}"
    if outcome.is_error:
        return None, outcome.text or "error: browser_evaluate failed"
    data = _extract_json(outcome.text or "")
    if data is None:
        return None, f"error: could not parse browser_evaluate output: {(outcome.text or '')[:200]}"
    return data, None


def _build_detect_result(data: dict) -> DetectResult:
    """Shared parsing of the host-detect JS's return value into a
    `DetectResult`, used identically by both the Playwright-MCP path
    (`detect_host`) and the raw-CDP path (`detect_host_via_conn`) — the two
    channels must never disagree about how to interpret the same shape of
    data, only about how they FETCH it."""
    vendor = data.get("vendor") or "none"
    challenge_rect = data.get("challenge_rect")
    challenge_visible = bool(
        challenge_rect
        and challenge_rect.get("y", -9999) > -1000
        and challenge_rect.get("width", 0) > 0
        and challenge_rect.get("height", 0) > 0
    )
    return DetectResult(
        present=vendor != "none",
        vendor=vendor,
        checkbox_rect=data.get("checkbox_rect"),
        challenge_rect=challenge_rect,
        challenge_visible=challenge_visible,
        solved=bool(data.get("token_present")),
        token_field=data.get("token_field"),
    )


def detect_host(url_substr: str = "hcaptcha") -> DetectResult:
    """Host-page-visible CAPTCHA state via Playwright MCP's
    `browser_evaluate`, acting on whichever tab MCP itself currently
    considers "active". Does NOT touch the cross-origin challenge frame's
    own internals — use `read_challenge_frame` via CDP for that once you
    have the frame's execution context id.

    **Only safe to use when no CDP connection is open for this solve yet**
    (currently: `solve.status_text` / `solve.wait_for_human`, both read-only
    with no clicks of their own). Once a solve has opened a `cdp.Conn` and
    is clicking through it, use `detect_host_via_conn(conn)` instead — MCP's
    "active tab" has no guaranteed relationship to the specific page target
    that connection is driving, and reading one while clicking the other is
    exactly the bug documented at the top of this module and in
    `cdp.evaluate_host`.

    `url_substr` is accepted for a consistent call signature across this
    module but the detection itself always runs against whichever page is
    currently active in the automation browser (Playwright MCP's
    browser_evaluate has no notion of "which tab" beyond that).
    """
    data, err = _host_evaluate(_HOST_DETECT_JS)
    if err:
        return DetectResult(False, "none", None, None, False, False, None, error=err)
    return _build_detect_result(data)


async def detect_host_via_conn(conn: cdp.Conn) -> DetectResult:
    """Host-page-visible CAPTCHA state read over the SAME raw-CDP `conn` a
    solve's clicks and challenge-frame reads already use — i.e. guaranteed
    to be the exact page target being driven, never a different tab. This is
    the call every in-flow check inside `solve.py` uses once a connection is
    open; see the module docstring and `cdp.evaluate_host` for why this
    single-channel guarantee is what the whole fix rests on."""
    try:
        data = await cdp.evaluate_host(conn, _HOST_DETECT_EXPR)
    except cdp.CDPError as exc:
        return DetectResult(
            False, "none", None, None, False, False, None, error=f"error: host-page CDP read failed: {exc}"
        )
    if not isinstance(data, dict):
        return DetectResult(
            False, "none", None, None, False, False, None,
            error=f"error: host-page CDP read returned no usable data (got {type(data).__name__})",
        )
    return _build_detect_result(data)


async def read_challenge_frame(conn: cdp.Conn, context_id: int) -> dict:
    """State INSIDE the cross-origin challenge frame: prompt text, canvas
    presence/rect/device-size, submit/refresh button rects+labels, and error
    banner visibility. Read via raw CDP since host-page JS cannot reach
    across the origin boundary."""
    try:
        value = await cdp.evaluate(conn, _CHALLENGE_FRAME_JS, context_id=context_id, timeout=15.0)
    except cdp.CDPError:
        return {"has_canvas": False}
    return value if isinstance(value, dict) else {"has_canvas": False}
