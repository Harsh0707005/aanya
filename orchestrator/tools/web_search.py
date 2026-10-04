"""Search the web using SerpAPI."""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

from .base import Tool
from .registry import register

_SERPAPI_URL = "https://serpapi.com/search.json"
_MAX_RESULTS = 100
_DEFAULT_NUM_RESULTS = 10
_DEFAULT_GOOGLE_DOMAIN = "google.com"
_DEFAULT_LANGUAGE = "en"


_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"


def _fetch(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _strip_tags(fragment: str) -> str:
    import html as _html
    return " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _ddg_html(q: str, num: int) -> list[dict]:
    """DuckDuckGo's no-JS HTML endpoint (often answers with a bot challenge —
    kept last in the chain). Result links are redirects whose real target is
    the `uddg` query parameter."""
    body = _fetch("https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": q}))
    out = []
    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=<a[^>]+class="result__a"|<div class="nav-links"|$)', body, re.S):
        href, title_html, rest = m.group(1), m.group(2), m.group(3)
        link = href
        if "uddg=" in href:
            link = urllib.parse.unquote(urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("uddg", [href])[0])
        if link.startswith("//"):
            link = "https:" + link
        sn = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', rest, re.S)
        out.append({"title": _strip_tags(title_html), "snippet": _strip_tags(sn.group(1)) if sn else "", "link": link})
        if len(out) >= num:
            break
    return out


def _bing_target(href: str) -> str:
    """Bing wraps results as bing.com/ck/a?...&u=a1<base64 url>; unwrap it."""
    import base64 as _b64
    import html as _html
    href = _html.unescape(href)
    if "bing.com/ck/" not in href:
        return href
    u = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("u", [""])[0]
    if u.startswith("a1"):
        u = u[2:]
    try:
        raw = _b64.urlsafe_b64decode(u + "=" * (-len(u) % 4)).decode("utf-8", errors="replace")
        if raw.startswith("http"):
            return raw
    except Exception:
        pass
    return href


def _bing_html(q: str, num: int) -> list[dict]:
    body = _fetch("https://www.bing.com/search?" + urllib.parse.urlencode({"q": q, "count": str(min(num, 50))}))
    out = []
    for m in re.finditer(r'<li class="b_algo"[^>]*>.*?<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>\s*</h2>(.*?)</li>', body, re.S):
        link, title_html, rest = _bing_target(m.group(1)), m.group(2), m.group(3)
        sn = re.search(r"<p[^>]*>(.*?)</p>", rest, re.S)
        out.append({"title": _strip_tags(title_html), "snippet": _strip_tags(sn.group(1)) if sn else "", "link": link})
        if len(out) >= num:
            break
    return out


def _brave_html(q: str, num: int) -> list[dict]:
    """search.brave.com serves plain HTML results: one div.snippet[data-type=web]
    per hit with the link, a div.title[title=...] and a div.generic-snippet."""
    body = _fetch("https://search.brave.com/search?" + urllib.parse.urlencode({"q": q, "source": "web"}))
    out = []
    blocks = re.split(r'<div class="snippet [^"]*"[^>]*data-type="web"', body)[1:]
    for blk in blocks:
        a = re.search(r'<a href="([^"]+)"', blk)
        t = re.search(r'<div class="title[^"]*"[^>]*title="([^"]*)"', blk) or re.search(r'<div class="title[^"]*"[^>]*>(.*?)</div>', blk, re.S)
        sn = re.search(r'<div class="generic-snippet[^"]*">.*?<div class="content[^"]*">(.*?)</div>', blk, re.S)
        if not a:
            continue
        out.append({"title": _strip_tags(t.group(1)) if t else "", "snippet": _strip_tags(sn.group(1)) if sn else "", "link": a.group(1)})
        if len(out) >= num:
            break
    return out


_GOOGLE_JS = r"""() => {
  const t = document.body.innerText || "";
  if (/unusual traffic|not a robot|recaptcha/i.test(t) && !document.querySelector('#search')) return {captcha: true};
  if (/Before you continue/i.test(t) && document.querySelector('form[action*="consent"]')) return {consent: true};
  const out = []; const seen = new Set();
  const root = document.querySelector('#rso') || document.querySelector('#search') || document.body;
  for (const h3 of root.querySelectorAll('a h3')) {
    const a = h3.closest('a'); if (!a || !a.href || !/^https?:/.test(a.href)) continue;
    if (/google\.[a-z.]+\/(search|url|imgres|maps)/.test(a.href)) continue;
    if (seen.has(a.href)) continue; seen.add(a.href);
    let block = a.closest('div[data-hveid], div[jscontroller], div.g') || a.parentElement;
    let snippet = "";
    for (let i = 0; i < 4 && block; i++) {
      const s = block.querySelector('div[data-sncf], div.VwiC3b, div[style*="-webkit-line-clamp"], span.st');
      if (s && s.innerText.trim()) { snippet = s.innerText.trim(); break; }
      block = block.parentElement;
    }
    out.push({title: h3.innerText.trim(), link: a.href, snippet: snippet.slice(0, 400)});
  }
  return {results: out};
}"""
_browser_lock = threading.Lock()


def _first_json_object(text: str) -> dict:
    """The MCP result wraps the evaluate() value in markdown sections ('### Result',
    a fenced code block, '### Ran Playwright code' …); pull the first JSON object."""
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text or ""):
        try:
            obj, _ = dec.raw_decode(text[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return {}


def _google_via_chrome(q: str, num: int) -> list[dict]:
    """Search Google in aanya's own automation Chrome (a real, signed-in
    browser — not blocked the way curl is), in a NEW tab that is closed again,
    with the previously current tab re-selected so a worker mid-page is not
    disturbed. Serialised through a lock: the browser has one 'current tab'."""
    from . import browser_mcp
    from . import registry as _registry
    if not browser_mcp.enabled():
        raise RuntimeError("automation browser disabled")
    ex = _registry.execute
    with _browser_lock:
        before = ex("browser_tabs", {"action": "list"})
        if before.startswith("error"):
            raise RuntimeError(before[:120])
        cur = re.search(r"-\s*(\d+):\s*\(current\)", before)
        prev_index = int(cur.group(1)) if cur else None
        url = "https://www.google.com/search?" + urllib.parse.urlencode({"q": q, "hl": "en", "num": str(min(max(num, 10), 20))})
        opened = ex("browser_tabs", {"action": "new", "url": url})
        if opened.startswith("error"):
            raise RuntimeError(opened[:120])
        try:
            ex("browser_wait_for", {"time": 1.5})
            raw = ex("browser_evaluate", {"function": _GOOGLE_JS})
            data = _first_json_object(raw)
        finally:
            ex("browser_tabs", {"action": "close"})
            if prev_index is not None:
                ex("browser_tabs", {"action": "select", "index": prev_index})
    if data.get("captcha"):
        raise RuntimeError("Google showed a CAPTCHA to the automation browser")
    if data.get("consent"):
        raise RuntimeError("Google consent wall in the automation browser (accept it once by hand)")
    results = [r for r in data.get("results") or [] if r.get("link")]
    return results[:num]


# Order: a real Google search in the automation Chrome first (best relevance,
# hard to block), then the engines that answer plain HTTP without JS.
_FALLBACKS = (("google-chrome", _google_via_chrome), ("brave", _brave_html), ("bing", _bing_html), ("duckduckgo", _ddg_html))


def _fallback_search(q: str, num: int, why: str) -> str:
    """SerpAPI is unavailable (no key, quota, outage): try the free HTML engines
    in turn so a search never silently turns into hand-rolled curl in the model."""
    errors = [why]
    for name, fn in _FALLBACKS:
        try:
            results = fn(q, num)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {str(exc)[:120]}")
            continue
        if results:
            for i, r in enumerate(results, 1):
                r["position"] = i
            return json.dumps({
                "search_results": results,
                "search_parameters": {"query": q, "num_results": num, "engine": name},
                "note": f"served by {name} because {why}",
            }, indent=2)
        errors.append(f"{name}: no results parsed")
    return "error: every search engine failed — " + "; ".join(errors)


def _web_search(
    query: str,
    num_results: int = _DEFAULT_NUM_RESULTS,
    google_domain: str = _DEFAULT_GOOGLE_DOMAIN,
    language: str = _DEFAULT_LANGUAGE,
) -> str:
    q = str(query).strip() if query is not None else ""
    if not q:
        return "error: query is required and cannot be empty"

    api_key = os.environ.get("SERP_API_KEY", "").strip()
    if not api_key:
        try:
            n = max(1, min(int(num_results), _MAX_RESULTS))
        except (TypeError, ValueError):
            n = _DEFAULT_NUM_RESULTS
        return _fallback_search(q, n, "SERP_API_KEY is not set")

    try:
        num = int(num_results)
    except (TypeError, ValueError):
        num = _DEFAULT_NUM_RESULTS
    num = max(1, min(num, _MAX_RESULTS))

    domain = str(google_domain).strip() if google_domain else _DEFAULT_GOOGLE_DOMAIN
    if not domain:
        domain = _DEFAULT_GOOGLE_DOMAIN

    lang = str(language).strip() if language else _DEFAULT_LANGUAGE
    if not lang:
        lang = _DEFAULT_LANGUAGE

    params = {
        "engine": "google",
        "q": q,
        "api_key": api_key,
        "num": str(num),
        "google_domain": domain,
        "hl": lang,
    }

    url = f"{_SERPAPI_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, method="GET")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        # 401/402/403/429 = key, billing or quota — the free engines still work.
        if exc.code in (401, 402, 403, 429) or exc.code >= 500:
            return _fallback_search(q, num, f"SerpAPI HTTP {exc.code}: {(detail or exc.reason)[:120]}")
        return f"error: SerpAPI HTTP {exc.code}: {detail or exc.reason}"
    except urllib.error.URLError as exc:
        return _fallback_search(q, num, f"SerpAPI unreachable: {exc.reason}")
    except Exception as exc:  # noqa: BLE001 — never raise out of a tool handler
        return _fallback_search(q, num, f"SerpAPI request failed: {exc}")

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return _fallback_search(q, num, "SerpAPI returned invalid JSON")

    if isinstance(data.get("error"), str):
        return _fallback_search(q, num, f"SerpAPI error: {data['error'][:120]}")

    organic = data.get("organic_results") or []
    search_results = []
    for item in organic[:num]:
        if not isinstance(item, dict):
            continue
        search_results.append(
            {
                "title": item.get("title", ""),
                "snippet": item.get("snippet", ""),
                "link": item.get("link", ""),
                "position": item.get("position"),
            }
        )

    search_info = data.get("search_information") or {}
    total = search_info.get("total_results")
    if total is None:
        total = search_info.get("total_results_count")

    result = {
        "search_results": search_results,
        "search_parameters": {
            "query": q,
            "num_results": num,
            "google_domain": domain,
            "language": lang,
        },
        "total_results_count": total,
    }

    return json.dumps(result, indent=2)


register(
    Tool(
        name="web_search",
        aliases={'q': 'query', 'search': 'query', 'text': 'query'},
        description=(
            "Search the web. Returns search results with titles, snippets, and URLs. "
            "Google via SerpAPI when available; otherwise Google in aanya's own Chrome, then Brave, Bing, DuckDuckGo "
            "automatically when the key is missing, the quota is exhausted or SerpAPI "
            "is down — so always call this rather than scraping a search engine with curl."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search text to look up on the web.",
                },
                "num_results": {
                    "type": "integer",
                    "description": (
                        "How many results to return (default 10, maximum 100)."
                    ),
                },
                "google_domain": {
                    "type": "string",
                    "description": (
                        'Google domain to search, e.g. "google.com", '
                        '"google.co.uk", "google.com.au" (default "google.com").'
                    ),
                },
                "language": {
                    "type": "string",
                    "description": (
                        'Result language code such as "en", "es", "fr" '
                        '(default "en").'
                    ),
                },
            },
            "required": ["query"],
        },
        handler=_web_search,
        parallel_safe=False,  # may borrow the shared automation browser
    )
)
