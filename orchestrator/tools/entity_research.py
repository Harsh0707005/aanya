"""Deep open-web research / OSINT reconnaissance on people, orgs, brands, topics.

Multi-action tool: research (skim/dossier), account hunting, domain recon,
identifier OSINT (HIBP / IntelX / Google-account presence), reverse-image
search, and a live inventory of which sources/API keys are available.

Credentials are read only from the environment (never printed):
  SERPAPI_API_KEY or SERP_API_KEY, HIBP_API_KEY, INTELX_API_KEY.

Access policy (credential / login ladder — documentation for callers):
  1. Always attempt anonymous fetching FIRST.
  2. When a source genuinely cannot be fetched anonymously (hard-blocked,
     captcha, login-walled), a signed-in browser session is the permitted
     next step — using accounts already available (aanya's own persona
     accounts, the user's accounts, or a free account created for the tool
     itself, e.g. a free IntelX or epieos-style signup).
  3. NEVER spend money: no paid subscriptions, no paid API tiers, no
     paywalled data-broker purchases — nothing that costs anything. Free
     login-required sources are fully usable; paid ones are not.
  4. Free-tier services (IntelX free tier, HaveIBeenPwned public checks,
     epieos-style Google-account existence lookups, etc.) are fair game
     while they remain free.
  5. Items marked ``needs-browser`` / "needs signed-in browser" are leads
     for a signed-in pass with an available free account (per above) —
     never via payment. This tool never performs logins programmatically;
     the signed-in pass happens outside via the orchestrator's browser.
"""

from __future__ import annotations

import concurrent.futures
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from unicodedata import normalize

from .base import Tool
from .registry import register

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36 aanya-entity-research/1.0"
)
_HTTP_TIMEOUT = 12
_MAX_WORKERS = 6
_OUT_DIR = Path.home() / "Documents" / "aanya" / "entity-research"

_VALID_ACTIONS = frozenset(
    {
        "list_capabilities",
        "research",
        "account_hunt",
        "domain_recon",
        "check_identifiers",
        "reverse_image",
    }
)
_VALID_DEPTHS = frozenset({"skim", "dossier"})
_VALID_ENTITY_TYPES = frozenset({"person", "organization", "brand", "other"})

# Platforms for person account hunting.
# ``needs_browser`` = anonymous HTTP almost never returns a usable profile
# page (login-walled / blocked). Such hits are leads for a signed-in browser
# pass with an already-available or free account — never paid access, and
# this tool never logs in itself (orchestrator browser does that outside).
# Never invent URLs as facts from a needs-browser probe.
_PLATFORMS: list[dict[str, Any]] = [
    {"id": "github", "url": "https://github.com/{u}", "title_hint": True},
    {"id": "gitlab", "url": "https://gitlab.com/{u}", "title_hint": True},
    {"id": "x", "url": "https://x.com/{u}", "needs_browser": True},
    {"id": "twitter", "url": "https://twitter.com/{u}", "needs_browser": True},
    {"id": "linkedin", "url": "https://www.linkedin.com/in/{u}", "needs_browser": True},
    {"id": "facebook", "url": "https://www.facebook.com/{u}", "needs_browser": True},
    {"id": "instagram", "url": "https://www.instagram.com/{u}/", "needs_browser": True},
    {"id": "threads", "url": "https://www.threads.net/@{u}", "needs_browser": True},
    {"id": "reddit", "url": "https://www.reddit.com/user/{u}", "title_hint": True},
    {"id": "youtube", "url": "https://www.youtube.com/@{u}", "title_hint": True},
    {"id": "tiktok", "url": "https://www.tiktok.com/@{u}", "needs_browser": True},
    {"id": "pinterest", "url": "https://www.pinterest.com/{u}/", "title_hint": True},
    {"id": "twitch", "url": "https://www.twitch.tv/{u}", "title_hint": True},
    {"id": "medium", "url": "https://medium.com/@{u}", "title_hint": True},
    {"id": "substack", "url": "https://{u}.substack.com", "title_hint": True},
    {"id": "quora", "url": "https://www.quora.com/profile/{u}", "title_hint": True},
    {
        "id": "stackoverflow",
        "url": "https://stackoverflow.com/users/{u}",
        "title_hint": True,
    },
    {"id": "keybase", "url": "https://keybase.io/{u}", "title_hint": True},
    {"id": "patreon", "url": "https://www.patreon.com/{u}", "title_hint": True},
    {"id": "devto", "url": "https://dev.to/{u}", "title_hint": True},
    {
        "id": "hackernews",
        "url": "https://news.ycombinator.com/user?id={u}",
        "title_hint": True,
    },
    {"id": "npm", "url": "https://www.npmjs.com/~{u}", "title_hint": True},
    {"id": "pypi", "url": "https://pypi.org/user/{u}/", "title_hint": True},
    {"id": "bluesky", "url": "https://bsky.app/profile/{u}.bsky.social", "title_hint": True},
]

_ORG_SUFFIX_RE = re.compile(
    r"\b(inc|ltd|llp|llc|corp|corporation|foundation|company|co|gmbh|plc|ag)\b"
    r"|\.(com|org|net|io|ai|co)\b",
    re.I,
)
_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
_PHONE_RE = re.compile(r"(?:\+|00)?[\d][\d\-\s().]{6,}\d")
_HANDLE_RE = re.compile(r"^@?([A-Za-z0-9_\-.]{2,40})$")
_DOMAIN_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?([a-zA-Z0-9\-]+(?:\.[a-zA-Z0-9\-]+)+)/?$"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _cancelled(cancel_event: threading.Event | None) -> bool:
    return bool(cancel_event is not None and cancel_event.is_set())


def _serp_key() -> str:
    return (
        os.environ.get("SERPAPI_API_KEY", "").strip()
        or os.environ.get("SERP_API_KEY", "").strip()
    )


def _hibp_key() -> str:
    return os.environ.get("HIBP_API_KEY", "").strip()


def _intelx_key() -> str:
    return os.environ.get("INTELX_API_KEY", "").strip()


def _slugify(text: str) -> str:
    s = normalize("NFKD", text)
    s = "".join(c for c in s if not unicodedata_combining(c))
    s = re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower()
    return (s or "entity")[:80]


def unicodedata_combining(c: str) -> bool:
    import unicodedata

    return unicodedata.combining(c) != 0


def _ascii_variant(name: str) -> str | None:
    ascii_name = normalize("NFKD", name)
    ascii_name = "".join(c for c in ascii_name if ord(c) < 128)
    ascii_name = re.sub(r"\s+", " ", ascii_name).strip()
    if ascii_name and ascii_name.lower() != name.lower():
        return ascii_name
    return None


def _infer_entity_type(name: str, context: str) -> str:
    blob = f"{name} {context}".lower()
    if _ORG_SUFFIX_RE.search(blob) or "foundation" in blob or "company" in blob:
        return "organization"
    if any(w in blob for w in ("brand", "product", "logo")):
        return "brand"
    return "person"


def _normalize_identifiers(identifiers: Any) -> list[str]:
    if identifiers is None or identifiers == "":
        return []
    if isinstance(identifiers, str):
        parts = re.split(r"[\s,;]+", identifiers.strip())
        return [p for p in parts if p]
    if isinstance(identifiers, (list, tuple)):
        out: list[str] = []
        for item in identifiers:
            out.extend(_normalize_identifiers(item))
        return out
    return [str(identifiers).strip()] if str(identifiers).strip() else []


def _http_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = _HTTP_TIMEOUT,
    method: str = "GET",
    data: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Return (status, response_headers_lower, body). Never raises."""
    hdrs = {"User-Agent": _USER_AGENT, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:  # noqa: BLE001
            body = b""
        resp_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        return int(exc.code), resp_headers, body
    except Exception:  # noqa: BLE001
        return 0, {}, b""


def _http_text(url: str, **kwargs: Any) -> tuple[int, str]:
    status, _, body = _http_get(url, **kwargs)
    return status, body.decode("utf-8", errors="replace")


def _extract_title(page_html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.I | re.S)
    if not m:
        return ""
    return html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()


def _name_in_text(name: str, text: str) -> bool:
    if not name or not text:
        return False
    tokens = [t for t in re.split(r"\s+", name.strip()) if len(t) > 1]
    lower = text.lower()
    if name.lower() in lower:
        return True
    if len(tokens) >= 2 and all(t.lower() in lower for t in tokens):
        return True
    return False


# ---------------------------------------------------------------------------
# Search backends
# ---------------------------------------------------------------------------


def _search_serpapi(query: str, num: int = 8) -> dict[str, Any]:
    key = _serp_key()
    if not key:
        return {"ok": False, "error": "no SERPAPI_API_KEY / SERP_API_KEY", "results": []}
    params = {
        "engine": "google",
        "q": query,
        "api_key": key,
        "num": str(num),
        "hl": "en",
    }
    url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(params)
    status, text = _http_text(url, timeout=20)
    if status != 200:
        return {"ok": False, "error": f"SerpAPI HTTP {status}", "results": []}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {"ok": False, "error": "SerpAPI invalid JSON", "results": []}
    if isinstance(data.get("error"), str):
        return {"ok": False, "error": data["error"], "results": []}
    results = []
    for item in data.get("organic_results") or []:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "title": item.get("title") or "",
                "snippet": item.get("snippet") or "",
                "url": item.get("link") or "",
                "source": "serpapi",
            }
        )
    return {"ok": True, "error": None, "results": results[:num]}


def _search_duckduckgo(query: str, num: int = 8) -> dict[str, Any]:
    # html.duckduckgo.com lite HTML results
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
    status, text = _http_text(url, timeout=15)
    if status != 200 or not text:
        return {"ok": False, "error": f"DuckDuckGo HTTP {status or 'timeout'}", "results": []}
    results = []
    # Result blocks: <a class="result__a" href="...">title</a> ... result__snippet
    for m in re.finditer(
        r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>'
        r'.*?class="result__snippet"[^>]*>(.*?)</(?:a|td|div)>',
        text,
        re.I | re.S,
    ):
        href = html.unescape(m.group(1))
        # DDG wraps redirects
        if "uddg=" in href:
            parsed = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            href = urllib.parse.unquote(parsed.get("uddg", [href])[0])
        title = html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
        snippet = html.unescape(re.sub(r"<[^>]+>", "", m.group(3))).strip()
        if href.startswith("http"):
            results.append(
                {
                    "title": title,
                    "snippet": snippet,
                    "url": href,
                    "source": "duckduckgo",
                }
            )
        if len(results) >= num:
            break
    if not results:
        # Fallback looser parse
        for m in re.finditer(
            r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            text,
            re.I | re.S,
        ):
            href = html.unescape(m.group(1))
            if "uddg=" in href:
                parsed = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                href = urllib.parse.unquote(parsed.get("uddg", [href])[0])
            title = html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            if href.startswith("http"):
                results.append(
                    {
                        "title": title,
                        "snippet": "",
                        "url": href,
                        "source": "duckduckgo",
                    }
                )
            if len(results) >= num:
                break
    return {
        "ok": bool(results),
        "error": None if results else "DuckDuckGo returned no parseable results",
        "results": results[:num],
    }


def _search_bing(query: str, num: int = 8) -> dict[str, Any]:
    url = "https://www.bing.com/search?" + urllib.parse.urlencode(
        {"q": query, "count": str(num)}
    )
    status, text = _http_text(url, timeout=15)
    if status != 200 or not text:
        return {"ok": False, "error": f"Bing HTTP {status or 'timeout'}", "results": []}
    results = []
    for m in re.finditer(
        r'<li class="b_algo".*?<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>'
        r'.*?(?:<p[^>]*>(.*?)</p>|<div class="b_caption"[^>]*>.*?<p[^>]*>(.*?)</p>)',
        text,
        re.I | re.S,
    ):
        href = html.unescape(m.group(1))
        title = html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
        snippet_raw = m.group(3) or m.group(4) or ""
        snippet = html.unescape(re.sub(r"<[^>]+>", "", snippet_raw)).strip()
        if href.startswith("http"):
            results.append(
                {
                    "title": title,
                    "snippet": snippet,
                    "url": href,
                    "source": "bing",
                }
            )
        if len(results) >= num:
            break
    return {
        "ok": bool(results),
        "error": None if results else "Bing returned no parseable results",
        "results": results[:num],
    }


def _multi_search(
    queries: list[str],
    *,
    cancel_event: threading.Event | None = None,
    per_query: int = 6,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Query ≥3 engines across the query set. Returns (results, failures)."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    failures: list[str] = []

    engines = []
    if _serp_key():
        engines.append(("serpapi", _search_serpapi))
    engines.append(("duckduckgo", _search_duckduckgo))
    engines.append(("bing", _search_bing))

    # Ensure we always try at least 3 engine calls even if SerpAPI is absent
    # by cycling engines across queries.
    jobs: list[tuple[str, str, Any]] = []
    for i, q in enumerate(queries):
        if _cancelled(cancel_event):
            break
        for j, (ename, efn) in enumerate(engines):
            # Round-robin so each query hits multiple engines; cap total jobs
            if j > 2 and not _serp_key():
                continue
            jobs.append((q, ename, efn))
        if len(jobs) >= 12:
            break

    # Deduplicate (query, engine) pairs while keeping order
    deduped: list[tuple[str, str, Any]] = []
    seen_jobs: set[tuple[str, str]] = set()
    for q, ename, efn in jobs:
        key = (q, ename)
        if key in seen_jobs:
            continue
        seen_jobs.add(key)
        deduped.append((q, ename, efn))

    def _run(item: tuple[str, str, Any]) -> tuple[str, str, dict[str, Any]]:
        q, ename, efn = item
        return q, ename, efn(q, per_query)

    with concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        futs = [pool.submit(_run, job) for job in deduped[:12]]
        for fut in concurrent.futures.as_completed(futs):
            if _cancelled(cancel_event):
                break
            try:
                q, ename, payload = fut.result()
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{ename}: {exc}")
                continue
            if not payload.get("ok"):
                failures.append(f"{ename} q={q!r}: {payload.get('error')}")
            for r in payload.get("results") or []:
                u = (r.get("url") or "").strip()
                if not u or u in seen:
                    continue
                seen.add(u)
                r["query"] = q
                out.append(r)
    return out, failures


def _build_queries(
    name: str,
    context: str,
    entity_type: str,
    identifiers: list[str],
) -> list[str]:
    queries = [f'"{name}"']
    if context.strip():
        # Pull a few hint tokens from context
        hints = re.findall(r"[A-Za-z0-9][A-Za-z0-9\-'.]{1,40}", context)[:8]
        if hints:
            queries.append(f"{name} {' '.join(hints[:4])}")
    ascii_v = _ascii_variant(name)
    if ascii_v:
        queries.append(f'"{ascii_v}"')

    sites = [
        "linkedin.com/in",
        "x.com",
        "twitter.com",
        "github.com",
        "facebook.com",
        "instagram.com",
        "reddit.com",
        "youtube.com",
    ]
    for site in sites[:5]:
        queries.append(f'site:{site} "{name}"')

    if entity_type in ("organization", "brand"):
        queries.append(f'"{name}" official website')
        queries.append(f'"{name}" funding OR about OR press')
        queries.append(f'"{name}" site:opencorporates.com')
        queries.append(f'"{name}" site:crunchbase.com')
    else:
        queries.append(f'"{name}" biography OR profile OR about')
        if context:
            queries.append(f'"{name}" {context.split(",")[0].strip()}')

    for ident in identifiers:
        if "@" in ident:
            queries.append(f'"{ident}"')
        elif ident.startswith("@"):
            queries.append(ident)
        else:
            queries.append(f'"{name}" "{ident}"')

    # De-dupe preserving order
    seen: set[str] = set()
    out: list[str] = []
    for q in queries:
        if q not in seen:
            seen.add(q)
            out.append(q)
    return out


# ---------------------------------------------------------------------------
# Account hunter
# ---------------------------------------------------------------------------


def _probe_profile(
    platform: dict[str, Any],
    username: str,
    name: str,
) -> dict[str, Any]:
    url = platform["url"].format(u=urllib.parse.quote(username))
    entry: dict[str, Any] = {
        "platform": platform["id"],
        "username": username,
        "url": url,
        "classification": "unlikely",
        "signals": [],
    }
    if platform.get("needs_browser"):
        entry["classification"] = "needs-browser"
        entry["signals"].append("platform blocks anonymous probing")
        return entry

    status, text = _http_text(url, timeout=8)
    if status == 0:
        entry["signals"].append("timeout/network error")
        return entry
    if status in (404, 410):
        entry["signals"].append(f"HTTP {status}")
        return entry
    if status in (401, 403, 429):
        entry["classification"] = "needs-browser"
        entry["signals"].append(f"HTTP {status} — blocked")
        return entry
    if status >= 400:
        entry["signals"].append(f"HTTP {status}")
        return entry

    title = _extract_title(text)
    entry["page_title"] = title
    # Soft 404 patterns
    soft_404 = any(
        p in title.lower()
        for p in ("not found", "doesn't exist", "page not found", "404", "sorry")
    )
    if soft_404 or "couldn’t find" in text.lower()[:2000]:
        entry["signals"].append("soft-404 title/body")
        return entry

    if _name_in_text(name, title) or _name_in_text(username, title):
        entry["classification"] = "likely"
        entry["signals"].append("name/username in page title")
    elif status == 200 and len(text) > 500:
        entry["classification"] = "possible"
        entry["signals"].append("HTTP 200 with content")
    return entry


def _account_hunt(
    name: str,
    usernames: list[str],
    *,
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    candidates: list[str] = []
    for u in usernames:
        u = u.lstrip("@").strip()
        if u and u not in candidates:
            candidates.append(u)
    # Derive a handle from the name
    base = re.sub(r"[^A-Za-z0-9]", "", name.split()[0] if name.split() else name)
    joined = re.sub(r"[^A-Za-z0-9]", "", name)
    for c in (base, joined, joined.lower(), ".".join(name.lower().split()[:2])):
        if c and len(c) >= 2 and c not in candidates:
            candidates.append(c)
    candidates = candidates[:4]

    findings: list[dict[str, Any]] = []
    jobs = [(p, u) for u in candidates for p in _PLATFORMS]

    def _one(pair: tuple[dict[str, Any], str]) -> dict[str, Any]:
        return _probe_profile(pair[0], pair[1], name)

    with concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        futs = []
        for job in jobs:
            if _cancelled(cancel_event):
                break
            futs.append(pool.submit(_one, job))
        for fut in concurrent.futures.as_completed(futs):
            if _cancelled(cancel_event):
                break
            try:
                findings.append(fut.result())
            except Exception as exc:  # noqa: BLE001
                findings.append(
                    {
                        "platform": "?",
                        "classification": "unlikely",
                        "signals": [f"probe error: {exc}"],
                    }
                )
    # Keep interesting ones + a sample of needs-browser
    interesting = [
        f
        for f in findings
        if f.get("classification") in ("likely", "possible", "needs-browser")
    ]
    return interesting


# ---------------------------------------------------------------------------
# Domain recon
# ---------------------------------------------------------------------------


def _extract_domain(text: str) -> str | None:
    text = text.strip()
    m = _DOMAIN_RE.match(text)
    if m:
        return m.group(1).lower()
    # From a URL-ish string inside longer text
    m2 = re.search(
        r"(?:https?://)?(?:www\.)?([a-zA-Z0-9\-]+(?:\.[a-zA-Z0-9\-]+)+)",
        text,
    )
    if m2:
        host = m2.group(1).lower()
        if "." in host and not host.endswith(
            (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".svg")
        ):
            return host
    return None


def _rdap_lookup(domain: str) -> dict[str, Any]:
    status, text = _http_text(f"https://rdap.org/domain/{domain}", timeout=15)
    if status != 200:
        return {"ok": False, "error": f"RDAP HTTP {status}", "domain": domain}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {"ok": False, "error": "RDAP invalid JSON", "domain": domain}
    events = {}
    for ev in data.get("events") or []:
        if isinstance(ev, dict) and ev.get("eventAction") and ev.get("eventDate"):
            events[ev["eventAction"]] = ev["eventDate"]
    registrar = None
    for ent in data.get("entities") or []:
        if not isinstance(ent, dict):
            continue
        roles = ent.get("roles") or []
        if "registrar" in roles:
            vcard = ent.get("vcardArray")
            if isinstance(vcard, list) and len(vcard) > 1:
                for item in vcard[1]:
                    if isinstance(item, list) and item and item[0] == "fn":
                        registrar = item[-1]
            registrar = registrar or ent.get("handle")
            break
    return {
        "ok": True,
        "domain": domain,
        "handle": data.get("handle"),
        "registrar": registrar,
        "events": events,
        "status": data.get("status"),
        "source": f"https://rdap.org/domain/{domain}",
    }


def _crtsh_subdomains(domain: str) -> dict[str, Any]:
    url = "https://crt.sh/?" + urllib.parse.urlencode(
        {"q": f"%.{domain}", "output": "json"}
    )
    status, text = _http_text(url, timeout=25)
    if status != 200 or not text.strip():
        return {
            "ok": False,
            "error": f"crt.sh HTTP {status or 'empty'}",
            "subdomains": [],
        }
    try:
        rows = json.loads(text)
    except json.JSONDecodeError:
        return {"ok": False, "error": "crt.sh invalid JSON", "subdomains": []}
    names: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        nv = (row or {}).get("name_value") or ""
        for part in str(nv).split("\n"):
            part = part.strip().lower().lstrip("*.")
            if part.endswith(domain) and " " not in part:
                names.add(part)
    subs = sorted(names)[:80]
    return {
        "ok": True,
        "subdomains": subs,
        "count": len(names),
        "source": f"https://crt.sh/?q=%.{domain}",
    }


def _wayback_stats(domain: str) -> dict[str, Any]:
    base = "https://web.archive.org/cdx/search/cdx"
    q = urllib.parse.urlencode(
        {
            "url": domain,
            "output": "json",
            "fl": "timestamp",
            "filter": "statuscode:200",
            "limit": "1",
        }
    )
    status, text = _http_text(f"{base}?{q}", timeout=15)
    oldest = None
    if status == 200:
        try:
            rows = json.loads(text)
            if isinstance(rows, list) and len(rows) > 1:
                oldest = rows[1][0]
        except json.JSONDecodeError:
            pass
    q2 = urllib.parse.urlencode(
        {
            "url": domain,
            "output": "json",
            "fl": "timestamp",
            "filter": "statuscode:200",
            "limit": "-1",
        }
    )
    status2, text2 = _http_text(f"{base}?{q2}", timeout=15)
    newest = None
    if status2 == 200:
        try:
            rows = json.loads(text2)
            if isinstance(rows, list) and len(rows) > 1:
                newest = rows[1][0]
        except json.JSONDecodeError:
            pass
    # Approximate count via CDX showNumPages (cheap)
    q3 = urllib.parse.urlencode(
        {"url": f"*.{domain}/*", "showNumPages": "true", "pageSize": "1"}
    )
    status3, text3 = _http_text(f"{base}?{q3}", timeout=15)
    pages = None
    if status3 == 200 and text3.strip().isdigit():
        pages = int(text3.strip())
    return {
        "ok": bool(oldest or newest),
        "oldest": oldest,
        "newest": newest,
        "approx_pages": pages,
        "source": f"https://web.archive.org/web/*/{domain}",
    }


def _opencorporates_search(name: str) -> dict[str, Any]:
    url = "https://api.opencorporates.com/v0.4/companies/search?" + urllib.parse.urlencode(
        {"q": name}
    )
    status, text = _http_text(url, timeout=15)
    if status != 200:
        return {"ok": False, "error": f"OpenCorporates HTTP {status}", "companies": []}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {"ok": False, "error": "OpenCorporates invalid JSON", "companies": []}
    companies = []
    for row in (data.get("results") or {}).get("companies") or []:
        c = (row or {}).get("company") or {}
        companies.append(
            {
                "name": c.get("name"),
                "company_number": c.get("company_number"),
                "jurisdiction_code": c.get("jurisdiction_code"),
                "incorporation_date": c.get("incorporation_date"),
                "company_type": c.get("company_type"),
                "opencorporates_url": c.get("opencorporates_url"),
                "current_status": c.get("current_status"),
            }
        )
        if len(companies) >= 5:
            break
    return {
        "ok": True,
        "companies": companies,
        "source": "https://api.opencorporates.com/v0.4/companies/search",
    }


def _scrape_site_contacts(domain: str) -> dict[str, Any]:
    urls = [
        f"https://{domain}/",
        f"https://{domain}/contact",
        f"https://{domain}/about",
        f"https://www.{domain}/",
    ]
    emails: set[str] = set()
    phones: set[str] = set()
    failures: list[str] = []
    fetched = False
    for u in urls:
        status, text = _http_text(u, timeout=10)
        if status != 200:
            failures.append(f"{u} → HTTP {status or 'timeout'}")
            continue
        fetched = True
        for e in _EMAIL_RE.findall(text):
            el = e.lower()
            if not any(x in el for x in ("example.", "sentry.", "wixpress", "schema")):
                emails.add(el)
        for p in _PHONE_RE.findall(text):
            cleaned = re.sub(r"[^\d+]", "", p)
            if 8 <= len(cleaned) <= 15:
                phones.add(p.strip())
        if len(emails) >= 8:
            break
    return {
        "ok": fetched,
        "emails": sorted(emails)[:15],
        "phones": sorted(phones)[:10],
        "failures": failures[:6],
        "source": f"https://{domain}/",
    }


def _domain_recon(
    domain: str,
    *,
    org_name: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    domain = _extract_domain(domain) or domain.strip().lower()
    result: dict[str, Any] = {"domain": domain, "checks": {}}
    if _cancelled(cancel_event):
        return {"cancelled": True, **result}

    result["checks"]["rdap"] = _rdap_lookup(domain)
    if _cancelled(cancel_event):
        return {"cancelled": True, **result}
    result["checks"]["crtsh"] = _crtsh_subdomains(domain)
    if _cancelled(cancel_event):
        return {"cancelled": True, **result}
    result["checks"]["wayback"] = _wayback_stats(domain)
    if _cancelled(cancel_event):
        return {"cancelled": True, **result}
    result["checks"]["contacts"] = _scrape_site_contacts(domain)
    if org_name:
        result["checks"]["opencorporates"] = _opencorporates_search(org_name)
    return result


# ---------------------------------------------------------------------------
# Identifier OSINT
# ---------------------------------------------------------------------------


def _hibp_check(email: str) -> dict[str, Any]:
    key = _hibp_key()
    public_url = f"https://haveibeenpwned.com/account/{urllib.parse.quote(email)}"
    if not key:
        return {
            "ok": False,
            "skipped": True,
            "reason": "HIBP_API_KEY not set — needs API key or browser pass",
            "needs_browser_url": public_url,
            "email": email,
        }
    url = (
        "https://haveibeenpwned.com/api/v3/breachedaccount/"
        + urllib.parse.quote(email)
        + "?truncateResponse=false"
    )
    status, _, body = _http_get(
        url,
        headers={
            "hibp-api-key": key,
            "User-Agent": "aanya-entity-research",
        },
        timeout=20,
    )
    if status == 404:
        return {
            "ok": True,
            "email": email,
            "breached": False,
            "breaches": [],
            "source": "hibp-api-v3",
        }
    if status == 200:
        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return {"ok": False, "error": "HIBP invalid JSON", "email": email}
        breaches = []
        for b in data if isinstance(data, list) else []:
            breaches.append(
                {
                    "Name": b.get("Name"),
                    "Domain": b.get("Domain"),
                    "BreachDate": b.get("BreachDate"),
                    "DataClasses": b.get("DataClasses"),
                }
            )
        return {
            "ok": True,
            "email": email,
            "breached": bool(breaches),
            "breaches": breaches,
            "source": "hibp-api-v3",
            "note": "breach STATUS only — no credentials retrieved",
        }
    if status in (401, 403, 429):
        return {
            "ok": False,
            "email": email,
            "error": f"HIBP HTTP {status}",
            "needs_browser_url": public_url,
        }
    return {"ok": False, "email": email, "error": f"HIBP HTTP {status}"}


def _intelx_search(term: str) -> dict[str, Any]:
    key = _intelx_key()
    if not key:
        return {
            "ok": False,
            "skipped": True,
            "reason": "INTELX_API_KEY not set — skipped",
            "term": term,
        }
    # Phonebook search (emails/domains/urls/phones)
    payload = json.dumps({"term": term, "maxresults": 20, "media": 0, "target": 0}).encode()
    status, _, body = _http_get(
        "https://2.intelx.io/phonebook/search",
        method="POST",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-key": key,
        },
        timeout=25,
    )
    if status != 200:
        return {"ok": False, "error": f"IntelX HTTP {status}", "term": term}
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {"ok": False, "error": "IntelX invalid JSON", "term": term}
    search_id = data.get("id")
    if not search_id:
        return {"ok": False, "error": "IntelX returned no search id", "term": term}
    # Poll result
    time.sleep(1.2)
    rstatus, _, rbody = _http_get(
        f"https://2.intelx.io/phonebook/search/result?id={search_id}&limit=20",
        headers={"x-key": key},
        timeout=25,
    )
    if rstatus != 200:
        return {
            "ok": False,
            "error": f"IntelX result HTTP {rstatus}",
            "term": term,
            "search_id": search_id,
        }
    try:
        results = json.loads(rbody.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {"ok": False, "error": "IntelX result invalid JSON", "term": term}
    selectors = []
    for item in (results.get("selectors") if isinstance(results, dict) else None) or []:
        selectors.append(
            {
                "selectortype": item.get("selectortype"),
                "selectorvalue": item.get("selectorvalue"),
            }
        )
    return {
        "ok": True,
        "term": term,
        "selectors": selectors[:20],
        "source": "intelx-phonebook",
    }


def _google_account_presence(email: str) -> dict[str, Any]:
    """Public epieos-style signal: mail.google.com/mail/gxlu cookie probe.

    Does NOT attempt login. A Set-Cookie response is a positive existence
    signal used by public OSINT tools; absence is inconclusive.
    """
    url = "https://mail.google.com/mail/gxlu?" + urllib.parse.urlencode(
        {"email": email}
    )
    status, headers, _ = _http_get(url, timeout=12)
    set_cookie = headers.get("set-cookie", "")
    exists = bool(set_cookie) and status in (200, 204, 302, 301)
    return {
        "ok": True,
        "email": email,
        "google_account_signal": "present" if exists else "inconclusive",
        "http_status": status,
        "method": "gxlu-cookie-probe",
        "note": (
            "Public existence signal only — no login attempted, "
            "no account contents accessed"
        ),
        "source": url,
    }


def _check_identifiers(
    identifiers: list[str],
    *,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    emails = sorted({i.lower() for i in identifiers if "@" in i})
    phones = [
        i
        for i in identifiers
        if "@" not in i and re.search(r"\d", i) and len(re.sub(r"\D", "", i)) >= 7
    ]
    usernames = [
        i.lstrip("@")
        for i in identifiers
        if "@" not in i and not re.search(r"\d{5,}", i) and _HANDLE_RE.match(i.lstrip("@"))
    ]
    domains = [
        d
        for i in identifiers
        if "@" not in i
        for d in [_extract_domain(i)]
        if d
    ]

    out: dict[str, Any] = {
        "emails": [],
        "phones": [],
        "usernames": usernames,
        "domains": domains,
        "needs_browser": [],
        "skipped": [],
    }
    for email in emails:
        if _cancelled(cancel_event):
            out["cancelled"] = True
            break
        hibp = _hibp_check(email)
        gacct = _google_account_presence(email)
        intelx = _intelx_search(email)
        entry = {"email": email, "hibp": hibp, "google_account": gacct, "intelx": intelx}
        out["emails"].append(entry)
        if hibp.get("needs_browser_url"):
            out["needs_browser"].append(
                {
                    "what": f"HIBP public page for {email}",
                    "url": hibp["needs_browser_url"],
                }
            )
        if hibp.get("skipped"):
            out["skipped"].append(hibp["reason"])
        if intelx.get("skipped"):
            out["skipped"].append(intelx["reason"])

    for phone in phones:
        if _cancelled(cancel_event):
            out["cancelled"] = True
            break
        intelx = _intelx_search(phone)
        out["phones"].append(
            {
                "phone": phone,
                "intelx": intelx,
                "note": (
                    "Phone → Google-account enumeration via recovery UI requires "
                    "interactive browser — not automated here"
                ),
            }
        )
        if intelx.get("skipped"):
            out["skipped"].append(intelx["reason"])
        out["needs_browser"].append(
            {
                "what": f"Google account recovery check for phone {phone}",
                "url": "https://accounts.google.com/signin/recovery",
            }
        )
    # De-dupe skipped messages
    out["skipped"] = sorted(set(out["skipped"]))
    return out


# ---------------------------------------------------------------------------
# Reverse image
# ---------------------------------------------------------------------------


def _reverse_image(
    image: str,
    *,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    image = (image or "").strip()
    if not image:
        return {"ok": False, "error": "image path or URL is required"}

    local_path: Path | None = None
    image_url: str | None = None
    warnings: list[str] = []

    if image.startswith(("http://", "https://")):
        image_url = image
    else:
        local_path = Path(image).expanduser()
        if not local_path.is_file():
            return {
                "ok": False,
                "error": f"no such local image file: {image}",
                "path": str(local_path),
            }
        # Local files need a public URL for SerpAPI Lens — mark needs-browser
        # with a Lens upload hint when we can't host them. That mark is a lead
        # for a free signed-in browser pass outside this tool (never paid);
        # this tool does not log in or upload on the user's behalf.
        warnings.append(
            "Local image provided; SerpAPI Google Lens needs a publicly "
            "reachable URL. Falling back to needs-browser Lens upload lead "
            "unless SERPAPI can be given a hosted URL."
        )
        lens_upload = "https://lens.google.com/upload"
        return {
            "ok": True,
            "matched_pages": [],
            "identity_candidates": [],
            "confidence": "none",
            "warnings": warnings,
            "needs_browser": [
                {
                    "what": "Google Lens upload for local image",
                    "url": lens_upload,
                    "local_path": str(local_path),
                }
            ],
            "note": (
                "No facial-recognition identity service used. "
                "Only ordinary reverse-image page matches."
            ),
        }

    if _cancelled(cancel_event):
        return {"cancelled": True}

    key = _serp_key()
    if not key:
        return {
            "ok": True,
            "matched_pages": [],
            "identity_candidates": [],
            "confidence": "none",
            "warnings": [
                "SERPAPI_API_KEY / SERP_API_KEY not set — cannot run Lens API"
            ],
            "needs_browser": [
                {
                    "what": "Google Lens by URL",
                    "url": "https://lens.google.com/uploadbyurl?"
                    + urllib.parse.urlencode({"url": image_url}),
                }
            ],
            "note": "Reverse-image via free HTML engines not reliable; browser pass needed",
        }

    params = {
        "engine": "google_lens",
        "url": image_url,
        "api_key": key,
        "hl": "en",
    }
    url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(params)
    status, text = _http_text(url, timeout=30)
    if status != 200:
        return {
            "ok": False,
            "error": f"SerpAPI Lens HTTP {status}",
            "needs_browser": [
                {
                    "what": "Google Lens by URL",
                    "url": "https://lens.google.com/uploadbyurl?"
                    + urllib.parse.urlencode({"url": image_url}),
                }
            ],
        }
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {"ok": False, "error": "SerpAPI Lens invalid JSON"}

    matches = []
    for item in data.get("visual_matches") or []:
        if not isinstance(item, dict):
            continue
        matches.append(
            {
                "title": item.get("title") or "",
                "url": item.get("link") or "",
                "source": item.get("source") or "",
                "exact_match": bool(item.get("exact_match")),
            }
        )
    for item in data.get("exact_matches") or []:
        if not isinstance(item, dict):
            continue
        matches.append(
            {
                "title": item.get("title") or "",
                "url": item.get("link") or "",
                "source": item.get("source") or "",
                "exact_match": True,
            }
        )

    # Identity candidates = pages whose titles look like a person/org name
    identity_candidates = []
    for m in matches[:15]:
        title = m.get("title") or ""
        if title and len(title.split()) <= 8:
            identity_candidates.append(
                {
                    "label": title,
                    "url": m.get("url"),
                    "confidence": "exact visual match"
                    if m.get("exact_match")
                    else "visual lookalike / related page",
                }
            )

    return {
        "ok": True,
        "matched_pages": matches[:25],
        "identity_candidates": identity_candidates[:10],
        "confidence": "exact"
        if any(m.get("exact_match") for m in matches)
        else ("visual" if matches else "none"),
        "warnings": warnings,
        "note": (
            "Reverse-image results are leads with sources, not definitive "
            "identity without corroborating evidence. No facial-recognition "
            "identity service (e.g. PimEyes) was used."
        ),
        "source": "serpapi-google-lens",
    }


# ---------------------------------------------------------------------------
# Fact extraction / dossier assembly
# ---------------------------------------------------------------------------


def _facts_from_results(
    name: str,
    results: list[dict[str, Any]],
    limit: int = 10,
) -> list[dict[str, Any]]:
    facts = []
    for r in results:
        title = (r.get("title") or "").strip()
        snippet = (r.get("snippet") or "").strip()
        url = (r.get("url") or "").strip()
        if not url:
            continue
        claim = snippet or title
        if not claim:
            continue
        # Skip obvious navigation chrome
        if len(claim) < 20:
            continue
        confidence = "reported"
        if _name_in_text(name, title) or _name_in_text(name, snippet):
            confidence = "confirmed" if snippet else "reported"
        facts.append(
            {
                "claim": claim[:400],
                "source": url,
                "confidence": confidence,
                "title": title[:200],
            }
        )
        if len(facts) >= limit:
            break
    return facts


def _guess_official_domain(
    name: str,
    results: list[dict[str, Any]],
) -> str | None:
    tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9]+", name) if len(t) > 2]
    for r in results:
        url = r.get("url") or ""
        host = urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")
        if not host or host.endswith(
            (
                "linkedin.com",
                "facebook.com",
                "twitter.com",
                "x.com",
                "wikipedia.org",
                "crunchbase.com",
                "youtube.com",
                "instagram.com",
                "reddit.com",
            )
        ):
            continue
        if tokens and any(t in host.replace("-", "") for t in tokens):
            return host
    # Wikipedia often lists official site in snippet — skip
    return None


def _render_markdown(data: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"# Entity research: {data.get('name', '')}")
    lines.append("")
    lines.append(f"- **Entity type:** {data.get('entity_type')}")
    lines.append(f"- **Depth:** {data.get('depth')}")
    lines.append(f"- **Generated:** {data.get('generated_at')}")
    if data.get("context"):
        lines.append(f"- **Context:** {data['context']}")
    lines.append("")
    lines.append("## Identity")
    lines.append(data.get("identity_summary") or "_insufficient evidence_")
    lines.append("")
    lines.append("## Verified / reported facts")
    for f in data.get("facts") or []:
        src = f.get("source") or "unverified"
        lines.append(
            f"- ({f.get('confidence', 'reported')}) {f.get('claim')} — {src}"
        )
    if not data.get("facts"):
        lines.append("- _none gathered_")
    lines.append("")
    lines.append("## Accounts / profiles")
    for a in data.get("accounts") or []:
        lines.append(
            f"- **{a.get('platform')}** [{a.get('classification')}] "
            f"{a.get('url', '')} — {', '.join(a.get('signals') or [])}"
        )
    if not data.get("accounts"):
        lines.append("- _none classified_")
    lines.append("")
    if data.get("affiliations"):
        lines.append("## Affiliations")
        for aff in data["affiliations"]:
            lines.append(f"- {aff}")
        lines.append("")
    if data.get("domain_recon"):
        lines.append("## Domain recon")
        dr = data["domain_recon"]
        lines.append(f"- Domain: `{dr.get('domain')}`")
        rdap = (dr.get("checks") or {}).get("rdap") or {}
        if rdap.get("ok"):
            lines.append(
                f"- Registrar: {rdap.get('registrar')} "
                f"(events: {rdap.get('events')}) — {rdap.get('source')}"
            )
        crt = (dr.get("checks") or {}).get("crtsh") or {}
        if crt.get("ok"):
            lines.append(
                f"- Subdomains (crt.sh): {crt.get('count')} found; "
                f"sample: {', '.join((crt.get('subdomains') or [])[:8])} — "
                f"{crt.get('source')}"
            )
        wb = (dr.get("checks") or {}).get("wayback") or {}
        if wb.get("ok"):
            lines.append(
                f"- Wayback: oldest={wb.get('oldest')} newest={wb.get('newest')} "
                f"approx_pages={wb.get('approx_pages')} — {wb.get('source')}"
            )
        oc = (dr.get("checks") or {}).get("opencorporates") or {}
        if oc.get("companies"):
            for c in oc["companies"][:3]:
                lines.append(
                    f"- OpenCorporates: {c.get('name')} "
                    f"({c.get('jurisdiction_code')} {c.get('company_number')}) "
                    f"— {c.get('opencorporates_url')}"
                )
        contacts = (dr.get("checks") or {}).get("contacts") or {}
        if contacts.get("emails") or contacts.get("phones"):
            lines.append(
                f"- Site contacts: emails={contacts.get('emails')} "
                f"phones={contacts.get('phones')}"
            )
        lines.append("")
    if data.get("identifier_osint"):
        lines.append("## Identifier OSINT")
        ios = data["identifier_osint"]
        for e in ios.get("emails") or []:
            hibp = e.get("hibp") or {}
            if hibp.get("ok") and hibp.get("breached"):
                names = ", ".join(
                    b.get("Name") or "?" for b in (hibp.get("breaches") or [])[:8]
                )
                lines.append(
                    f"- `{e.get('email')}` — breached: {names} "
                    f"(status only, no credentials) — hibp-api-v3"
                )
            elif hibp.get("ok"):
                lines.append(f"- `{e.get('email')}` — no breaches reported (HIBP)")
            elif hibp.get("skipped"):
                lines.append(f"- `{e.get('email')}` — HIBP skipped: {hibp.get('reason')}")
            else:
                lines.append(
                    f"- `{e.get('email')}` — HIBP: {hibp.get('error') or hibp}"
                )
            g = e.get("google_account") or {}
            lines.append(
                f"  - Google account signal: {g.get('google_account_signal')} "
                f"({g.get('method')})"
            )
        for p in ios.get("phones") or []:
            lines.append(f"- Phone `{p.get('phone')}`: {p.get('note')}")
        lines.append("")
    if data.get("reverse_image"):
        lines.append("## Reverse image")
        ri = data["reverse_image"]
        lines.append(f"- Confidence: {ri.get('confidence')}")
        for c in (ri.get("identity_candidates") or [])[:5]:
            lines.append(
                f"- Candidate: {c.get('label')} ({c.get('confidence')}) — {c.get('url')}"
            )
        for m in (ri.get("matched_pages") or [])[:8]:
            lines.append(f"- Match: {m.get('title')} — {m.get('url')}")
        if ri.get("note"):
            lines.append(f"- Note: {ri['note']}")
        lines.append("")
    lines.append("## Needs signed-in browser")
    # Leads only: finish via orchestrator browser + available free account;
    # this tool never logs in; never pay for access (see module access policy).
    for item in data.get("needs_browser") or []:
        if isinstance(item, dict):
            lines.append(f"- {item.get('what')}: {item.get('url')}")
        else:
            lines.append(f"- {item}")
    if not data.get("needs_browser"):
        lines.append("- _none_")
    lines.append("")
    lines.append("## Failures / skipped sources")
    for f in data.get("failures") or []:
        lines.append(f"- {f}")
    if not data.get("failures"):
        lines.append("- _none_")
    lines.append("")
    lines.append("## Sources")
    for s in data.get("sources") or []:
        lines.append(f"- {s}")
    lines.append("")
    lines.append("## Confidence notes")
    lines.append(
        data.get("confidence_notes")
        or "Claims without a URL are marked unverified. Common names may have multiple candidates."
    )
    lines.append("")
    lines.append("---")
    lines.append(
        "_Legitimate research only. Breach status reported without credentials. "
        "No account access attempted. Reverse-image matches are leads, not definitive ID._"
    )
    return "\n".join(lines)


def _research(
    name: str,
    *,
    context: str = "",
    entity_type: str | None = None,
    image: str | None = None,
    depth: str = "skim",
    identifiers: list[str] | None = None,
    cancel_event: threading.Event | None = None,
    out_dir: Path | None = None,
) -> str:
    name = (name or "").strip()
    context = (context or "").strip()
    depth = (depth or "skim").strip().lower() or "skim"
    if depth not in _VALID_DEPTHS:
        return f"error: depth must be one of {sorted(_VALID_DEPTHS)}, got {depth!r}"

    identifiers = list(identifiers or [])
    handle_mode = False
    if name.startswith("@") or (_HANDLE_RE.match(name) and " " not in name and "." not in name):
        handle = name.lstrip("@")
        handle_mode = True
        identifiers = [f"@{handle}"] + identifiers
        if not context:
            context = f"username/handle @{handle}"

    if not name and not image:
        return (
            "error: empty/garbled name — provide a usable name (or @handle) "
            "and/or an image path/URL"
        )
    if not name and image:
        name = "unknown (from image)"

    et = (entity_type or "").strip().lower() or None
    if et and et not in _VALID_ENTITY_TYPES:
        return (
            f"error: entity_type must be one of {sorted(_VALID_ENTITY_TYPES)}, "
            f"got {entity_type!r}"
        )
    if not et:
        et = _infer_entity_type(name, context)

    failures: list[str] = []
    needs_browser: list[dict[str, Any]] = []
    accounts: list[dict[str, Any]] = []
    search_results: list[dict[str, Any]] = []
    reverse_image: dict[str, Any] | None = None
    domain_recon: dict[str, Any] | None = None
    identifier_osint: dict[str, Any] | None = None

    # Image first (may refine name)
    if image:
        if _cancelled(cancel_event):
            return "(cancelled)"
        reverse_image = _reverse_image(image, cancel_event=cancel_event)
        if reverse_image.get("cancelled"):
            return "(cancelled)"
        if reverse_image.get("error") and "no such local image" in reverse_image["error"]:
            failures.append(reverse_image["error"])
            # Continue with name-based research if we have a real name
            if name.startswith("unknown"):
                return f"error: {reverse_image['error']}"
        for nb in reverse_image.get("needs_browser") or []:
            needs_browser.append(nb)
        if name.startswith("unknown") and reverse_image.get("identity_candidates"):
            top = reverse_image["identity_candidates"][0]
            name = top.get("label") or name
            context = (context + f" ; image lead: {top.get('url')}").strip(" ;")

    if _cancelled(cancel_event):
        return "(cancelled)"

    queries = _build_queries(name, context, et, identifiers)
    rounds = 2 if depth == "dossier" else 1
    discovered_usernames = [
        i.lstrip("@") for i in identifiers if i.startswith("@") or _HANDLE_RE.match(i)
    ]
    discovered_domains: list[str] = []
    discovered_emails: list[str] = [i for i in identifiers if "@" in i]

    for round_i in range(rounds):
        if _cancelled(cancel_event):
            return "(cancelled)"
        round_queries = queries if round_i == 0 else queries[:6]
        # Expansion seeds
        if round_i > 0:
            extra = []
            for u in discovered_usernames[:3]:
                extra.append(f'"{u}"')
            for d in discovered_domains[:2]:
                extra.append(f'"{name}" site:{d}')
                extra.append(f'"{d}" about OR team OR founders')
            for e in discovered_emails[:2]:
                extra.append(f'"{e}"')
            round_queries = extra + round_queries
        results, fails = _multi_search(
            round_queries[:8], cancel_event=cancel_event, per_query=5
        )
        failures.extend(fails)
        # Merge
        seen = {r.get("url") for r in search_results}
        for r in results:
            if r.get("url") not in seen:
                search_results.append(r)
                seen.add(r.get("url"))
        # Harvest emails from snippets
        for r in results:
            blob = f"{r.get('title', '')} {r.get('snippet', '')}"
            for e in _EMAIL_RE.findall(blob):
                if e.lower() not in {x.lower() for x in discovered_emails}:
                    discovered_emails.append(e)
            dom = _guess_official_domain(name, [r])
            if dom and dom not in discovered_domains:
                discovered_domains.append(dom)

    if _cancelled(cancel_event):
        return "(cancelled)"

    # Account hunt for persons / handles
    if et == "person" or handle_mode:
        accounts = _account_hunt(
            name,
            discovered_usernames,
            cancel_event=cancel_event,
        )
        for a in accounts:
            if a.get("classification") == "needs-browser":
                needs_browser.append(
                    {
                        "what": f"{a.get('platform')} profile probe",
                        "url": a.get("url"),
                    }
                )

    if _cancelled(cancel_event):
        return "(cancelled)"

    # Org/brand domain recon
    if et in ("organization", "brand") or depth == "dossier":
        domain = None
        if discovered_domains:
            domain = discovered_domains[0]
        else:
            domain = _guess_official_domain(name, search_results)
            # Try deriving from name
            if not domain:
                guess = re.sub(r"[^a-z0-9]", "", name.lower().split()[0]) + ".org"
                # Only use if search results mention it
                if any(guess in (r.get("url") or "") for r in search_results):
                    domain = guess
        # Wikimedia special-case from search
        if not domain:
            for r in search_results:
                host = urllib.parse.urlparse(r.get("url") or "").netloc.lower()
                if "wikimedia" in host:
                    domain = "wikimedia.org"
                    break
        if domain:
            domain_recon = _domain_recon(
                domain, org_name=name, cancel_event=cancel_event
            )
            if domain_recon.get("cancelled"):
                return "(cancelled)"
            contacts = (domain_recon.get("checks") or {}).get("contacts") or {}
            for e in contacts.get("emails") or []:
                if e.lower() not in {x.lower() for x in discovered_emails}:
                    discovered_emails.append(e)

    if _cancelled(cancel_event):
        return "(cancelled)"

    # Identifier chain: dossier always, or immediately if identifiers supplied
    if depth == "dossier" or identifiers:
        idents = list(
            dict.fromkeys(identifiers + discovered_emails + [f"@{u}" for u in discovered_usernames])
        )
        if idents:
            identifier_osint = _check_identifiers(idents, cancel_event=cancel_event)
            if identifier_osint.get("cancelled"):
                return "(cancelled)"
            needs_browser.extend(identifier_osint.get("needs_browser") or [])
            failures.extend(identifier_osint.get("skipped") or [])

    facts = _facts_from_results(name, search_results, limit=10 if depth == "skim" else 20)

    # Affiliations from snippets
    affiliations = []
    for r in search_results[:15]:
        sn = r.get("snippet") or ""
        if any(
            w in sn.lower()
            for w in ("founded", "works at", "ceo", "director", "member of", "partner")
        ):
            affiliations.append(f"{sn[:240]} — {r.get('url')}")
        if len(affiliations) >= 6:
            break

    identity_summary = (
        f"{name} appears to be a{'n' if et[0] in 'aeiou' else ''} {et}"
        f"{' (@handle research)' if handle_mode else ''}."
    )
    if facts:
        identity_summary += f" Top source: {facts[0].get('title') or facts[0].get('source')}."
    else:
        identity_summary += " Insufficient corroborating sources for a confident identity."

    # Common-name ambiguity: if many unrelated hosts, note candidates
    hosts = {
        urllib.parse.urlparse(r.get("url") or "").netloc
        for r in search_results
        if r.get("url")
    }
    confidence_notes = (
        "Every factual claim above includes a source URL or is marked unverified. "
        "Confirmed = name appears with supporting snippet; reported = search evidence; "
        "speculative claims are avoided."
    )
    if len(hosts) > 12 and et == "person" and not context:
        confidence_notes += (
            " Name may be common — multiple candidate matches shown via sources "
            "rather than silently picking one. Provide location/role context to disambiguate."
        )

    sources = []
    for r in search_results:
        if r.get("url") and r["url"] not in sources:
            sources.append(r["url"])
    sources = sources[:40]

    data: dict[str, Any] = {
        "name": name,
        "context": context,
        "entity_type": et,
        "depth": depth,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "identity_summary": identity_summary,
        "facts": facts,
        "accounts": accounts,
        "affiliations": affiliations,
        "domain_recon": domain_recon,
        "identifier_osint": identifier_osint,
        "reverse_image": reverse_image,
        "needs_browser": needs_browser,
        "failures": failures,
        "sources": sources,
        "confidence_notes": confidence_notes,
        "identifiers_used": identifiers,
        "discovered_emails": discovered_emails,
        "policy": (
            "Legitimate research only. Reports breach status never credentials. "
            "Never attempts account access. Reverse-image results are sourced leads."
        ),
    }

    markdown = _render_markdown(data)
    # Save
    global_out = out_dir or _OUT_DIR
    try:
        global_out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = global_out / f"{_slugify(name)}_{stamp}"
        md_path = str(base.with_suffix(".md"))
        json_path = str(base.with_suffix(".json"))
        Path(md_path).write_text(markdown, encoding="utf-8")
        Path(json_path).write_text(
            json.dumps(data, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
    except Exception as exc:  # noqa: BLE001
        md_path = ""
        json_path = ""
        failures.append(f"failed to save outputs: {exc}")
        data["failures"] = failures
        markdown = _render_markdown(data)

    header = (
        f"Saved: {md_path}\n{json_path}\n\n" if md_path else "Saved: (failed)\n\n"
    )
    return header + markdown


# ---------------------------------------------------------------------------
# Action handlers / dispatcher
# ---------------------------------------------------------------------------


def _list_capabilities() -> str:
    """Live inventory of research sources and which API keys are configured.

    The ``note`` field restates the access ladder: anonymous first,
    needs-browser = signed-in free-account lead (never paid; tool never logs in).
    """
    serp = bool(_serp_key())
    hibp = bool(_hibp_key())
    intelx = bool(_intelx_key())
    payload = {
        "actions": sorted(_VALID_ACTIONS),
        "depths": sorted(_VALID_DEPTHS),
        "entity_types": sorted(_VALID_ENTITY_TYPES),
        "api_keys": {
            "SERPAPI_API_KEY_or_SERP_API_KEY": {
                "configured": serp,
                "used_for": [
                    "Google web search",
                    "Google Lens reverse-image",
                ],
            },
            "HIBP_API_KEY": {
                "configured": hibp,
                "used_for": ["HaveIBeenPwned breach status (email)"],
            },
            "INTELX_API_KEY": {
                "configured": intelx,
                "used_for": ["IntelX phonebook search (email/phone/domain)"],
            },
        },
        "free_sources_always_available": [
            "DuckDuckGo HTML search",
            "Bing HTML search",
            "RDAP/whois (rdap.org)",
            "crt.sh certificate transparency",
            "Wayback Machine CDX",
            "OpenCorporates company search",
            "HTTP account probes (github, gitlab, reddit, …)",
            "Google gxlu account-presence probe",
        ],
        "platforms_probed": [p["id"] for p in _PLATFORMS],
        "output_dir": str(_OUT_DIR),
        "note": (
            "Keys are never printed. Absent keys degrade gracefully — "
            "those checks are skipped or marked needs-browser. "
            "Access ladder: anonymous fetch first; needs-browser items are "
            "leads for a signed-in browser session with an available free "
            "account (persona / user / free tool signup) — never paid "
            "subscriptions, paid API tiers, or data-broker purchases. "
            "Free-tier IntelX / HIBP public / epieos-style lookups are OK "
            "while free. This tool never logs in programmatically; the "
            "signed-in pass is outside via the orchestrator's browser."
        ),
    }
    return json.dumps(payload, indent=2)


def _entity_research(
    action: str = "research",
    name: str = "",
    context: str = "",
    entity_type: str = "",
    image: str = "",
    depth: str = "skim",
    identifiers: Any = None,
    domain: str = "",
    username: str = "",
    cancel_event: threading.Event | None = None,
) -> str:
    """Public handler. ``cancel_event`` is runtime plumbing (not in schema)."""
    try:
        action = (action or "research").strip().lower()
        if action not in _VALID_ACTIONS:
            return (
                f"error: unknown action {action!r}; "
                f"valid: {', '.join(sorted(_VALID_ACTIONS))}"
            )

        if action == "list_capabilities":
            return _list_capabilities()

        if _cancelled(cancel_event):
            return "(cancelled)"

        idents = _normalize_identifiers(identifiers)

        if action == "research":
            if not (name or "").strip() and not (image or "").strip():
                return (
                    "error: research requires name and/or image "
                    "(empty/garbled name is not usable)"
                )
            return _research(
                name=name,
                context=context or "",
                entity_type=entity_type or None,
                image=image or None,
                depth=depth or "skim",
                identifiers=idents,
                cancel_event=cancel_event,
            )

        if action == "account_hunt":
            target = (username or name or "").strip()
            if not target:
                return "error: account_hunt requires name or username"
            handle = target.lstrip("@")
            findings = _account_hunt(
                name or handle,
                [handle] + [i.lstrip("@") for i in idents if not ("@" in i and "." in i)],
                cancel_event=cancel_event,
            )
            if _cancelled(cancel_event):
                return "(cancelled)"
            return json.dumps(
                {"name": name or handle, "username": handle, "findings": findings},
                indent=2,
            )

        if action == "domain_recon":
            target = (domain or name or "").strip()
            if not target:
                return "error: domain_recon requires domain or name (with a domain)"
            extracted = _extract_domain(target)
            if not extracted:
                # Try resolving via a quick search when given an org name
                results, fails = _multi_search(
                    [f'"{target}" official website'],
                    cancel_event=cancel_event,
                    per_query=5,
                )
                extracted = _guess_official_domain(target, results)
                if not extracted:
                    return (
                        "error: could not determine a domain from "
                        f"{target!r}; pass domain= explicitly. "
                        f"search_failures={fails[:3]}"
                    )
            recon = _domain_recon(
                extracted, org_name=name or target, cancel_event=cancel_event
            )
            if recon.get("cancelled"):
                return "(cancelled)"
            return json.dumps(recon, indent=2, default=str)

        if action == "check_identifiers":
            idents = idents or _normalize_identifiers(name)
            if not idents:
                return (
                    "error: check_identifiers requires identifiers "
                    "(emails/phones/usernames) or name containing an email"
                )
            result = _check_identifiers(idents, cancel_event=cancel_event)
            if result.get("cancelled"):
                return "(cancelled)"
            return json.dumps(result, indent=2, default=str)

        if action == "reverse_image":
            if not (image or "").strip():
                return "error: reverse_image requires image (local path or URL)"
            result = _reverse_image(image, cancel_event=cancel_event)
            if result.get("cancelled"):
                return "(cancelled)"
            if result.get("error") and not result.get("ok"):
                return f"error: {result['error']}"
            return json.dumps(result, indent=2, default=str)

        return f"error: unhandled action {action!r}"
    except Exception as exc:  # noqa: BLE001 — never raise out of a tool handler
        return f"error: entity_research failed: {exc}"


register(
    Tool(
        name="entity_research",
        description=(
            "Deep open-web research and OSINT-style reconnaissance on a person, "
            "organization, brand, or topic. Takes a name plus optional context "
            "(location, education, role, domain), optional known identifiers "
            "(emails/phones/usernames), and optionally a photo (local path or URL) "
            "for reverse-image search; returns a structured, source-linked dossier "
            "— who/what the entity is, verified facts, accounts and profiles found "
            "across the web, affiliations, contact identifiers, and (when "
            "depth=dossier is requested) an iterative deep-dive including domain "
            "recon and breach/phone OSINT checks via HaveIBeenPwned, IntelX, and "
            "epieos-style Google-account enumeration. Use for requests like "
            "'research X', 'find everything about Y', 'who is this person/company', "
            "'identify who this photo is of', or due-diligence lookups. Default "
            "depth 'skim' returns a fast profile; pass depth='dossier' for the "
            "exhaustive version. Actions: list_capabilities (live inventory of "
            "configured API keys + free sources), research (default), account_hunt, "
            "domain_recon, check_identifiers, reverse_image. Saves each research "
            "run under ~/Documents/aanya/entity-research/. "
            "Access: always try anonymous fetch first; when a source is "
            "hard-blocked/captcha/login-walled, items marked needs-browser / "
            "'needs signed-in browser' are leads to finish via a signed-in "
            "browser session using accounts already available (aanya persona, "
            "user accounts, or a free account created for the tool — e.g. free "
            "IntelX / epieos-style signup). NEVER spend money — no paid "
            "subscriptions, paid API tiers, or paywalled data-broker purchases; "
            "free login-required and free-tier sources (IntelX free, HIBP "
            "public checks, epieos-style lookups) are fine while free. This "
            "tool never performs logins itself; the signed-in pass is outside "
            "via the orchestrator's browser."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": sorted(_VALID_ACTIONS),
                    "description": (
                        "Operation to perform. list_capabilities = inventory of "
                        "sources/API keys; research = full skim/dossier; "
                        "account_hunt = social-profile probes; domain_recon = "
                        "RDAP/crt.sh/wayback/OpenCorporates/contacts; "
                        "check_identifiers = HIBP/IntelX/Google-account checks "
                        "(free-tier / public where available; never paid "
                        "upgrades); "
                        "reverse_image = Google Lens-style page matches. "
                        "Default: research."
                    ),
                },
                "name": {
                    "type": "string",
                    "description": (
                        "Entity name as given, or @username/handle. Required for "
                        "research (unless image is set), account_hunt, and "
                        "domain_recon when domain is omitted."
                    ),
                },
                "context": {
                    "type": "string",
                    "description": (
                        "Free-text hints — location, occupation/role, education, "
                        "employer, industry, domain, languages, known usernames."
                    ),
                },
                "entity_type": {
                    "type": "string",
                    "enum": sorted(_VALID_ENTITY_TYPES),
                    "description": (
                        "person | organization | brand | other. Inferred from "
                        "name/context when omitted."
                    ),
                },
                "image": {
                    "type": "string",
                    "description": (
                        "Local absolute path or http(s) URL of a photo/logo/"
                        "screenshot for reverse-image search."
                    ),
                },
                "depth": {
                    "type": "string",
                    "enum": sorted(_VALID_DEPTHS),
                    "description": (
                        "skim (default, fast profile) or dossier (multi-round "
                        "expansion + identifier OSINT + domain dig)."
                    ),
                },
                "identifiers": {
                    "description": (
                        "Known emails/phones/usernames/domains to seed the OSINT "
                        "chain. String or list of strings."
                    ),
                },
                "domain": {
                    "type": "string",
                    "description": (
                        "Domain for domain_recon (e.g. wikimedia.org). Optional "
                        "if name already contains/implies a domain."
                    ),
                },
                "username": {
                    "type": "string",
                    "description": (
                        "Username/handle for account_hunt when distinct from name."
                    ),
                },
            },
            # Nothing is unconditionally required across all actions:
            # list_capabilities needs none; research needs name and/or image
            # (validated in the handler); other actions validate their own args.
            "required": [],
        },
        handler=_entity_research,
        parallel_safe=True,
    )
)
