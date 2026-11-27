"""Search the web / fetch a page.

Routing (search): DeepSeek Search → Grok live search → SerpAPI → HTML engines
(brave, bing, duckduckgo) then real Google in the device browser
(`_google_via_chrome`, serialised through `_browser_lock`).

Fetch: optional ``url`` uses DeepSeek Fetch first, then plain HTTP.
"""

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
_GROK_RESPONSES_URL = "https://api.x.ai/v1/responses"
_GROK_SEARCH_MODEL = "grok-4.7"
_GROK_SEARCH_TIMEOUT = 90
_DEEPSEEK_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
_DEEPSEEK_FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"
_DEEPSEEK_TIMEOUT = 18
_DEEPSEEK_MAX_COUNT = 50
_DEEPSEEK_MAX_QUERY = 128
_MAX_RESULTS = 100
_DEFAULT_NUM_RESULTS = 10
_DEFAULT_GOOGLE_DOMAIN = "google.com"
_DEFAULT_LANGUAGE = "en"
_SNIPPET_CHARS = 500
_MD_LINK = re.compile(
    r"!\[([^\]]*)\]\((https?://[^)\s]+)\)|\[([^\]]*)\]\((https?://[^)\s]+)\)"
)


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


# Last tier after DeepSeek / Grok / SerpAPI: cheap HTML engines first (brave,
# bing, duckduckgo), then a real Google search in the automation Chrome — slow,
# serialised through one browser, and in production runs on the user's Mac.
# If every route fails, tell the caller to research with the browser tools.
_FALLBACKS = (("brave", _brave_html), ("bing", _bing_html), ("duckduckgo", _ddg_html), ("google-chrome", _google_via_chrome))


# Words that say nothing about WHAT is being searched for. An engine that
# ignores the query (Bing answering "latest …" with news homepages) still
# matches them, so they do not count as evidence of relevance.
_FILLER = frozenset("""
    a an and are as at be by can do does for from get has have how i in is it its
    me my of on or the this to was what when where which who why will with you your
    latest new news today now current best top vs about find show tell give list
""".split())


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"\w+", (text or "").lower()) if len(w) > 1 and w not in _FILLER}


def _relevant(q: str, results: list[dict]) -> bool:
    """Do these results actually concern the query? At least half of the
    query's content words must appear somewhere in their titles, snippets or
    links. A query with no content words is accepted as-is."""
    words = _content_words(q)
    if not words:
        return True
    seen = _content_words(" ".join(
        f"{r.get('title', '')} {r.get('snippet', '')} {r.get('link', '')}" for r in results))
    # Links carry words joined by punctuation (python.org, release-notes).
    blob = " ".join(f"{r.get('title', '')} {r.get('snippet', '')} {r.get('link', '')}" for r in results).lower()
    hits = sum(1 for w in words if w in seen or w in blob)
    return hits * 2 >= len(words)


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
        if results and not _relevant(q, results):
            # An engine that answered with unrelated pages (it ignored the
            # query, or served a default page) is a failure, not a result.
            errors.append(f"{name}: results unrelated to the query")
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
    return (
        "error: every search engine failed — all server-side engines failed; "
        "research with the browser tools on the user's device — "
        + "; ".join(errors)
    )


def _normalize_num(num_results) -> int:
    try:
        num = int(num_results)
    except (TypeError, ValueError):
        num = _DEFAULT_NUM_RESULTS
    return max(1, min(num, _MAX_RESULTS))


def _citation_title(url: str, title: str | None) -> str:
    text = (title or "").strip()
    # A bare citation number, or a title that is just the URL, is not a label.
    if (
        text
        and not re.fullmatch(r"\d+", text)
        and text.rstrip("/") != url.rstrip("/")
        and not text.startswith(("http://", "https://"))
    ):
        return text
    host = urllib.parse.urlparse(url).netloc
    if host.startswith("www."):
        host = host[4:]
    return host or url


def _remember_link(found: dict[str, str], order: list[str], url: str, title: str | None) -> None:
    link = (url or "").strip()
    if not link.startswith(("http://", "https://")):
        return
    nice = _citation_title(link, title)
    if link not in found:
        order.append(link)
        found[link] = nice
        return
    host_only = _citation_title(link, None)
    if found[link] == host_only and nice != host_only:
        found[link] = nice


def _grok_payload_to_results(data: dict, num: int) -> list[dict]:
    """Map a Responses API web_search payload onto title/snippet/link rows.

    Sources are the inline url_citation annotations, markdown links in the
    answer (including [[n]](url)), and the top-level citations URL list.
    A row is only emitted when it has a non-empty http(s) link.
    """
    if not isinstance(data, dict):
        return []
    found: dict[str, str] = {}
    order: list[str] = []
    texts: list[str] = []

    def take_text(value) -> None:
        if isinstance(value, str) and value.strip():
            texts.append(value)

    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            take_text(content)
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") in (None, "output_text", "text"):
                take_text(block.get("text"))
            for ann in block.get("annotations") or []:
                if isinstance(ann, dict):
                    _remember_link(found, order, str(ann.get("url") or ""), ann.get("title"))

    answer = "\n".join(texts)
    for match in _MD_LINK.finditer(answer):
        if match.group(2):
            _remember_link(found, order, match.group(2), match.group(1))
        elif match.group(4):
            _remember_link(found, order, match.group(4), match.group(3))

    citations = data.get("citations")
    if isinstance(citations, list):
        for cite in citations:
            if isinstance(cite, str):
                _remember_link(found, order, cite, None)
            elif isinstance(cite, dict):
                _remember_link(
                    found, order,
                    str(cite.get("url") or cite.get("link") or ""),
                    cite.get("title") if isinstance(cite.get("title"), str) else None,
                )

    snippet = " ".join(answer.split())[:_SNIPPET_CHARS]
    results = []
    for position, link in enumerate(order[:num], 1):
        results.append({
            "title": found[link],
            "snippet": snippet,
            "link": link,
            "position": position,
        })
    return results


def _deepseek_build_query(q: str, lang: str) -> str:
    """Append ``lang:<lang>`` when language is set; keep the final query ≤128 chars."""
    base = (q or "").strip()
    if not base:
        return ""
    if not lang:
        return base[:_DEEPSEEK_MAX_QUERY]
    op = f" lang:{lang}"
    room = _DEEPSEEK_MAX_QUERY - len(op)
    if room < 1:
        # Extremely long language tag — still never send empty/over-length.
        return base[:_DEEPSEEK_MAX_QUERY]
    trimmed = base if len(base) <= room else base[:room].rstrip()
    if not trimmed:
        return base[:_DEEPSEEK_MAX_QUERY]
    return trimmed + op


def _deepseek_headers(key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _deepseek_post(url: str, payload: dict, key: str) -> tuple[int, str]:
    """POST JSON to DeepSeek. Returns (status, body). Raises URLError/HTTPError
    are converted by callers; HTTPError is returned as (code, body)."""
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers=_deepseek_headers(key),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_DEEPSEEK_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = getattr(resp, "status", 200)
            try:
                status = int(status)
            except (TypeError, ValueError):
                status = 200
            return status, raw
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        return int(exc.code), detail or str(exc.reason)


def _deepseek_payload_to_results(data: dict, num: int) -> list[dict]:
    """Map DeepSeek search results onto the tool's title/snippet/link shape."""
    rows: list[dict] = []
    for item in data.get("results") or []:
        if not isinstance(item, dict):
            continue
        link = str(item.get("url") or "").strip()
        if not link.startswith(("http://", "https://")):
            continue
        snippet = str(item.get("snippet") or "").strip()
        if not snippet:
            snippet = str(item.get("summary") or "").strip()
        rows.append({
            "title": str(item.get("title") or ""),
            "snippet": snippet,
            "link": link,
            "position": len(rows) + 1,
            "summary": item.get("summary"),
            "date": item.get("date"),
            "authority": item.get("authority"),
            "rerank_score": item.get("rerank_score"),
            "site_name": item.get("site_name"),
        })
        if len(rows) >= num:
            break
    return rows


def _attempt_deepseek(q: str, num: int, domain: str, lang: str) -> tuple[str | None, str | None]:
    """Try DeepSeek Search.

    Returns (json, None) on success, (None, None) when DEEPSEEK_API_KEY is
    absent, or (None, reason) on any failure so the chain falls through.
    """
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return None, None
    ds_q = _deepseek_build_query(q, lang)
    if not ds_q:
        return None, "deepseek: empty query after language clamp"
    count = max(1, min(num, _DEEPSEEK_MAX_COUNT))
    try:
        status, raw = _deepseek_post(
            _DEEPSEEK_SEARCH_URL,
            {"query": ds_q, "count": count, "need_content": False},
            key,
        )
    except Exception as exc:  # noqa: BLE001 — never abort the search chain
        return None, f"deepseek: {exc}"[:200]
    if status < 200 or status >= 300:
        return None, f"deepseek HTTP {status}: {raw[:160]}"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None, "deepseek returned invalid JSON"
    if not isinstance(data, dict):
        return None, "deepseek returned non-object JSON"
    if data.get("error"):
        return None, f"deepseek error: {str(data.get('error'))[:160]}"
    api_results = data.get("results")
    if not isinstance(api_results, list) or not api_results:
        return None, "deepseek returned no results"
    results = _deepseek_payload_to_results(data, num)
    if not results:
        return None, "deepseek returned no usable results"
    payload = {
        "search_results": results,
        "search_parameters": {
            "query": q,
            "num_results": num,
            "google_domain": domain,
            "language": lang,
            "engine": "deepseek",
        },
        "total_results_count": len(api_results),
        "note": "served by deepseek",
    }
    return json.dumps(payload, indent=2), None


def _plain_http_fetch(url: str, why: str) -> str:
    """Degrade DeepSeek fetch to a plain HTTP GET + tag strip. Never raises."""
    try:
        # The address is the person's choice, so it goes through the guard that
        # keeps ordinary people on the shared server away from internal addresses.
        from .. import net_guard

        html = net_guard.fetch_text(
            url, timeout=_DEEPSEEK_TIMEOUT,
            headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.8"},
        )
        title_m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        title = _strip_tags(title_m.group(1)) if title_m else ""
        content = _strip_tags(html)
        return json.dumps({
            "url": url,
            "title": title,
            "content": content,
            "engine": "http",
            "note": f"deepseek fetch unavailable ({why}); served plain HTTP",
        }, indent=2)
    except Exception as exc:  # noqa: BLE001
        from .. import net_guard

        if isinstance(exc, net_guard.Refused):
            return f"error: {exc}"
        return (
            f"error: fetch failed — deepseek unavailable ({why}); "
            f"plain HTTP also failed: {exc}"
        )


def _fetch_via_deepseek(url: str) -> str:
    """Fetch a URL as Markdown via DeepSeek, else plain HTTP. Never raises."""
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return _plain_http_fetch(url, "DEEPSEEK_API_KEY is not set")
    try:
        status, raw = _deepseek_post(_DEEPSEEK_FETCH_URL, {"url": url}, key)
    except Exception as exc:  # noqa: BLE001
        return _plain_http_fetch(url, f"network: {exc}"[:160])
    if status < 200 or status >= 300:
        return _plain_http_fetch(url, f"HTTP {status}: {raw[:120]}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return _plain_http_fetch(url, "invalid JSON")
    if not isinstance(data, dict):
        return _plain_http_fetch(url, "non-object JSON")
    if data.get("error"):
        return _plain_http_fetch(url, f"error: {str(data.get('error'))[:120]}")
    content = data.get("content")
    if not isinstance(content, str) or not content.strip():
        return _plain_http_fetch(url, "empty content")
    title = data.get("title") if isinstance(data.get("title"), str) else ""
    return json.dumps({
        "url": url,
        "title": title or "",
        "content": content,
        "engine": "deepseek-fetch",
        "note": "served by deepseek-fetch",
    }, indent=2)


def _attempt_grok(q: str, num: int, domain: str, lang: str) -> tuple[str | None, str | None]:
    """Try Grok live web search.

    Returns (json, None) when Grok produced at least one linked result,
    (None, None) when GROK_API_KEY is absent (caller behaves exactly as before),
    or (None, reason) when the call was attempted and yielded nothing usable.
    google_domain and language are echoed into the result and otherwise ignored.
    """
    key = os.environ.get("GROK_API_KEY", "").strip()
    if not key:
        return None, None
    body = json.dumps({
        "model": _GROK_SEARCH_MODEL,
        "input": [{"role": "user", "content": q}],
        "tools": [{"type": "web_search"}],
    }).encode("utf-8")
    req = urllib.request.Request(
        _GROK_RESPONSES_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_GROK_SEARCH_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = getattr(resp, "status", 200)
            try:
                status = int(status)
            except (TypeError, ValueError):
                status = 200
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        return None, f"grok HTTP {exc.code}: {(detail or exc.reason)[:160]}"
    except Exception as exc:  # noqa: BLE001 — a grok failure must not break search
        return None, f"grok: {exc}"[:200]
    if status < 200 or status >= 300:
        return None, f"grok HTTP {status}: {raw[:160]}"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None, "grok returned invalid JSON"
    if isinstance(data, dict) and data.get("error"):
        return None, f"grok error: {str(data.get('error'))[:160]}"
    results = _grok_payload_to_results(data, num)
    if not results:
        return None, "grok returned no usable results"
    total = len(results)
    # Honour num_results as a cap; total_results_count is how many links we
    # actually extracted (Grok does not report a web-index total).
    # Re-count before the slice: the helper already sliced to `num`.
    unsliced = _grok_payload_to_results(data, max(num, _MAX_RESULTS))
    payload = {
        "search_results": results,
        "search_parameters": {
            "query": q,
            "num_results": num,
            "google_domain": domain,
            "language": lang,
            "engine": "grok",
        },
        "total_results_count": len(unsliced),
        "note": "served by grok",
    }
    # `total` kept so a one-result answer still has an int, matching SerpAPI.
    if payload["total_results_count"] < total:
        payload["total_results_count"] = total
    return json.dumps(payload, indent=2), None


def _web_search(
    query: str | None = None,
    num_results: int = _DEFAULT_NUM_RESULTS,
    google_domain: str = _DEFAULT_GOOGLE_DOMAIN,
    language: str = _DEFAULT_LANGUAGE,
    url: str | None = None,
) -> str:
    fetch_url = str(url).strip() if url else ""
    if fetch_url:
        return _fetch_via_deepseek(fetch_url)

    if query is None:
        return "error: provide query (search) or url (fetch)"

    q = str(query).strip()
    if not q:
        return "error: query is required and cannot be empty"

    num = _normalize_num(num_results)
    domain = str(google_domain).strip() if google_domain else _DEFAULT_GOOGLE_DOMAIN
    if not domain:
        domain = _DEFAULT_GOOGLE_DOMAIN
    lang = str(language).strip() if language else _DEFAULT_LANGUAGE
    if not lang:
        lang = _DEFAULT_LANGUAGE

    # DeepSeek → Grok → SerpAPI → HTML/browser. Missing keys and any failure
    # fall through; reasons accumulate into the fallback note.
    deepseek_json, deepseek_why = _attempt_deepseek(q, num, domain, lang)
    if deepseek_json:
        return deepseek_json

    grok_json, grok_why = _attempt_grok(q, num, domain, lang)
    if grok_json:
        return grok_json

    def _fall(why: str) -> str:
        parts = [p for p in (deepseek_why, grok_why, why) if p]
        return _fallback_search(q, num, "; ".join(parts) if parts else why)

    api_key = os.environ.get("SERP_API_KEY", "").strip()
    if not api_key:
        return _fall("SERP_API_KEY is not set")

    params = {
        "engine": "google",
        "q": q,
        "api_key": api_key,
        "num": str(num),
        "google_domain": domain,
        "hl": lang,
    }

    serp_url = f"{_SERPAPI_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(serp_url, method="GET")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        # 401/402/403/429 = key, billing or quota — the free engines still work.
        if exc.code in (401, 402, 403, 429) or exc.code >= 500:
            return _fall(f"SerpAPI HTTP {exc.code}: {(detail or exc.reason)[:120]}")
        return f"error: SerpAPI HTTP {exc.code}: {detail or exc.reason}"
    except urllib.error.URLError as exc:
        return _fall(f"SerpAPI unreachable: {exc.reason}")
    except Exception as exc:  # noqa: BLE001 — never raise out of a tool handler
        return _fall(f"SerpAPI request failed: {exc}")

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return _fall("SerpAPI returned invalid JSON")

    if isinstance(data.get("error"), str):
        return _fall(f"SerpAPI error: {data['error'][:120]}")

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
            "Search the web or fetch a page. Search returns titles, snippets, and URLs. "
            "Order: DeepSeek Search (DEEPSEEK_API_KEY) → Grok live search (GROK_API_KEY) → "
            "Google via SerpAPI → Brave/Bing/DuckDuckGo HTML → Google in the device browser. "
            "Always call this rather than scraping a search engine with curl. "
            "DeepSeek query operators pass through in the query string: site:, -site:, "
            '"exact phrase", after:, before:, lang: (language is also applied as lang:<code>). '
            "Pass url instead of query to fetch a page as Markdown via DeepSeek Fetch "
            "(falls back to plain HTTP). google_domain applies to SerpAPI."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "The search text to look up on the web. "
                        "Supports DeepSeek operators (site:, -site:, quotes, after:, before:)."
                    ),
                },
                "url": {
                    "type": "string",
                    "description": (
                        "Fetch this URL as Markdown (DeepSeek Fetch, then plain HTTP). "
                        "When set, search is skipped — do not also pass query."
                    ),
                },
                "num_results": {
                    "type": "integer",
                    "description": (
                        "How many results to return (default 10, maximum 100). "
                        "DeepSeek Search clamps its own count to 50."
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
                        "(default \"en\"). Pushed to DeepSeek as lang:<code>."
                    ),
                },
            },
            "required": [],
        },
        handler=_web_search,
        # Several searches in one turn run at once. The last-resort browser
        # fallback serialises itself through _browser_lock.
        parallel_safe=True,
    )
)
