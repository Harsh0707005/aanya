"""instagram_profiles — deterministic Instagram PROFILE extraction via browser.

Drives the real automation Chrome (Playwright MCP / CDP) for the entire flow:
navigate, read the rendered page, click followers / suggestions / feed hops.
No HTTP fetch of instagram.com pages and no private IG JSON endpoints.

Profile picture bytes still download from the public fbcdn image CDN via
requests (no DOM path to image bytes). Metadata + S3 storage unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import html as html_lib
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .base import Tool
from .registry import register

_ACTIONS = (
    "check_session",
    "extract",
    "extract_many",
    "walk",
    "get_profile",
    "list_profiles",
    "stats",
    "delete_profile",
)

_DEFAULT_CDP = "http://127.0.0.1:9222"
_DEFAULT_BUCKET = "aanya-image-harvest-014490262341"
_AWS_REGION = "ap-south-1"

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)

_MIME_EXT = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}

_INSTANCE_ID_CACHE: str | None = None

_OG_TITLE_RE = re.compile(r"^(.+?)\s*\(@([A-Za-z0-9._]+)\)")
_COUNTS_RE = re.compile(
    r"([\d,]+)\s+Followers?,\s*([\d,]+)\s+Following,\s*([\d,]+)\s+Posts?",
    re.I,
)
_BIO_RE = re.compile(r'on Instagram:\s*"(.*)"\s*$', re.S)
_PROFILE_ID_RE = re.compile(r'"profile_id":"(\d+)"')
_ANON_PIC_MARKER = "ig_cache_key=anonymous_profile_pic"
_USERNAME_HREF_RE = re.compile(r"^/([A-Za-z0-9._]+)/$")
_AUTHOR_FROM_OG_URL_RE = re.compile(
    r"^https://www\.instagram\.com/([A-Za-z0-9._]+)/"
)

# The walk has NO depth cap and NO profile-count cap. ``count`` of
# None/""/0/"unlimited" means "keep hopping until cancelled or dead-ended".
_WALK_HARD_CAP = None
_PROFILE_READY_TIMEOUT_S = 25.0
_DIALOG_READY_TIMEOUT_S = 12.0

# Profiles buffered per S3 + Postgres flush (see _batch_size).
_DEFAULT_BATCH_SIZE = 5

# Reserved path segments that look like /username/ but aren't profiles.
_NON_PROFILE_SEGMENTS = frozenset(
    {
        "p",
        "reel",
        "reels",
        "stories",
        "explore",
        "direct",
        "accounts",
        "about",
        "legal",
        "developer",
        "directory",
        "nametag",
        "tags",
        "locations",
        "graphql",
        "api",
        "static",
    }
)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _cdp_endpoint() -> str:
    return (os.environ.get("AANYA_BROWSER_CDP") or "").strip() or _DEFAULT_CDP


def _bucket() -> str:
    return (os.environ.get("IMAGE_HARVEST_S3_BUCKET") or "").strip() or _DEFAULT_BUCKET


def _parse_bool(val: Any, default: bool) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _batch_size(val: Any = None) -> int:
    """How many profiles to buffer before one S3 + Postgres flush.

    Explicit argument wins, then INSTAGRAM_PROFILES_BATCH_SIZE, then the
    default. Never returns < 1, so a bad value cannot disable flushing.
    """
    for raw in (val, os.environ.get("INSTAGRAM_PROFILES_BATCH_SIZE")):
        if raw in (None, ""):
            continue
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    return _DEFAULT_BATCH_SIZE


def _normalize_username(raw: str) -> str:
    u = (raw or "").strip()
    if u.startswith("@"):
        u = u[1:]
    u = u.strip().strip("/")
    if "instagram.com/" in u:
        path = urlparse(u if "://" in u else "https://" + u).path.strip("/")
        u = path.split("/")[0] if path else ""
    return u


def _comma_int(s: str) -> int | None:
    if not s or not re.search(r"\d", s):
        return None
    return int(re.sub(r"[^\d]", "", s))


def _meta_content(html: str, *, prop: str | None = None, name: str | None = None) -> str | None:
    """Pull a meta content= value; tolerant of attribute order / whitespace."""
    if prop:
        patterns = [
            rf'<meta\b[^>]*?\bproperty=["\']{re.escape(prop)}["\'][^>]*?\bcontent=["\'](.*?)["\'][^>]*?/?>',
            rf'<meta\b[^>]*?\bcontent=["\'](.*?)["\'][^>]*?\bproperty=["\']{re.escape(prop)}["\'][^>]*?/?>',
            rf'<meta\s+property=["\']{re.escape(prop)}["\']\s+content=["\'](.*?)["\']\s*/?>',
        ]
    else:
        assert name is not None
        patterns = [
            rf'<meta\s+content=["\'](.*?)["\']\s+name=["\']{re.escape(name)}["\']\s*/?>',
            rf'<meta\b[^>]*?\bname=["\']{re.escape(name)}["\'][^>]*?\bcontent=["\'](.*?)["\'][^>]*?/?>',
            rf'<meta\b[^>]*?\bcontent=["\'](.*?)["\'][^>]*?\bname=["\']{re.escape(name)}["\'][^>]*?/?>',
        ]
    for pat in patterns:
        m = re.search(pat, html, re.I | re.S)
        if m:
            return html_lib.unescape(m.group(1))
    return None


def _pace_sleep(seconds: float, cancel_event: Any = None) -> bool:
    """Sleep cooperatively. Returns True if cancelled."""
    if seconds <= 0:
        return False
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
            return True
        time.sleep(min(0.25, end - time.monotonic()))
    return False


# ---------------------------------------------------------------------------
# SSR HTML parser — pure, no network (kept for fixtures + in-page HTML)
# ---------------------------------------------------------------------------


def _parse_profile_html(html: str, expected_username: str | None = None) -> dict[str, Any]:
    """Parse Instagram profile meta/HTML into a profile dict.

    On success returns username/full_name/counts/bio/….
    On not-found (JS-only shell / missing og:title) returns
    ``{"error": "not_found", ...}``.
    """
    og_title = _meta_content(html, prop="og:title")
    if not og_title:
        return {
            "error": "not_found",
            "message": (
                "not found: page has no og:title (JS-only shell or unavailable "
                "profile). If this username should exist, sign in again in the "
                "automation browser and retry."
            ),
            "username": expected_username,
        }

    full_name: str | None = None
    username: str | None = None
    m = _OG_TITLE_RE.match(og_title.strip())
    if m:
        full_name = m.group(1).strip()
        username = m.group(2)

    og_desc = _meta_content(html, prop="og:description") or ""
    followers = following = posts = None
    cm = _COUNTS_RE.search(og_desc)
    if cm:
        followers = _comma_int(cm.group(1))
        following = _comma_int(cm.group(2))
        posts = _comma_int(cm.group(3))

    meta_desc = _meta_content(html, name="description") or ""
    bio_m = _BIO_RE.search(meta_desc)
    biography = bio_m.group(1) if bio_m else ""

    pic = _meta_content(html, prop="og:image")
    canonical = _meta_content(html, prop="og:url")
    mid = _PROFILE_ID_RE.search(html)
    user_id = int(mid.group(1)) if mid else None

    return {
        "username": username or expected_username,
        "full_name": full_name,
        "biography": biography,
        "followers_count": followers,
        "following_count": following,
        "posts_count": posts,
        "user_id": user_id,
        "profile_pic_url": pic,
        "profile_pic_url_hd": None,
        "canonical_url": canonical
        or (
            f"https://www.instagram.com/{username or expected_username}/"
            if (username or expected_username)
            else None
        ),
        "is_private": None,
        "is_verified": None,
        "is_business": None,
        "category_name": None,
        "external_url": None,
        "has_image": False,
        "image_sha256": None,
        "image_bytes": None,
        "image_width": None,
        "image_height": None,
        "image_resolution": "none",
        "s3_bucket": None,
        "s3_key": None,
        "image_mime": None,
    }


# ---------------------------------------------------------------------------
# Tab ownership — this harvest OWNS its own Instagram tab
#
# A separate scheduled job (the Ishita Gmail monitor) drives this same
# automation browser. When it made a Gmail tab current between two of our
# calls, our in-page session check ran against Gmail, read logged_in=false and
# the tool falsely reported "browser is up but not signed in to Instagram".
# The guard below re-asserts our own Instagram tab before EVERY browser
# action, so another job's tab can never hijack our navigation or make us
# misreport session state. Deterministic: MCP tab calls + DOM only.
# ---------------------------------------------------------------------------

_TAB_MARKER = "instagram.com"
_TAB_HOME_URL = "https://www.instagram.com/"
_own_tab_index: int | None = None
_own_tab_url: str | None = None
_tab_asserted_at: float = 0.0
_TABS_LINE_RE = re.compile(
    r"^\s*-\s*(\d+):\s*(\(current\)\s*)?\[(.*?)\]\((.*?)\)\s*$", re.M
)


def _tab_pinning_enabled() -> bool:
    """On by default: tab theft is a live failure, not a hypothetical."""
    return _parse_bool(os.environ.get("INSTAGRAM_PROFILES_PIN_TAB"), True)


def _tab_assert_ttl() -> float:
    """Seconds a successful tab assertion stays valid (0 = re-check every call)."""
    raw = (os.environ.get("INSTAGRAM_PROFILES_TAB_ASSERT_TTL") or "").strip()
    if raw == "":
        return 1.5
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 1.5


def _tab_state_path() -> Path:
    raw = (os.environ.get("INSTAGRAM_PROFILES_TAB_STATE") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".aanya" / "instagram_harvest" / "tab.json"


def _tab_load_state() -> None:
    global _own_tab_index, _own_tab_url
    try:
        data = json.loads(_tab_state_path().read_text())
    except (OSError, ValueError):
        return
    if isinstance(data, dict):
        idx = data.get("tab_index")
        if isinstance(idx, int) and idx >= 0:
            _own_tab_index = idx
        if data.get("url"):
            _own_tab_url = str(data["url"])


def _tab_remember(index: int, url: str) -> None:
    """Remember which tab is ours (in memory + best effort on disk)."""
    global _own_tab_index, _own_tab_url
    if index >= 0:
        _own_tab_index = index
    _own_tab_url = url or _TAB_HOME_URL
    try:
        path = _tab_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "owner": "instagram_profiles",
                    "tab_index": _own_tab_index,
                    "url": _own_tab_url,
                    "updated_at": time.time(),
                },
                indent=1,
            )
        )
    except OSError:
        pass


def _parse_tabs_text(text: str) -> list[dict[str, Any]]:
    """Parse ``browser_tabs`` list output, e.g. ``- 0: (current) [t](https://…)``."""
    out: list[dict[str, Any]] = []
    for m in _TABS_LINE_RE.finditer(text or ""):
        out.append(
            {
                "index": int(m.group(1)),
                "current": bool(m.group(2)),
                "title": m.group(3),
                "url": m.group(4),
            }
        )
    return out


def _raw_mcp(
    tool_name: str, arguments: dict | None = None, *, timeout: float = 45.0
) -> tuple[str | None, str | None]:
    """Call the MCP directly. Used by the tab guard so it never re-enters it."""
    bm = _browser_mod()
    problem = bm.ensure_browser_reachable()
    if problem:
        return None, problem
    try:
        outcome = bm._server().call(tool_name, arguments or {}, timeout=timeout)
    except Exception as exc:
        return None, f"error: browser automation unavailable: {type(exc).__name__}: {exc}"
    text = outcome.text or ""
    if outcome.is_error:
        return None, f"error: browser {tool_name} failed: {text[:800]}"
    return text, None


def _current_href() -> str | None:
    """location.href of whatever page the automation browser is pointed at."""
    text, err = _raw_mcp(
        "browser_evaluate", {"function": "() => ({href: location.href})"}, timeout=30.0
    )
    if err:
        return None
    val = _coerce_evaluate_result((text or "").strip())
    if isinstance(val, dict):
        href = val.get("href")
        return str(href) if href else None
    if isinstance(val, str) and val.startswith("http"):
        return val
    return None


def _claim_own_tab(*, force: bool = False) -> tuple[str | None, str | None]:
    """Select (or open) OUR Instagram tab. Returns (href, error)."""
    _tab_load_state()
    text, err = _raw_mcp("browser_tabs", {"action": "list"}, timeout=30.0)
    if err:
        return None, err
    ig_tabs = [
        t for t in _parse_tabs_text(text or "") if _TAB_MARKER in (t.get("url") or "")
    ]

    target: dict[str, Any] | None = None
    if not force and _own_tab_index is not None:
        for t in ig_tabs:
            if t["index"] == _own_tab_index:
                target = t
                break
    if target is None and _own_tab_url:
        for t in ig_tabs:
            if (t.get("url") or "").rstrip("/") == _own_tab_url.rstrip("/"):
                target = t
                break
    if target is None and ig_tabs:
        target = ig_tabs[-1]

    created = False
    if target is None:
        _new, nerr = _raw_mcp(
            "browser_tabs", {"action": "new", "url": _TAB_HOME_URL}, timeout=45.0
        )
        if nerr:
            return None, nerr
        created = True
        text2, err2 = _raw_mcp("browser_tabs", {"action": "list"}, timeout=30.0)
        if err2:
            return None, err2
        ig_tabs = [
            t
            for t in _parse_tabs_text(text2 or "")
            if _TAB_MARKER in (t.get("url") or "")
        ]
        if not ig_tabs:
            return None, "error: could not open an Instagram tab in the automation browser"
        target = ig_tabs[-1]

    if not created:
        _sel, serr = _raw_mcp(
            "browser_tabs", {"action": "select", "index": target["index"]}, timeout=30.0
        )
        if serr:
            return None, serr

    href = _current_href()
    if not href or _TAB_MARKER not in href:
        # The select did not stick (another job flipped it under us) — retry
        # once on a fresh list, then fail loudly instead of acting on a
        # stranger's tab.
        text3, err3 = _raw_mcp("browser_tabs", {"action": "list"}, timeout=30.0)
        if err3:
            return None, err3
        ig_tabs = [
            t
            for t in _parse_tabs_text(text3 or "")
            if _TAB_MARKER in (t.get("url") or "")
        ]
        if not ig_tabs:
            return None, "error: no Instagram tab available in the automation browser"
        retry = ig_tabs[-1]
        _sel2, serr2 = _raw_mcp(
            "browser_tabs", {"action": "select", "index": retry["index"]}, timeout=30.0
        )
        if serr2:
            return None, serr2
        href = _current_href()
        if not href or _TAB_MARKER not in href:
            return None, (
                "error: could not make our Instagram tab current in the automation "
                f"browser (current page is {href or 'unknown'})"
            )
        target = retry

    _tab_remember(target["index"], href)
    return href, None


def _assert_own_tab(*, purpose: str = "") -> str | None:
    """Guarantee the browser is on OUR Instagram tab before we act. None == ok.

    Returns an error string when ownership could not be established, so a
    caller never mistakes "browser state unknown" for "not signed in".
    """
    global _own_tab_url, _tab_asserted_at
    if not _tab_pinning_enabled():
        return None
    now = time.monotonic()
    if _tab_asserted_at and (now - _tab_asserted_at) < _tab_assert_ttl():
        return None
    href = _current_href()
    if href and _TAB_MARKER in href:
        if _own_tab_url != href:
            _tab_remember(_own_tab_index if _own_tab_index is not None else -1, href)
        _tab_asserted_at = time.monotonic()
        return None
    claimed, err = _claim_own_tab(force=True)
    if err:
        return err
    _tab_asserted_at = time.monotonic()
    _ = (claimed, purpose)
    return None


# ---------------------------------------------------------------------------
# Browser drive — Playwright MCP (same Chrome as browser_mcp)
# ---------------------------------------------------------------------------


def _browser_mod():
    from . import browser_mcp

    return browser_mcp


def _browser_call(
    tool_name: str,
    arguments: dict | None = None,
    *,
    timeout: float | None = None,
) -> tuple[str | None, str | None]:
    """Call a Playwright MCP tool. Returns (text, error)."""
    bm = _browser_mod()
    problem = bm.ensure_browser_reachable()
    if problem:
        return None, problem
    if tool_name in ("browser_navigate", "browser_evaluate"):
        # Own our tab BEFORE acting. Another scheduled job sharing this browser
        # must never make us navigate its tab, nor make our session check read
        # a stranger's page.
        guard_err = _assert_own_tab(purpose=tool_name)
        if guard_err:
            return None, guard_err
    try:
        outcome = bm._server().call(tool_name, arguments or {}, timeout=timeout)
    except Exception as exc:  # mcp_client.MCPServerError and friends
        return None, f"error: browser automation unavailable: {type(exc).__name__}: {exc}"
    text = outcome.text or ""
    if outcome.is_error:
        return None, f"error: browser {tool_name} failed: {text[:800]}"
    return text, None


def _browser_navigate(url: str) -> str | None:
    _, err = _browser_call("browser_navigate", {"url": url}, timeout=60.0)
    return err


def _browser_evaluate(function_src: str, *, timeout: float | None = 45.0) -> tuple[Any, str | None]:
    """Run in-page JS via browser_evaluate. Returns (parsed_value, error)."""
    text, err = _browser_call(
        "browser_evaluate",
        {"function": function_src},
        timeout=timeout,
    )
    if err:
        return None, err
    raw = (text or "").strip()
    # Playwright MCP wraps results; try to find a JSON payload.
    parsed = _coerce_evaluate_result(raw)
    return parsed, None


def _coerce_evaluate_result(raw: str) -> Any:
    """Best-effort unwrap of browser_evaluate text into a Python value.

    Playwright MCP returns markdown like::

        ### Result
        { ...json... }
        ### Ran Playwright code
        ```js
        ...
        ```

    We must NOT span braces across the whole blob (the JS fence also has
    braces) — take only the ### Result section first.
    """
    if not raw:
        return None

    candidates: list[str] = []

    # 1) Explicit ### Result section (stop at next ### heading)
    m = re.search(
        r"###\s*Result\s*\n(.*?)(?=\n###\s|\Z)",
        raw,
        re.S | re.I,
    )
    if m:
        section = m.group(1).strip()
        candidates.append(section)
        # unwrap a fenced block inside Result if present
        fence = re.search(r"```(?:json|js|javascript)?\s*\n(.*?)```", section, re.S)
        if fence:
            candidates.insert(0, fence.group(1).strip())

    # 2) Bare JSON / whole string
    candidates.append(raw.strip())

    # 3) First balanced {...} or [...] inside the Result section (or raw)
    search_in = candidates[0] if candidates else raw
    for opener, closer in (("{", "}"), ("[", "]")):
        start = search_in.find(opener)
        if start < 0:
            continue
        depth = 0
        in_str = False
        esc = False
        for i, ch in enumerate(search_in[start:], start):
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    candidates.insert(0, search_in[start : i + 1])
                    break

    for c in candidates:
        try:
            return json.loads(c)
        except (TypeError, ValueError):
            continue

    if (raw.startswith('"') and raw.endswith('"')) or (
        raw.startswith("'") and raw.endswith("'")
    ):
        try:
            return json.loads(raw.replace("'", '"') if raw.startswith("'") else raw)
        except ValueError:
            return raw.strip("\"'")
    if raw.strip() in ("true", "false", "null"):
        return json.loads(raw.strip())
    return raw


_READ_PAGE_JS = r"""() => {
  const meta = (sel, attr) => {
    const el = document.querySelector(sel);
    return el ? (el.getAttribute(attr) || el.getAttribute('content') || null) : null;
  };
  const ogTitle = meta('meta[property="og:title"]', 'content');
  const ogDesc = meta('meta[property="og:description"]', 'content');
  const ogImage = meta('meta[property="og:image"]', 'content');
  const ogUrl = meta('meta[property="og:url"]', 'content');
  const desc = meta('meta[name="description"]', 'content');
  const html = document.documentElement ? document.documentElement.outerHTML : '';
  const bodyText = (document.body && document.body.innerText) || '';
  const loginWall = /Log\s*in\s*to\s*Instagram|Sign\s*up\s*to\s*see\s*photos|Log\s*into\s*Instagram/i.test(bodyText)
    && !ogTitle;
  const rateLimited = /try\s*again\s*later|too\s*many\s*requests|rate\s*limit|Please wait a few minutes/i.test(bodyText);
  const isPrivate = /This account is private/i.test(bodyText);
  return {
    og_title: ogTitle,
    og_description: ogDesc,
    og_image: ogImage,
    og_url: ogUrl,
    description: desc,
    html,
    is_private: isPrivate,
    login_wall: loginWall,
    rate_limited: rateLimited,
    href: location.href,
  };
}"""


_HD_AVATAR_JS_TMPL = r"""() => {{
  const u = {username_json};
  const imgs = [...document.querySelectorAll('header img')];
  const i = imgs.find(x => (x.alt || '').includes(u + "'s profile picture"));
  if (i && i.src) {{
    return {{
      src: i.src,
      naturalWidth: i.naturalWidth || null,
      naturalHeight: i.naturalHeight || null,
    }};
  }}
  return null;
}}"""


_SUGGESTIONS_JS_TMPL = r"""() => {{
  const self = ({username_json} || '').toLowerCase();
  const candidates = [...document.querySelectorAll('div')].filter(d => {{
    const t = (d.textContent || '').replace(/\s+/g, '');
    return t === 'SuggestedforyouSeeall'
      || t.startsWith('Suggestedforyou')
      || /Peopleyoumayknow/i.test(t.replace(/\s+/g, ''));
  }});
  for (const h of candidates) {{
    let node = h;
    for (let i = 0; i < 6 && node; i++) {{
      const anchors = [...node.querySelectorAll('a[href^="/"]')];
      if (anchors.length >= 3) {{
        const out = [];
        const seen = new Set();
        for (const a of anchors) {{
          const href = a.getAttribute('href') || '';
          const m = href.match(/^\/([A-Za-z0-9._]+)\/?$/);
          if (!m) continue;
          const u = m[1];
          const low = u.toLowerCase();
          if (low === self) continue;
          if (['p','reel','reels','stories','explore','direct','accounts','about','tags'].includes(low)) continue;
          if (seen.has(low)) continue;
          seen.add(low);
          out.push(u);
        }}
        if (out.length) return out;
      }}
      node = node.parentElement;
    }}
  }}
  return [];
}}"""


_CLICK_FOLLOWERS_JS = r"""() => {
  const a = [...document.querySelectorAll('header a[role="link"]')]
    .find(el => /followers/i.test(el.textContent || ''));
  if (!a) return {ok: false, reason: 'no_followers_control'};
  a.click();
  return {ok: true};
}"""


_FOLLOWERS_LIST_JS_TMPL = r"""() => {{
  const self = ({username_json} || '').toLowerCase();
  const skip = new Set(['p','reel','reels','stories','explore','direct','accounts','about','tags', self]);
  const dialog = document.querySelector('div[role="dialog"]');
  const root = dialog || document;
  const anchors = [...root.querySelectorAll('a[href^="/"]')];
  const out = [];
  const seen = new Set();
  for (const a of anchors) {{
    const href = a.getAttribute('href') || '';
    const m = href.match(/^\/([A-Za-z0-9._]+)\/?$/);
    if (!m) continue;
    const u = m[1];
    const low = u.toLowerCase();
    if (skip.has(low) || seen.has(low)) continue;
    const txt = (a.textContent || '').trim();
    if (txt && /\s/.test(txt) && txt.length > 40) continue;
    if (dialog && !dialog.contains(a)) continue;
    seen.add(low);
    out.push(u);
    if (out.length >= 20) break;
  }}
  return {{ usernames: out, in_dialog: !!dialog }};
}}"""


_HOME_AUTHOR_JS = r"""() => {
  const articles = document.querySelectorAll('article');
  if (!articles.length) return {ok: false, reason: 'no_articles'};
  const art = articles[0];
  const post = art.querySelector('a[href^="/p/"], a[href^="/reel/"]');
  const postHref = post ? post.getAttribute('href') : null;
  const skip = new Set(['p','reel','reels','stories','explore','direct','accounts','about','tags']);
  for (const a of art.querySelectorAll('a[href^="/"]')) {
    const href = a.getAttribute('href') || '';
    const m = href.match(/^\/([A-Za-z0-9._]+)\/?$/);
    if (!m) continue;
    const u = m[1];
    if (skip.has(u.toLowerCase())) continue;
    return {ok: true, username: u, post_href: postHref};
  }
  return {ok: false, reason: 'no_author', post_href: postHref};
}"""


_LOGIN_INDICATOR_JS = r"""() => {
  const body = (document.body && document.body.innerText) || '';
  const href = location.href || '';
  // Logged-in chrome: Home / Search / Explore / Create / Messages / Profile icons
  const hasHome = !!document.querySelector('svg[aria-label="Home"], a[href="/"] svg[aria-label="Home"]')
    || !!document.querySelector('a[href="/"][role="link"]');
  const hasDirect = !!document.querySelector('a[href*="/direct/"]');
  const hasNewPost = !!document.querySelector('svg[aria-label="New post"], svg[aria-label="Create"]');
  const loginForm = /Log\s*in\s*to\s*Instagram|Phone number, username, or email/i.test(body)
    && !!document.querySelector('input[name="username"], input[name="email"]');
  const loggedIn = !loginForm && (hasHome || hasDirect || hasNewPost)
    && !/accounts\/login/i.test(href);
  return {
    logged_in: !!loggedIn,
    login_form: !!loginForm,
    href,
    has_home: !!hasHome,
    has_direct: !!hasDirect,
  };
}"""


def _wait_profile_ready(username: str, timeout_s: float = _PROFILE_READY_TIMEOUT_S) -> tuple[dict[str, Any] | None, str | None]:
    """Poll the live page until og:title appears or we hit a hard stop."""
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        data, err = _browser_evaluate(_READ_PAGE_JS)
        if err:
            return None, err
        if not isinstance(data, dict):
            time.sleep(0.5)
            continue
        last = data
        if data.get("login_wall"):
            return data, "login_wall"
        if data.get("rate_limited"):
            return data, "rate_limited"
        if data.get("og_title"):
            return data, None
        time.sleep(0.6)
    if last and not last.get("og_title"):
        return last, "not_found"
    return last, "timeout"


def _page_html_for_parser(page: dict[str, Any]) -> str:
    """Build HTML the existing parser can read from live page fields."""
    html = page.get("html") or ""
    if page.get("og_title") and 'property="og:title"' not in html and "property='og:title'" not in html:
        # Fall back to reconstructing meta tags if outerHTML was truncated.
        parts = ["<html><head>"]
        for prop, key in (
            ("og:title", "og_title"),
            ("og:description", "og_description"),
            ("og:image", "og_image"),
            ("og:url", "og_url"),
        ):
            val = page.get(key)
            if val:
                esc = html_lib.escape(str(val), quote=True)
                parts.append(f'<meta property="{prop}" content="{esc}" />')
        desc = page.get("description")
        if desc:
            esc = html_lib.escape(str(desc), quote=True)
            parts.append(f'<meta content="{esc}" name="description" />')
        # profile_id may still be in raw html
        mid = _PROFILE_ID_RE.search(html)
        if mid:
            parts.append(f'<script>"profile_id":"{mid.group(1)}"</script>')
        parts.append("</head></html>")
        return "\n".join(parts)
    return html


def _read_hd_avatar(username: str) -> tuple[str | None, dict[str, Any]]:
    js = _HD_AVATAR_JS_TMPL.format(username_json=json.dumps(username))
    data, err = _browser_evaluate(js)
    extras: dict[str, Any] = {}
    if err or not isinstance(data, dict):
        return None, extras
    src = data.get("src")
    if not src or not str(src).startswith("http"):
        return None, extras
    if _ANON_PIC_MARKER in str(src):
        return None, extras
    extras["naturalWidth"] = data.get("naturalWidth")
    extras["naturalHeight"] = data.get("naturalHeight")
    return str(src), extras


def _read_suggestions(username: str) -> list[str]:
    js = _SUGGESTIONS_JS_TMPL.format(username_json=json.dumps(username))
    data, err = _browser_evaluate(js)
    if err or not isinstance(data, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in data:
        u = _normalize_username(str(item))
        if not u:
            continue
        low = u.lower()
        if low in seen or low in _NON_PROFILE_SEGMENTS:
            continue
        seen.add(low)
        out.append(u)
    return out


def _click_followers_and_pick(username: str, exclude: set[str]) -> tuple[str | None, str | None]:
    """Open followers dialog and return the first other username, or (None, reason)."""
    clicked, err = _browser_evaluate(_CLICK_FOLLOWERS_JS)
    if err:
        return None, err
    if not isinstance(clicked, dict) or not clicked.get("ok"):
        return None, (clicked or {}).get("reason", "followers_click_failed") if isinstance(clicked, dict) else "followers_click_failed"

    deadline = time.monotonic() + _DIALOG_READY_TIMEOUT_S
    js = _FOLLOWERS_LIST_JS_TMPL.format(username_json=json.dumps(username))
    while time.monotonic() < deadline:
        data, err = _browser_evaluate(js)
        if err:
            return None, err
        names: list[Any] = []
        if isinstance(data, dict):
            names = list(data.get("usernames") or [])
        elif isinstance(data, list):
            names = data
        if names:
            for item in names:
                u = _normalize_username(str(item))
                if not u:
                    continue
                if u.lower() in exclude or u.lower() in _NON_PROFILE_SEGMENTS:
                    continue
                if u.lower() == username.lower():
                    continue
                return u, None
        time.sleep(0.5)
    return None, "followers_list_empty"


def _home_feed_author(exclude: set[str]) -> tuple[str | None, str | None]:
    err = _browser_navigate("https://www.instagram.com/")
    if err:
        return None, err
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        data, e2 = _browser_evaluate(_HOME_AUTHOR_JS)
        if e2:
            return None, e2
        if isinstance(data, dict) and data.get("ok") and data.get("username"):
            u = _normalize_username(str(data["username"]))
            if u and u.lower() not in exclude and u.lower() not in _NON_PROFILE_SEGMENTS:
                return u, None
        # Fallback: open first post and read og:url author
        if isinstance(data, dict) and data.get("post_href"):
            href = str(data["post_href"])
            if not href.startswith("http"):
                href = "https://www.instagram.com" + href
            nerr = _browser_navigate(href)
            if nerr:
                return None, nerr
            time.sleep(1.5)
            page, perr = _browser_evaluate(_READ_PAGE_JS)
            if perr:
                return None, perr
            if isinstance(page, dict):
                og = page.get("og_url") or ""
                m = _AUTHOR_FROM_OG_URL_RE.match(str(og))
                if m:
                    u = m.group(1)
                    if u.lower() not in exclude and u.lower() not in _NON_PROFILE_SEGMENTS:
                        return u, None
            return None, "post_author_not_found"
        time.sleep(0.7)
    return None, "home_feed_no_author"


def _session_status() -> str:
    """Browser reachable + signed in to Instagram (live page, not cookies)."""
    endpoint = _cdp_endpoint()
    bm = _browser_mod()
    if not bm.cdp_alive():
        problem = bm.ensure_browser_reachable(wait=8.0)
        if problem or not bm.cdp_alive():
            return (
                f"error: the automation browser is not reachable at {endpoint}; "
                f"start it (or the aanya browser) and retry"
                + (f" ({problem})" if problem else "")
            )

    err = _browser_navigate("https://www.instagram.com/")
    if err:
        return err if err.startswith("error:") else f"error: {err}"

    deadline = time.monotonic() + 15.0
    info: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        data, e2 = _browser_evaluate(_LOGIN_INDICATOR_JS)
        if e2:
            return e2 if e2.startswith("error:") else f"error: {e2}"
        if isinstance(data, dict):
            info = data
            # Settle once the SPA has decided
            if data.get("logged_in") or data.get("login_form"):
                break
        time.sleep(0.6)

    lines = [
        "Instagram session check",
        f"  cdp_endpoint: {endpoint}",
        "  browser reachable: True",
        "  mechanism: Playwright MCP (browser_navigate + browser_evaluate)",
    ]
    if not info:
        lines.append(
            "  status: browser is up but Instagram login state could not be "
            "determined — open the automation browser, sign in to Instagram, then retry"
        )
        return "\n".join(lines)

    lines.append(f"  logged_in_indicator: {bool(info.get('logged_in'))}")
    lines.append(f"  login_form_visible: {bool(info.get('login_form'))}")
    if info.get("logged_in"):
        lines.append("  status: ok (signed in to Instagram in the automation browser)")
    else:
        lines.append(
            "  status: browser is up but not signed in to Instagram — "
            "sign in once in that browser window, then retry"
        )
    return "\n".join(lines)


def _ensure_ig_session() -> str | None:
    """Quick gate before extract/walk. Returns error string or None."""
    status = _session_status()
    if status.startswith("error:"):
        return status
    if "status: ok" not in status:
        if "not reachable" in status:
            return status if status.startswith("error:") else f"error: {status}"
        return (
            "error: browser is up but not signed in to Instagram — "
            "sign in once in that browser window, then retry"
        )
    return None


# ---------------------------------------------------------------------------
# Picture bytes — CDN download only (not Instagram HTML)
# ---------------------------------------------------------------------------


def _image_dims(data: bytes) -> tuple[int | None, int | None]:
    try:
        from PIL import Image
        import io

        with Image.open(io.BytesIO(data)) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None, None


def _sniff_mime(data: bytes, content_type: str | None = None) -> tuple[str, str]:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in _MIME_EXT:
        return ct if ct != "image/jpg" else "image/jpeg", _MIME_EXT[ct]
    return "image/jpeg", "jpg"


def _download_image(url: str) -> tuple[bytes | None, str | None, str | None]:
    """Download image bytes from a public CDN URL (no cookies)."""
    try:
        import requests

        resp = requests.get(url, headers={"User-Agent": _UA}, timeout=30)
        if resp.status_code != 200 or not resp.content:
            return None, None, f"image download HTTP {resp.status_code}"
        mime, _ext = _sniff_mime(resp.content, resp.headers.get("Content-Type"))
        return resp.content, mime, None
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"


def _resolve_picture(
    profile: dict[str, Any],
    *,
    username: str,
    hd_image: bool,
) -> dict[str, Any]:
    """Populate image fields on profile. Never fails the whole extract."""
    notes: list[str] = []
    data: bytes | None = None
    mime: str | None = None
    resolution = "none"
    hd_url = None

    if hd_image:
        hd_url, extras = _read_hd_avatar(username)
        if extras.get("naturalWidth"):
            notes.append(f"header avatar naturalWidth={extras['naturalWidth']}")
        if hd_url:
            data, mime, dl_err = _download_image(hd_url)
            if data:
                resolution = "hd"
                profile["profile_pic_url_hd"] = hd_url
            else:
                notes.append(f"hd download failed: {dl_err}")
        else:
            notes.append("hd avatar not found (or default silhouette)")

    if data is None:
        thumb = profile.get("profile_pic_url")
        if thumb:
            data, mime, dl_err = _download_image(thumb)
            if data:
                resolution = "thumbnail"
                notes.append("using og:image thumbnail (100x100)")
            else:
                notes.append(f"thumbnail download failed: {dl_err}")

    if data is None:
        profile["has_image"] = False
        profile["image_resolution"] = "none"
        profile["_image_notes"] = notes
        return profile

    mime, ext = _sniff_mime(data, mime)
    width, height = _image_dims(data)
    sha = hashlib.sha256(data).hexdigest()
    key = f"images/{sha[:2]}/{sha[2:4]}/{sha}.{ext}"

    profile["has_image"] = True
    profile["image_resolution"] = resolution
    profile["image_sha256"] = sha
    profile["image_bytes"] = len(data)
    profile["image_width"] = width
    profile["image_height"] = height
    profile["image_mime"] = mime
    profile["s3_bucket"] = _bucket()
    profile["s3_key"] = key
    profile["_image_data"] = data
    profile["_image_notes"] = notes
    return profile


# ---------------------------------------------------------------------------
# S3
# ---------------------------------------------------------------------------


def _s3_client():
    import boto3

    ak = os.environ.get("AWS_PERSONAL_ACCESS_KEY_ID")
    sk = os.environ.get("AWS_PERSONAL_SECRET_ACCESS_KEY")
    if not (ak and sk):
        raise RuntimeError(
            "AWS_PERSONAL_ACCESS_KEY_ID / AWS_PERSONAL_SECRET_ACCESS_KEY not set"
        )
    session = boto3.Session(
        aws_access_key_id=ak,
        aws_secret_access_key=sk,
        region_name=_AWS_REGION,
    )
    return session.client("s3", region_name=_AWS_REGION)


def _upload_image(profile: dict[str, Any]) -> str | None:
    """Upload profile["_image_data"] to S3 and CONFIRM the object is there.

    Returns an error string, or None on success. Missing bytes with a claimed
    ``s3_key`` is an error (never silently skip) — that used to let Postgres
    rows point at objects that were never uploaded. After the put we HEAD the
    object again and compare byte size, so "uploaded" is a verified fact, not
    an assumption about a call that returned without raising.
    """
    data = profile.pop("_image_data", None)
    key = profile.get("s3_key")
    if not data:
        if key:
            return f"S3 upload skipped: image bytes missing for key {key}"
        return None
    bucket = profile.get("s3_bucket") or _bucket()
    mime = profile.get("image_mime") or "image/jpeg"
    try:
        client = _s3_client()
        already = False
        try:
            head = client.head_object(Bucket=bucket, Key=key)
            already = int(head.get("ContentLength") or 0) == len(data)
        except Exception:
            already = False
        if not already:
            client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=mime)
        head = client.head_object(Bucket=bucket, Key=key)
        size = int(head.get("ContentLength") or 0)
        if size != len(data):
            return f"S3 verify failed: {key} holds {size} bytes, expected {len(data)}"
        profile["s3_verified_bytes"] = size
        return None
    except Exception as exc:
        return f"S3 upload failed: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Postgres via SSM
# ---------------------------------------------------------------------------


def _boto_session():
    import boto3

    ak = os.environ.get("AWS_PERSONAL_ACCESS_KEY_ID")
    sk = os.environ.get("AWS_PERSONAL_SECRET_ACCESS_KEY")
    if not (ak and sk):
        raise RuntimeError(
            "AWS_PERSONAL_ACCESS_KEY_ID / AWS_PERSONAL_SECRET_ACCESS_KEY not set"
        )
    return boto3.Session(
        aws_access_key_id=ak,
        aws_secret_access_key=sk,
        region_name=_AWS_REGION,
    )


def _discover_instance_id() -> str:
    global _INSTANCE_ID_CACHE
    override = (os.environ.get("AANYA_SERVER_INSTANCE_ID") or "").strip()
    if override:
        _INSTANCE_ID_CACHE = override
        return override
    if _INSTANCE_ID_CACHE:
        return _INSTANCE_ID_CACHE
    session = _boto_session()
    ec2 = session.client("ec2", region_name=_AWS_REGION)
    resp = ec2.describe_instances(
        Filters=[
            {"Name": "tag:Name", "Values": ["aanya-server"]},
            {"Name": "instance-state-name", "Values": ["running"]},
        ]
    )
    ids = [
        i["InstanceId"]
        for r in resp.get("Reservations", [])
        for i in r.get("Instances", [])
    ]
    if not ids:
        raise RuntimeError("no running EC2 instance tagged Name=aanya-server")
    _INSTANCE_ID_CACHE = ids[0]
    return _INSTANCE_ID_CACHE


def _ssm_run_shell(commands: list[str], *, timeout: int = 120) -> dict[str, Any]:
    session = _boto_session()
    ssm = session.client("ssm", region_name=_AWS_REGION)
    instance_id = _discover_instance_id()
    sent = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={
            "commands": commands,
            "executionTimeout": [str(max(30, min(timeout, 120)))],
        },
        TimeoutSeconds=max(60, min(timeout, 120)),
    )
    command_id = sent["Command"]["CommandId"]
    deadline = time.monotonic() + timeout
    status, output, error = "Pending", "", ""
    while time.monotonic() < deadline:
        time.sleep(1.5)
        try:
            inv = ssm.get_command_invocation(
                CommandId=command_id, InstanceId=instance_id
            )
        except Exception:
            continue
        status = inv.get("Status") or "Pending"
        if status in ("Success", "Failed", "Cancelled", "TimedOut"):
            output = inv.get("StandardOutputContent") or ""
            error = inv.get("StandardErrorContent") or ""
            break
    return {
        "status": status,
        "stdout": output,
        "stderr": error,
        "instance_id": instance_id,
        "command_id": command_id,
    }


def _ssm_exec_sql(sql: str, *, on_error_stop: bool = True) -> dict[str, Any]:
    b64 = base64.b64encode(sql.encode("utf-8")).decode("ascii")
    flag = "-v ON_ERROR_STOP=1" if on_error_stop else "-v ON_ERROR_STOP=0"
    cmd = f"echo {b64} | base64 -d | sudo -u postgres psql -X {flag} -d agent"
    return _ssm_run_shell([cmd], timeout=120)


def _ssm_query_json(inner_sql: str) -> Any:
    wrapped = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text "
        f"FROM ({inner_sql}) t;"
    )
    b64 = base64.b64encode(wrapped.encode("utf-8")).decode("ascii")
    cmd = f"echo {b64} | base64 -d | sudo -u postgres psql -X -d agent -t -A"
    result = _ssm_run_shell([cmd], timeout=120)
    if result["status"] != "Success":
        raise RuntimeError(
            f"SSM query {result['status']}: {(result['stderr'] or result['stdout'])[:500]}"
        )
    text = (result["stdout"] or "").strip()
    if not text:
        return []
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return json.loads(lines[-1] if lines else "[]")


def _sql_str(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return str(int(val) if isinstance(val, float) and val == int(val) else val)
    s = str(val)
    return "$aanya$" + s + "$aanya$"


def _ensure_schema_sql() -> str:
    return """
CREATE SCHEMA IF NOT EXISTS image_harvest;

CREATE TABLE IF NOT EXISTS image_harvest.instagram_profiles (
  username text PRIMARY KEY,
  user_id bigint,
  full_name text,
  biography text,
  followers_count bigint,
  following_count bigint,
  posts_count bigint,
  is_private boolean,
  is_verified boolean,
  is_business boolean,
  category_name text,
  external_url text,
  profile_pic_url text,
  profile_pic_url_hd text,
  has_image boolean NOT NULL DEFAULT false,
  image_sha256 character(64) REFERENCES image_harvest.images(sha256),
  image_bytes bigint,
  image_width integer,
  image_height integer,
  image_resolution text,
  canonical_url text,
  raw_context jsonb,
  source text NOT NULL DEFAULT 'instagram_profile',
  extracted_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
"""


def _profile_upsert_sql(profiles: list[dict[str, Any]]) -> str:
    parts = [_ensure_schema_sql()]
    for p in profiles:
        sha = p.get("image_sha256")
        if sha and p.get("has_image"):
            parts.append(
                "INSERT INTO image_harvest.images "
                "(sha256, mime, bytes, width, height, s3_bucket, s3_key) VALUES ("
                f"{_sql_str(sha)}, "
                f"{_sql_str(p.get('image_mime') or 'image/jpeg')}, "
                f"{int(p.get('image_bytes') or 0)}, "
                f"{_sql_str(p.get('image_width'))}, "
                f"{_sql_str(p.get('image_height'))}, "
                f"{_sql_str(p.get('s3_bucket') or _bucket())}, "
                f"{_sql_str(p.get('s3_key'))}"
                ") ON CONFLICT (sha256) DO UPDATE SET last_seen_at = now();\n"
            )

        raw = {
            k: v
            for k, v in p.items()
            if not k.startswith("_") and k not in ("s3_bucket", "s3_key", "image_mime")
        }
        raw_json = json.dumps(raw, ensure_ascii=False, default=str)
        parts.append(
            "INSERT INTO image_harvest.instagram_profiles ("
            "username, user_id, full_name, biography, followers_count, following_count, "
            "posts_count, is_private, is_verified, is_business, category_name, external_url, "
            "profile_pic_url, profile_pic_url_hd, has_image, image_sha256, image_bytes, "
            "image_width, image_height, image_resolution, canonical_url, raw_context, "
            "source, extracted_at, updated_at"
            ") VALUES ("
            f"{_sql_str(p.get('username'))}, "
            f"{_sql_str(p.get('user_id'))}, "
            f"{_sql_str(p.get('full_name'))}, "
            f"{_sql_str(p.get('biography') if p.get('biography') is not None else '')}, "
            f"{_sql_str(p.get('followers_count'))}, "
            f"{_sql_str(p.get('following_count'))}, "
            f"{_sql_str(p.get('posts_count'))}, "
            f"{_sql_str(p.get('is_private'))}, "
            f"{_sql_str(p.get('is_verified'))}, "
            f"{_sql_str(p.get('is_business'))}, "
            f"{_sql_str(p.get('category_name'))}, "
            f"{_sql_str(p.get('external_url'))}, "
            f"{_sql_str(p.get('profile_pic_url'))}, "
            f"{_sql_str(p.get('profile_pic_url_hd'))}, "
            f"{'TRUE' if p.get('has_image') else 'FALSE'}, "
            f"{_sql_str(sha if p.get('has_image') else None)}, "
            f"{_sql_str(p.get('image_bytes') if p.get('has_image') else None)}, "
            f"{_sql_str(p.get('image_width') if p.get('has_image') else None)}, "
            f"{_sql_str(p.get('image_height') if p.get('has_image') else None)}, "
            f"{_sql_str(p.get('image_resolution') or 'none')}, "
            f"{_sql_str(p.get('canonical_url'))}, "
            f"$aanya_json${raw_json}$aanya_json$::jsonb, "
            "'instagram_profile', now(), now()"
            ") ON CONFLICT (username) DO UPDATE SET "
            "user_id = EXCLUDED.user_id, "
            "full_name = EXCLUDED.full_name, "
            "biography = EXCLUDED.biography, "
            "followers_count = EXCLUDED.followers_count, "
            "following_count = EXCLUDED.following_count, "
            "posts_count = EXCLUDED.posts_count, "
            "is_private = EXCLUDED.is_private, "
            "is_verified = EXCLUDED.is_verified, "
            "is_business = EXCLUDED.is_business, "
            "category_name = EXCLUDED.category_name, "
            "external_url = EXCLUDED.external_url, "
            "profile_pic_url = EXCLUDED.profile_pic_url, "
            "profile_pic_url_hd = EXCLUDED.profile_pic_url_hd, "
            "has_image = EXCLUDED.has_image, "
            "image_sha256 = EXCLUDED.image_sha256, "
            "image_bytes = EXCLUDED.image_bytes, "
            "image_width = EXCLUDED.image_width, "
            "image_height = EXCLUDED.image_height, "
            "image_resolution = EXCLUDED.image_resolution, "
            "canonical_url = EXCLUDED.canonical_url, "
            "raw_context = EXCLUDED.raw_context, "
            "updated_at = now();\n"
        )
    return "\n".join(parts)


def _pages_occurrences_sql(profiles: list[dict[str, Any]]) -> str:
    usernames = [p.get("username") for p in profiles if p.get("username")]
    seeds_lit = "ARRAY[" + ",".join(_sql_str(u) for u in usernames) + "]::text[]"
    stmts: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS image_harvest;",
        "DO $body$",
        "DECLARE rid bigint; pid bigint;",
        "BEGIN",
        "  SELECT id INTO rid FROM image_harvest.runs",
        "  WHERE label = 'instagram_profiles' AND scope = 'profile'",
        "  ORDER BY id DESC LIMIT 1;",
        "  IF rid IS NULL THEN",
        "    INSERT INTO image_harvest.runs (label, status, seeds, scope)",
        f"    VALUES ('instagram_profiles', 'running', {seeds_lit}, 'profile')",
        "    RETURNING id INTO rid;",
        "  END IF;",
    ]
    for p in profiles:
        url = p.get("canonical_url") or f"https://www.instagram.com/{p.get('username')}/"
        host = "www.instagram.com"
        title = p.get("full_name") or p.get("username") or ""
        sha = p.get("image_sha256") if p.get("has_image") else None
        img_url = p.get("profile_pic_url_hd") or p.get("profile_pic_url") or ""
        alt = f"{p.get('username') or ''}'s profile picture"
        stmts.append(
            "  INSERT INTO image_harvest.pages (url, host, title, last_status, last_crawled_at)"
            f"  VALUES ({_sql_str(url)}, {_sql_str(host)}, {_sql_str(title)}, 200, now())"
            "  ON CONFLICT (url) DO UPDATE SET title = EXCLUDED.title,"
            "  last_status = 200, last_crawled_at = now()"
            "  RETURNING id INTO pid;"
        )
        if sha and img_url:
            stmts.append(
                "  INSERT INTO image_harvest.occurrences"
                "  (image_sha256, page_id, run_id, source_kind, position, image_url,"
                "   final_image_url, alt, page_title, is_rendered, http_status, captured_at)"
                f"  VALUES ({_sql_str(sha)}, pid, rid, 'instagram_profile', 0,"
                f"  {_sql_str(img_url)}, {_sql_str(img_url)},"
                f"  {_sql_str(alt)}, {_sql_str(title)}, false, 200, now());"
            )
    stmts.append(
        "EXCEPTION WHEN OTHERS THEN"
        "  RAISE NOTICE 'instagram_profiles corpus: %', SQLERRM;"
        "END;"
        "$body$;"
    )
    return "\n".join(stmts)


def _verify_stored(profiles: list[dict[str, Any]]) -> str | None:
    """Read the rows back after a write. None == every row is really there.

    A profile is never reported as stored on the strength of the write call
    alone: the row is SELECTed again and its sha256/byte count compared with
    what we intended to write.
    """
    names = [p.get("username") for p in profiles if p.get("username")]
    if not names:
        return None
    where = ", ".join(f"lower({_sql_str(n)})" for n in names)
    try:
        rows = _ssm_query_json(
            "SELECT username, has_image, image_sha256, image_bytes "
            "FROM image_harvest.instagram_profiles "
            f"WHERE lower(username) IN ({where})"
        )
    except Exception as exc:
        msg = f"store verify FAILED ({type(exc).__name__}: {exc}) — rows unconfirmed"
        for p in profiles:
            if not p.get("store_error"):
                p["store_error"] = msg
        return msg

    got = {str(r.get("username") or "").lower(): r for r in (rows or [])}
    problems: list[str] = []
    for p in profiles:
        uname = str(p.get("username") or "")
        row = got.get(uname.lower())
        if row is None:
            problems.append(f"@{uname}: no row after write")
            p["store_error"] = "row missing after DB write"
            continue
        if p.get("has_image"):
            want_sha = (p.get("image_sha256") or "").strip().lower()
            have_sha = str(row.get("image_sha256") or "").strip().lower()
            want_bytes = int(p.get("image_bytes") or 0)
            have_bytes = int(row.get("image_bytes") or 0)
            if want_sha and have_sha != want_sha:
                problems.append(f"@{uname}: image_sha256 mismatch after write")
                p["store_error"] = "image_sha256 mismatch after write"
            elif have_bytes != want_bytes:
                problems.append(
                    f"@{uname}: image_bytes {have_bytes} != {want_bytes} after write"
                )
                p["store_error"] = f"image_bytes {have_bytes} != {want_bytes}"
            elif int(p.get("s3_verified_bytes") or 0) != want_bytes:
                problems.append(
                    f"@{uname}: S3 object not verified ({p.get('s3_key')})"
                )
                p["store_error"] = "S3 object not verified after upload"
    if problems:
        return "store verify: " + "; ".join(problems)
    return None


def _store_profiles(
    profiles: list[dict[str, Any]],
    *,
    verify: bool = False,
) -> tuple[str | None, str | None]:
    """Upload images then upsert Postgres rows.

    A profile whose S3 upload fails is NOT written to Postgres (avoids dangling
    ``s3_key`` rows). Failures are returned as a clear per-profile error string
    so callers surface them in tool output instead of silently claiming success.

    ``verify=True`` additionally reads every row back (``_verify_stored``) and
    refuses to let a missing/mismatched row count as stored — the tool's own
    call paths pass ``verify=True``.
    """
    if not profiles:
        return None, None

    ok: list[dict[str, Any]] = []
    upload_failures: list[str] = []
    for p in profiles:
        err = _upload_image(p)
        if err:
            uname = p.get("username") or "?"
            msg = f"@{uname}: {err}"
            upload_failures.append(msg)
            p["store_error"] = err
            continue
        ok.append(p)

    if not ok:
        return (
            f"{len(upload_failures)} profile(s) not stored (S3 upload failed): "
            + "; ".join(upload_failures),
            None,
        )

    core_sql = _profile_upsert_sql(ok)
    result = _ssm_exec_sql(core_sql, on_error_stop=True)
    if result["status"] != "Success":
        return (
            f"DB write failed ({result['status']}): "
            f"{(result['stderr'] or result['stdout'])[:800]}",
            None,
        )

    warning = None
    try:
        corpus_sql = _pages_occurrences_sql(ok)
        corp = _ssm_exec_sql(corpus_sql, on_error_stop=False)
        if corp["status"] not in ("Success",):
            warning = (
                f"corpus pages/occurrences write warning ({corp['status']}): "
                f"{(corp['stderr'] or corp['stdout'])[:300]}"
            )
    except Exception as exc:
        warning = f"corpus pages/occurrences write warning: {type(exc).__name__}: {exc}"

    problems: list[str] = []
    if upload_failures:
        problems.append(
            f"{len(upload_failures)} of {len(profiles)} profile(s) not stored "
            f"(S3 upload failed); {len(ok)} written. Failures: "
            + "; ".join(upload_failures)
        )
    if verify:
        verify_err = _verify_stored(ok)
        if verify_err:
            problems.append(verify_err)
    return (" | ".join(problems) if problems else None), warning


# ---------------------------------------------------------------------------
# formatting
# ---------------------------------------------------------------------------


def _format_profile(p: dict[str, Any], *, header: str | None = None) -> str:
    lines = [header] if header else []
    lines.extend(
        [
            f"username: {p.get('username')}",
            f"full_name: {p.get('full_name')}",
            f"user_id: {p.get('user_id')}",
            f"followers_count: {p.get('followers_count')}",
            f"following_count: {p.get('following_count')}",
            f"posts_count: {p.get('posts_count')}",
            f"biography: {p.get('biography')!r}",
            f"canonical_url: {p.get('canonical_url')}",
            f"has_image: {p.get('has_image')}",
            f"image_resolution: {p.get('image_resolution')}",
            f"image_sha256: {p.get('image_sha256')}",
            f"image_bytes: {p.get('image_bytes')}",
            f"image_width: {p.get('image_width')}",
            f"image_height: {p.get('image_height')}",
            f"s3_bucket: {p.get('s3_bucket')}",
            f"s3_key: {p.get('s3_key')}",
            f"is_private: {p.get('is_private')}",
            f"is_verified: {p.get('is_verified')}",
            f"is_business: {p.get('is_business')}",
            f"category_name: {p.get('category_name')}",
            f"external_url: {p.get('external_url')}",
        ]
    )
    notes = p.get("_image_notes") or []
    if notes:
        lines.append("notes: " + "; ".join(notes))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# extract pipeline (browser-driven)
# ---------------------------------------------------------------------------


def _extract_one(
    username: str,
    *,
    hd_image: bool = True,
    store: bool = True,
    skip_session_check: bool = False,
    keep_image_data: bool = False,
) -> dict[str, Any]:
    """Navigate to a profile in the live browser, read + optionally store.

    ``keep_image_data=True`` retains ``_image_data`` when ``store=False`` so a
    caller (e.g. ``extract_many``) can batch-upload later via ``_store_profiles``.
    Parse-only callers leave it False so raw bytes never leak into tool output.
    """
    u = _normalize_username(username)
    if not u:
        return {"error": "invalid_username", "message": "error: username is required"}

    if not skip_session_check:
        sess_err = _ensure_ig_session()
        if sess_err:
            return {"error": "no_session", "message": sess_err, "username": u}

    nav_err = _browser_navigate(f"https://www.instagram.com/{u}/")
    if nav_err:
        return {"error": "navigate", "message": nav_err, "username": u}

    page, ready_err = _wait_profile_ready(u)
    if ready_err == "login_wall":
        return {
            "error": "login_wall",
            "message": (
                "error: Instagram login wall — sign in once in the automation "
                "browser window, then retry"
            ),
            "username": u,
        }
    if ready_err == "rate_limited":
        return {
            "error": "rate_limited",
            "message": (
                f"error: Instagram rate-limited while loading @{u} — stopping cleanly"
            ),
            "username": u,
        }
    if ready_err in ("not_found", "timeout") or not page:
        return {
            "error": "not_found",
            "message": (
                f"error: not found for @{u} (no og:title on rendered page). "
                "If this profile should exist, the session may be stale — "
                "sign in again in the automation browser and retry."
            ),
            "username": u,
        }
    if ready_err and ready_err not in (None,):
        # unexpected
        if page is None:
            return {
                "error": "browser",
                "message": f"error: profile load failed for @{u}: {ready_err}",
                "username": u,
            }

    html = _page_html_for_parser(page)
    parsed = _parse_profile_html(html, expected_username=u)
    if parsed.get("error") == "not_found":
        return {
            "error": "not_found",
            "message": (
                f"error: not found for @{u} (no og:title on rendered page). "
                "If this profile should exist, the session may be stale — "
                "sign in again in the automation browser and retry."
            ),
            "username": u,
        }

    if page.get("is_private") is not None:
        parsed["is_private"] = bool(page["is_private"])

    # Suggestions available on this profile (for walk mode callers)
    parsed["_suggestions"] = _read_suggestions(u)

    profile = _resolve_picture(parsed, username=u, hd_image=hd_image)

    if store:
        err, warn = _store_profiles([profile], verify=True)
        if err:
            profile["store_error"] = err
        if warn:
            profile["store_warning"] = warn
    elif not keep_image_data:
        profile.pop("_image_data", None)

    return profile


def _pick_next_hop(
    current: str,
    profile: dict[str, Any],
    visited: set[str],
) -> tuple[str | None, str, str | None]:
    """Choose next username. Returns (next_username, hop_kind, skip_reason).

    hop_kind: suggestions | followers | home_feed | none
    """
    exclude = set(visited) | {current.lower()}

    suggestions = profile.get("_suggestions") or []
    for s in suggestions:
        if s.lower() not in exclude and s.lower() not in _NON_PROFILE_SEGMENTS:
            return s, "suggestions", None

    is_private = profile.get("is_private")
    if is_private is not True:
        # Treat unknown/public as try-followers
        nxt, reason = _click_followers_and_pick(current, exclude)
        if nxt:
            return nxt, "followers", None
        # If private detection missed but followers blocked, fall through
        if reason and "empty" not in (reason or ""):
            pass

    nxt, reason = _home_feed_author(exclude)
    if nxt:
        return nxt, "home_feed", None
    return None, "none", reason or "no_onward_link"


def _read_usernames_file(path: str) -> list[str]:
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"no such file: {path}")
    out: list[str] = []
    for line in p.read_text(errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        out.append(_normalize_username(s))
    return [u for u in out if u]


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------


def _act_extract(
    username: str = "",
    hd_image: Any = True,
    store: Any = True,
) -> str:
    u = _normalize_username(username)
    if not u:
        return "error: extract requires username"
    result = _extract_one(
        u,
        hd_image=_parse_bool(hd_image, True),
        store=_parse_bool(store, True),
    )
    if result.get("error") and result.get("message"):
        return str(result["message"])
    header = f"Instagram profile @{result.get('username')} extracted"
    if not _parse_bool(store, True):
        header += " (not stored)"
    elif result.get("store_error"):
        header += f" — STORE ERROR: {result['store_error']}"
    elif result.get("store_warning"):
        header += f" — warning: {result['store_warning']}"
    else:
        header += " and stored"
    return _format_profile(result, header=header)


def _act_extract_many(
    usernames: Any = None,
    file_path: str = "",
    hd_image: Any = True,
    pacing_seconds: Any = 3,
    limit: Any = 25,
    store: Any = True,
    batch_size: Any = None,
    cancel_event: Any = None,
) -> str:
    names: list[str] = []
    if file_path:
        try:
            names.extend(_read_usernames_file(file_path))
        except Exception as exc:
            return f"error: could not read file_path: {exc}"
    if usernames is not None and usernames != "":
        if isinstance(usernames, str):
            parts = re.split(r"[\s,]+", usernames.strip())
            names.extend(_normalize_username(p) for p in parts if p.strip())
        elif isinstance(usernames, list):
            for item in usernames:
                if isinstance(item, str):
                    names.append(_normalize_username(item))
                else:
                    names.append(_normalize_username(str(item)))
    names = [n for n in names if n]
    seen: set[str] = set()
    uniq: list[str] = []
    for n in names:
        key = n.lower()
        if key not in seen:
            seen.add(key)
            uniq.append(n)
    names = uniq

    if not names:
        return "error: extract_many requires usernames (list) or file_path"

    try:
        lim = int(limit) if limit not in (None, "") else 25
    except (TypeError, ValueError):
        lim = 25
    lim = max(1, min(lim, 100))
    names = names[:lim]

    try:
        pace = float(pacing_seconds) if pacing_seconds not in (None, "") else 3.0
    except (TypeError, ValueError):
        pace = 3.0
    pace = max(0.0, pace)

    do_store = _parse_bool(store, True)
    do_hd = _parse_bool(hd_image, True)
    batch = _batch_size(batch_size)

    sess_err = _ensure_ig_session()
    if sess_err:
        return sess_err

    successes: list[dict[str, Any]] = []
    failures: list[str] = []
    store_errors: list[str] = []
    store_warn: str | None = None
    buffer: list[dict[str, Any]] = []
    flushes = 0

    def flush() -> None:
        nonlocal flushes, store_warn
        if not buffer:
            return
        err, warn = _store_profiles(buffer, verify=True)
        flushes += 1
        if err:
            store_errors.append(err)
        if warn:
            store_warn = warn
        buffer.clear()

    for i, name in enumerate(names):
        if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
            flush()
            return "(cancelled)"
        result = _extract_one(
            name,
            hd_image=do_hd,
            store=False,
            keep_image_data=do_store,
            skip_session_check=True,
        )
        if result.get("error"):
            failures.append(f"@{name}: {result.get('message') or result.get('error')}")
            if result.get("error") in ("login_wall", "rate_limited"):
                failures.append("(stopped early — login wall / rate limit)")
                break
        else:
            successes.append(result)
            if do_store:
                buffer.append(result)
                if len(buffer) >= batch:
                    flush()
        if i < len(names) - 1 and pace > 0:
            if _pace_sleep(pace, cancel_event):
                flush()
                return "(cancelled)"

    if do_store:
        flush()  # trailing partial batch
    # Never leak raw image bytes into tool text output
    for p in successes:
        p.pop("_image_data", None)

    stored_ok = sum(1 for p in successes if do_store and not p.get("store_error"))
    lines = [
        f"extract_many: {len(successes)} ok, {len(failures)} failed "
        f"(of {len(names)} requested, limit={lim}, batch_size={batch}, flushes={flushes})",
    ]
    for e in store_errors:
        lines.append(f"STORE ERROR: {e}")
    if do_store and successes and not store_errors:
        lines.append(
            f"stored: yes (batched S3 + SSM write, verified, {stored_ok} profile(s))"
        )
    elif do_store and successes and store_errors and stored_ok:
        lines.append(
            f"stored: partial ({stored_ok} of {len(successes)} profile(s) verified)"
        )
    elif not do_store:
        lines.append("stored: no")
    if store_warn:
        lines.append(f"warning: {store_warn}")

    for p in successes:
        lines.append("")
        header = f"--- @{p.get('username')} ---"
        if p.get("store_error"):
            header += f" — STORE ERROR: {p['store_error']}"
        lines.append(_format_profile(p, header=header))
    if failures:
        lines.append("")
        lines.append("failures:")
        lines.extend(f"  {f}" for f in failures)
    return "\n".join(lines)


def _parse_walk_count(raw: Any) -> int | None:
    """None means UNBOUNDED. Accepts 5 / "5" / "" / None / 0 / "unlimited"."""
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if s in ("", "0", "unlimited", "inf", "infinite", "none", "all", "forever"):
        return None
    try:
        n = int(float(s))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _flush_buffer(buffer: list[dict[str, Any]], *, verify: bool = True) -> str | None:
    """Store one batch: picture bytes to S3, metadata to Postgres, read back.

    Returns a loud per-profile failure report, or None when every profile in the
    batch is confirmed present in BOTH S3 and Postgres. Callers must surface it.
    """
    if not buffer:
        return None
    err, _warn = _store_profiles(buffer, verify=verify)
    for p in buffer:
        p.pop("_image_data", None)
    return err


def _act_walk(
    start_username: str = "",
    count: Any = 5,
    pacing_seconds: Any = 4,
    hd_image: Any = True,
    store: Any = True,
    batch_size: Any = None,
    cancel_event: Any = None,
) -> str:
    """Chain-walk profile → profile through the live rendered page.

    ``count`` of None/0/"unlimited" means NO cap: keep hopping until cancelled
    or the chain dead-ends. Writes are buffered and flushed every ``batch_size``
    profiles and once more on the way out, so a long walk is not one S3 +
    Postgres round trip per profile.
    """
    start = _normalize_username(start_username)
    if not start:
        return "error: walk requires start_username"

    n = _parse_walk_count(count)

    try:
        pace = float(pacing_seconds) if pacing_seconds not in (None, "") else 4.0
    except (TypeError, ValueError):
        pace = 4.0
    pace = max(0.0, pace)

    do_store = _parse_bool(store, True)
    do_hd = _parse_bool(hd_image, True)
    batch = _batch_size(batch_size)

    sess_err = _ensure_ig_session()
    if sess_err:
        return sess_err

    visited: set[str] = set()
    trail: list[dict[str, Any]] = []
    skipped: list[str] = []
    current = start
    hop_used = "start"
    stop_reason = None
    buffer: list[dict[str, Any]] = []
    store_errors: list[str] = []
    flushes = 0

    def flush() -> None:
        nonlocal flushes
        if not buffer:
            return
        err = _flush_buffer(buffer, verify=True)
        flushes += 1
        if err:
            store_errors.append(err)
        by_name = {str(p.get("username") or "").lower(): p for p in buffer}
        for e in trail:
            p = by_name.get(str(e.get("username") or "").lower())
            if p is None:
                continue
            if p.get("store_error"):
                e["store_error"] = p["store_error"]
                e["stored"] = False
            elif e.get("ok"):
                e["stored"] = True
        buffer.clear()

    step = 0
    while True:
        if n is not None and step >= n:
            stop_reason = "count_reached"
            break
        if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
            flush()
            return "(cancelled)"
        if current.lower() in visited:
            skipped.append(f"@{current}: already visited (dedup)")
            stop_reason = "dedup_exhausted"
            break
        visited.add(current.lower())
        step += 1

        result = _extract_one(
            current,
            hd_image=do_hd,
            store=False,
            keep_image_data=do_store,
            skip_session_check=True,
        )

        entry: dict[str, Any] = {
            "step": step,
            "username": current,
            "hop": hop_used,
            "ok": "error" not in result,
        }
        if result.get("error"):
            entry["error"] = result.get("error")
            entry["message"] = result.get("message")
            trail.append(entry)
            skipped.append(f"@{current}: {result.get('message') or result.get('error')}")
            if result.get("error") in ("login_wall", "rate_limited"):
                stop_reason = result["error"]
                break
            # Try to hop onward even after a soft failure? No — need a live page.
            stop_reason = result.get("error") or "extract_failed"
            break

        entry.update(
            {
                "full_name": result.get("full_name"),
                "followers_count": result.get("followers_count"),
                "following_count": result.get("following_count"),
                "posts_count": result.get("posts_count"),
                "is_private": result.get("is_private"),
                "has_image": result.get("has_image"),
                "image_resolution": result.get("image_resolution"),
                "image_sha256": result.get("image_sha256"),
                "s3_key": result.get("s3_key"),
                "user_id": result.get("user_id"),
            }
        )
        trail.append(entry)

        if do_store:
            buffer.append(result)
            if len(buffer) >= batch:
                flush()

        if n is not None and step >= n:
            stop_reason = "count_reached"
            break

        nxt, hop_kind, skip_reason = _pick_next_hop(current, result, visited)
        if not nxt:
            skipped.append(
                f"@{current}: no onward hop ({hop_kind}"
                + (f": {skip_reason}" if skip_reason else "")
                + ")"
            )
            stop_reason = "no_onward_link"
            break

        hop_used = hop_kind
        current = nxt
        if _pace_sleep(pace, cancel_event):
            flush()
            return "(cancelled)"

    flush()

    lines = [
        f"walk: start=@{start} requested={n if n is not None else 'unlimited'} "
        f"visited={len(trail)} stop={stop_reason or 'done'} "
        f"batch_size={batch} flushes={flushes}",
        f"mechanism: Playwright MCP (browser_navigate / browser_evaluate clicks)",
    ]
    if do_store:
        lines.append(
            f"stored: {sum(1 for e in trail if e.get('stored'))} of {len(trail)} "
            "profile(s) verified in S3 + Postgres"
        )
    lines.append("")
    lines.append("trail:")
    for e in trail:
        status = "ok" if e.get("ok") else f"FAIL:{e.get('error')}"
        lines.append(
            f"  {e.get('step')}. @{e.get('username')} via {e.get('hop')} [{status}] "
            f"followers={e.get('followers_count')} posts={e.get('posts_count')} "
            f"private={e.get('is_private')} has_image={e.get('has_image')} "
            f"res={e.get('image_resolution')} s3_key={e.get('s3_key')}"
        )
        if e.get("message") and not e.get("ok"):
            lines.append(f"      {e['message']}")
        if e.get("store_error"):
            lines.append(f"      STORE ERROR: {e['store_error']}")
    if store_errors:
        lines.append("")
        lines.append("STORE ERRORS (batch writes that did NOT verify):")
        lines.extend(f"  {s}" for s in store_errors)
    if skipped:
        lines.append("")
        lines.append("skipped:")
        lines.extend(f"  {s}" for s in skipped)
    return "\n".join(lines)


def _act_get_profile(username: str = "") -> str:
    u = _normalize_username(username)
    if not u:
        return "error: get_profile requires username"
    try:
        rows = _ssm_query_json(
            "SELECT username, user_id, full_name, biography, followers_count, "
            "following_count, posts_count, is_private, is_verified, is_business, "
            "category_name, external_url, profile_pic_url, profile_pic_url_hd, "
            "has_image, image_sha256, image_bytes, image_width, image_height, "
            "image_resolution, canonical_url, source, extracted_at, updated_at "
            "FROM image_harvest.instagram_profiles "
            f"WHERE lower(username) = lower({_sql_str(u)})"
        )
    except Exception as exc:
        return f"error: get_profile failed: {type(exc).__name__}: {exc}"

    if not rows:
        return f"not found: no stored Instagram profile for @{u}"
    row = rows[0]
    if row.get("image_sha256"):
        try:
            imgs = _ssm_query_json(
                "SELECT s3_bucket, s3_key FROM image_harvest.images "
                f"WHERE sha256 = {_sql_str(row['image_sha256'])}"
            )
            if imgs:
                row["s3_bucket"] = imgs[0].get("s3_bucket")
                row["s3_key"] = imgs[0].get("s3_key")
        except Exception:
            pass
    return _format_profile(row, header=f"Stored Instagram profile @{u}")


def _act_list_profiles(limit: Any = 50, offset: Any = 0, order: str = "newest") -> str:
    try:
        lim = int(limit) if limit not in (None, "") else 50
    except (TypeError, ValueError):
        lim = 50
    lim = max(1, min(lim, 500))
    try:
        off = int(offset) if offset not in (None, "") else 0
    except (TypeError, ValueError):
        off = 0
    off = max(0, off)
    order_sql = "updated_at DESC NULLS LAST, username ASC"
    if (order or "").strip().lower() in ("oldest", "oldest_first"):
        order_sql = "updated_at ASC NULLS LAST, username ASC"
    try:
        rows = _ssm_query_json(
            "SELECT username, full_name, followers_count, following_count, posts_count, "
            "has_image, image_resolution, user_id, updated_at "
            "FROM image_harvest.instagram_profiles "
            f"ORDER BY {order_sql} "
            f"LIMIT {lim} OFFSET {off}"
        )
    except Exception as exc:
        return f"error: list_profiles failed: {type(exc).__name__}: {exc}"
    if not rows:
        return "No stored Instagram profiles."
    lines = [f"Stored Instagram profiles ({len(rows)}, limit={lim}, offset={off}):"]
    for r in rows:
        lines.append(
            f"  @{r.get('username')}: {r.get('full_name') or ''} | "
            f"followers={r.get('followers_count')} following={r.get('following_count')} "
            f"posts={r.get('posts_count')} | has_image={r.get('has_image')} "
            f"res={r.get('image_resolution')} | updated={r.get('updated_at')}"
        )
    return "\n".join(lines)


def _act_stats() -> str:
    try:
        rows = _ssm_query_json(
            "SELECT "
            "count(*)::bigint AS total, "
            "count(*) FILTER (WHERE has_image)::bigint AS with_images, "
            "count(*) FILTER (WHERE image_resolution = 'hd')::bigint AS hd, "
            "count(*) FILTER (WHERE image_resolution = 'thumbnail')::bigint AS thumbnail, "
            "count(*) FILTER (WHERE image_resolution = 'none' OR NOT has_image)::bigint AS no_image, "
            "max(extracted_at) AS latest_extracted_at, "
            "max(updated_at) AS latest_updated_at "
            "FROM image_harvest.instagram_profiles"
        )
    except Exception as exc:
        msg = str(exc)
        if "does not exist" in msg.lower() or "instagram_profiles" in msg.lower():
            return (
                "Instagram profile harvest stats\n"
                "  total_profiles: 0\n"
                "  with_images: 0\n"
                "  hd: 0\n"
                "  thumbnail: 0\n"
                "  no_image: 0\n"
                "  (table not created yet — run extract first)"
            )
        return f"error: stats failed: {type(exc).__name__}: {exc}"

    row = rows[0] if rows else {}
    hosts = "?"
    try:
        hrows = _ssm_query_json(
            "SELECT count(DISTINCT host)::bigint AS hosts "
            "FROM image_harvest.pages "
            "WHERE host ILIKE '%instagram%'"
        )
        if hrows:
            hosts = hrows[0].get("hosts")
    except Exception:
        hosts = "n/a"
    return "\n".join(
        [
            "Instagram profile harvest stats",
            f"  total_profiles: {row.get('total', 0)}",
            f"  with_images: {row.get('with_images', 0)}",
            f"  hd: {row.get('hd', 0)}",
            f"  thumbnail: {row.get('thumbnail', 0)}",
            f"  no_image: {row.get('no_image', 0)}",
            f"  distinct_instagram_page_hosts: {hosts}",
            f"  latest_extracted_at: {row.get('latest_extracted_at')}",
            f"  latest_updated_at: {row.get('latest_updated_at')}",
        ]
    )


def _act_delete_profile(username: str = "") -> str:
    u = _normalize_username(username)
    if not u:
        return "error: delete_profile requires username"
    sql = (
        _ensure_schema_sql()
        + f"\nDELETE FROM image_harvest.instagram_profiles "
        f"WHERE lower(username) = lower({_sql_str(u)}) "
        f"RETURNING username;"
    )
    try:
        result = _ssm_exec_sql(sql, on_error_stop=True)
    except Exception as exc:
        return f"error: delete_profile failed: {type(exc).__name__}: {exc}"
    if result["status"] != "Success":
        return (
            f"error: delete_profile {result['status']}: "
            f"{(result['stderr'] or result['stdout'])[:500]}"
        )
    out = (result["stdout"] or "").strip()
    if not out or "DELETE 0" in out or (u.lower() not in out.lower() and "DELETE 1" not in out):
        if u.lower() in out.lower() or "DELETE 1" in out:
            return f"deleted stored Instagram profile @{u} (S3 object left in place)"
        return f"not found: no stored Instagram profile for @{u}"
    return f"deleted stored Instagram profile @{u} (S3 object left in place)"


# ---------------------------------------------------------------------------
# handler
# ---------------------------------------------------------------------------


def _instagram_profiles(
    action: str,
    username: str = "",
    start_username: str = "",
    usernames: Any = None,
    file_path: str = "",
    hd_image: Any = True,
    store: Any = True,
    batch_size: Any = None,
    pacing_seconds: Any = 3,
    count: Any = 5,
    limit: Any = 50,
    offset: Any = 0,
    order: str = "newest",
    cancel_event: Any = None,
) -> str:
    try:
        act = (action or "").strip().lower()
        if act not in _ACTIONS:
            return f"error: unknown action {action!r}. Valid: {', '.join(_ACTIONS)}."

        if act == "check_session":
            return _session_status()
        if act == "extract":
            return _act_extract(username=username, hd_image=hd_image, store=store)
        if act == "extract_many":
            return _act_extract_many(
                usernames=usernames,
                file_path=file_path,
                hd_image=hd_image,
                pacing_seconds=pacing_seconds,
                limit=limit if limit not in (None, "") else 25,
                store=store,
                batch_size=batch_size,
                cancel_event=cancel_event,
            )
        if act == "walk":
            return _act_walk(
                start_username=start_username or username,
                count=count,
                pacing_seconds=pacing_seconds if pacing_seconds not in (None, "") else 4,
                hd_image=hd_image,
                store=store,
                batch_size=batch_size,
                cancel_event=cancel_event,
            )
        if act == "get_profile":
            return _act_get_profile(username=username)
        if act == "list_profiles":
            return _act_list_profiles(limit=limit, offset=offset, order=order)
        if act == "stats":
            return _act_stats()
        if act == "delete_profile":
            return _act_delete_profile(username=username)
        return f"error: unhandled action {act!r}"
    except Exception as exc:
        return f"error: {type(exc).__name__}: {exc}"


register(
    Tool(
        name="instagram_profiles",
        description=(
            "Deterministic, LLM-free Instagram PROFILE extraction driven by the "
            "real automation browser (Playwright MCP): navigate to "
            "instagram.com/<username>/, read the rendered page (meta + header "
            "avatar), optionally walk profile→profile via Suggestions / Followers / "
            "home-feed hops. Stores picture bytes content-addressed in the aanya "
            "image-harvest S3 bucket and metadata in aanya-server Postgres "
            "(image_harvest schema) over SSM. Actions: check_session, extract, "
            "extract_many, walk, get_profile, list_profiles, stats, delete_profile."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_ACTIONS),
                    "description": (
                        "Operation. check_session: browser reachable + Instagram signed-in. "
                        "extract: one username via browser. extract_many: batch. "
                        "walk: chain from start_username (suggestions→followers→home feed). "
                        "get_profile / list_profiles / stats: read stored rows. "
                        "delete_profile: remove a stored profile row (S3 kept)."
                    ),
                },
                "username": {
                    "type": "string",
                    "description": (
                        "Instagram username (or profile URL / @handle) for extract, "
                        "get_profile, delete_profile. Also accepted as walk start if "
                        "start_username omitted."
                    ),
                },
                "start_username": {
                    "type": "string",
                    "description": "For walk: starting Instagram username (required).",
                },
                "usernames": {
                    "description": (
                        "For extract_many: list of usernames (or a comma/whitespace-"
                        "separated string)."
                    ),
                },
                "file_path": {
                    "type": "string",
                    "description": (
                        "For extract_many: path to a file with one username per line "
                        "(blank lines, leading @, and '# ' comments tolerated)."
                    ),
                },
                "hd_image": {
                    "type": "boolean",
                    "description": (
                        "Read the 1080x1080 header avatar from the live page (default "
                        "true). Falls back to og:image 100x100 thumbnail."
                    ),
                },
                "store": {
                    "type": "boolean",
                    "description": (
                        "When true (default), write picture to S3 and metadata to "
                        "Postgres. When false, parse and return only."
                    ),
                },
                "pacing_seconds": {
                    "type": "number",
                    "description": (
                        "Sleep between profiles (extract_many default 3, walk default 4)."
                    ),
                },
                "count": {
                    "type": "integer",
                    "description": (
                        "walk: how many profiles to visit (default 5). 0 or "
                        "'unlimited' means NO cap — keep hopping until cancelled "
                        "or the chain dead-ends."
                    ),
                },
                "batch_size": {
                    "type": "integer",
                    "description": (
                        "Profiles buffered per S3 + Postgres flush for walk / "
                        "extract_many (default 5). A flush also runs at the end, "
                        "so nothing is lost on exit."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "extract_many: max profiles (default 25, hard cap 100). "
                        "list_profiles: page size (default 50)."
                    ),
                },
                "offset": {
                    "type": "integer",
                    "description": "list_profiles offset (default 0).",
                },
                "order": {
                    "type": "string",
                    "description": "list_profiles order: newest (default) or oldest.",
                },
            },
            "required": ["action"],
        },
        handler=_instagram_profiles,
        parallel_safe=False,
    )
)
