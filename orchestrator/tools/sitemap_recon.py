"""Browserless XML sitemap recon for Acme Reports storefronts.

Walks sitemapindex trees over plain HTTP and curl_cffi Chrome impersonation,
derives product ids / brand segments / hreflang availability, and records
trimmed samples under docs/brands/samples/<slug>/. Never opens a browser and
never writes cookie or token values.
"""

from __future__ import annotations

import gzip
import io
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .base import Tool
from .registry import register

_DEFAULT_REPO = "/Users/harshmaster/Desktop/Projects/Acme Reports"
_ACTIONS = ("access", "walk", "compare", "search_ids", "list")
_PLAIN_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 AanyaSitemapRecon/1.0"
)
_TRIM = 200 * 1024
_MAX_BYTES = 32 * 1024 * 1024
_BODY_EXTS = (".xml", ".html", ".txt")
_SAFE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,120}$")
_LOCALE_IN_NAME = re.compile(r"sitemap_([a-z]{2}[-_][a-z]{2})", re.I)
_AKAMAI_COOKIES = {"aka_a2", "_abck", "bm_sz", "bm_so"}
_CF_COOKIES = {"__cf_bm", "cf_clearance"}
_PX_COOKIES = {"_px", "_pxhd", "_pxvid", "pxcts"}
_CHALLENGE = (
    "just a moment",
    "errors.edgesuite.net",
    "cf-browser-verification",
    "attention required",
    "px-captcha",
    "access denied",
    "datadome",
)
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _ToolError(Exception):
    pass


def _fail(message: str) -> None:
    text = message if message.startswith("error:") else f"error: {message}"
    raise _ToolError(text)


class _Resp:
    def __init__(self, status, headers, body, url, mode, error=""):
        self.status = int(status or 0)
        self.headers = {
            str(key).lower(): "" if value is None else str(value)
            for key, value in (headers or {}).items()
        }
        if isinstance(body, bytes):
            self.body = body
        else:
            self.body = str(body or "").encode("utf-8")
        self.url = url or ""
        self.mode = mode or "plain"
        self.error = error or ""


class _Catalog:
    def __init__(self):
        self.products = {}
        self.id_child = {}
        self.hreflang = {}
        self.brands = Counter()
        self.categories = Counter()
        self.category_urls = set()
        self.child_counts = []
        self.marker = ""
        self.notes = []
        self.stopped = ""
        self.index_locales = []


class _Session:
    def __init__(self, timeout, impersonate, extras, concurrency, save_dir):
        self.timeout = timeout
        self.impersonate = impersonate
        self.active_impersonate = impersonate
        self.extras = extras
        self.concurrency = concurrency
        self.save_dir = save_dir
        self.mode = None
        self.mode_note = ""
        self.stop_reason = ""
        self.calls = []
        self.sample_paths = []
        self.sample_notes = []
        self.secrets = []
        self.disallow = []
        self.robots_sitemaps = []
        self._streak = 0
        self._halt = False
        self._lock = threading.Lock()

    def reset_locale(self):
        with self._lock:
            self._streak = 0
            self._halt = False
            self.stop_reason = ""

    def fetch(self, url, choose=False):
        with self._lock:
            halted = self._halt
        if halted and not choose:
            return None
        if choose or self.mode is None:
            resp, note = self._choose(url)
            if note:
                self.mode_note = note
            self._track(resp)
            return resp
        if self.mode == "dead":
            return None
        if self.mode == "plain":
            resp = _http_get(url, self.timeout, None)
        else:
            resp = _http_get(url, self.timeout, self.active_impersonate)
        self._record(url, resp)
        self._track(resp)
        if self.save_dir is not None and resp is not None and resp.status:
            self._save(url, resp)
        return resp

    def _choose(self, url):
        if _curl_requests() is None:
            plain = _http_get(url, self.timeout, None)
            self._record(url, plain)
            self.mode = "plain" if _usable(plain) else "dead"
            note = (
                "curl_cffi is not installed; fell back to plain urllib; "
                "impersonation posture could not be tested"
            )
            if self.mode == "dead":
                self._halt = True
                self.stop_reason = "blocked"
                self._save_if(url, plain)
            else:
                self._save_if(url, plain)
            return plain, note

        targets = []
        for name in [self.impersonate, *self.extras]:
            if name and name not in targets:
                targets.append(name)
        last = None
        for target in targets:
            resp = _http_get(url, self.timeout, target)
            self._record(url, resp)
            last = resp
            if _usable(resp):
                self.mode = "curl"
                self.active_impersonate = target
                self._save_if(url, resp)
                return resp, ""
        plain = _http_get(url, self.timeout, None)
        self._record(url, plain)
        if _usable(plain):
            self.mode = "plain"
            self._save_if(url, plain)
            return plain, "curl_cffi was blocked; plain HTTP worked"
        self.mode = "dead"
        self._halt = True
        sigs = _signatures([last, plain])
        if sigs and _is_bot_block(plain) and (last is None or _is_bot_block(last)):
            self.stop_reason = "browser-required for the sitemap tree"
        else:
            self.stop_reason = "blocked"
        self._save_if(url, last or plain)
        return last or plain, self.stop_reason

    def _save_if(self, url, resp):
        if self.save_dir is not None and resp is not None and resp.status:
            self._save(url, resp)

    def _track(self, resp):
        if resp is None:
            return
        with self._lock:
            if resp.status == 0 or resp.status >= 400:
                self._streak += 1
                if self._streak >= 3:
                    self._halt = True
                    if not self.stop_reason:
                        self.stop_reason = "stopped after 3 consecutive failures"
            elif _usable(resp):
                self._streak = 0

    def _record(self, url, resp):
        if resp is None:
            return
        with self._lock:
            self._collect_secrets(resp)
            self.calls.append((resp.mode, "GET", url, resp.status, len(resp.body or b"")))

    def _collect_secrets(self, resp):
        for value in _secret_values(resp.headers):
            if value not in self.secrets:
                self.secrets.append(value)

    def _save(self, url, resp):
        path, note = _write_sample(self.save_dir, url, resp, self.secrets)
        with self._lock:
            if path:
                self.sample_paths.append(str(path))
            if note:
                self.sample_notes.append(note)


def _curl_requests():
    try:
        from curl_cffi import requests as crequests
    except Exception:
        return None
    return crequests


def _http_get(url, timeout, impersonate=None):
    if impersonate:
        return _fetch_curl(url, timeout, impersonate)
    return _fetch_plain(url, timeout)


def _read_cap(stream):
    chunks = []
    total = 0
    while total < _MAX_BYTES:
        block = stream.read(min(65536, _MAX_BYTES - total))
        if not block:
            break
        chunks.append(block)
        total += len(block)
    return b"".join(chunks)


def _header_map(headers):
    if headers is None:
        return {}
    if isinstance(headers, dict):
        return {str(key).lower(): "" if value is None else str(value) for key, value in headers.items()}
    out = {}
    getter = getattr(headers, "get_list", None) or getattr(headers, "get_all", None) or getattr(headers, "getlist", None)
    if getter:
        try:
            cookies = getter("set-cookie") or []
        except Exception:
            cookies = []
        if cookies:
            out["set-cookie"] = "\n".join(str(item) for item in cookies)
    try:
        pairs = list(headers.items())
    except Exception:
        return out
    for key, value in pairs:
        lowered = str(key).lower()
        if lowered == "set-cookie" and "set-cookie" in out:
            continue
        text = "" if value is None else str(value)
        if lowered in out:
            out[lowered] = out[lowered] + "\n" + text
        else:
            out[lowered] = text
    return out


def _fetch_plain(url, timeout):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": _PLAIN_UA,
            "Accept": "application/xml, text/xml, text/plain, */*",
        },
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = _read_cap(response)
            headers = _header_map(response.headers)
            status = getattr(response, "status", 200)
            final = response.geturl()
        return _Resp(status, headers, body, final or url, "plain")
    except urllib.error.HTTPError as err:
        body = b""
        if err.fp is not None:
            try:
                body = _read_cap(err)
            except Exception:
                body = b""
        headers = _header_map(err.headers)
        return _Resp(err.code, headers, body, url, "plain")
    except Exception as exc:
        return _Resp(0, {}, b"", url, "plain", error=f"{type(exc).__name__}: {exc}")


def _fetch_curl(url, timeout, impersonate):
    crequests = _curl_requests()
    if crequests is None:
        return _Resp(
            0,
            {},
            b"",
            url,
            f"curlcffi:{impersonate}",
            error="curl_cffi is not installed",
        )
    try:
        response = crequests.get(url, impersonate=impersonate, timeout=timeout)
    except Exception as exc:
        return _Resp(
            0,
            {},
            b"",
            url,
            f"curlcffi:{impersonate}",
            error=f"{type(exc).__name__}: {exc}",
        )
    body = response.content or b""
    if len(body) > _MAX_BYTES:
        body = body[:_MAX_BYTES]
    headers = _header_map(response.headers)
    final = str(getattr(response, "url", "") or url)
    return _Resp(response.status_code, headers, body, final, f"curlcffi:{impersonate}")


def _cookie_names(value):
    names = []
    for line in str(value or "").splitlines():
        pair = line.split(";", 1)[0]
        if "=" not in pair:
            continue
        name = pair.split("=", 1)[0].strip()
        if name and name not in names:
            names.append(name)
    return names


def _secret_values(headers):
    found = []
    raw = (headers or {}).get("set-cookie", "")
    for line in str(raw).splitlines():
        pair = line.split(";", 1)[0]
        if "=" not in pair:
            continue
        value = pair.split("=", 1)[1].strip().strip('"')
        if len(value) >= 6 and value not in found:
            found.append(value)
    return found


def _scrub(text, secrets):
    for secret in secrets or []:
        if secret and len(secret) >= 6 and secret in text:
            text = text.replace(secret, "[redacted]")
    return text


def _challenge(body):
    text = (body or b"")[:12000].decode("utf-8", "replace").lower()
    return any(marker in text for marker in _CHALLENGE)


def _looks_like_sitemap(body):
    head = (body or b"")[:2000].lstrip().lower()
    return (
        head.startswith(b"<?xml")
        or b"<urlset" in head
        or b"<sitemapindex" in head
    )


def _usable(resp):
    if resp is None or resp.status < 200 or resp.status >= 300:
        return False
    if _looks_like_sitemap(resp.body):
        return True
    if _challenge(resp.body):
        return False
    return True


def _is_bot_block(resp):
    if resp is None:
        return False
    if resp.status in (401, 403, 429, 503):
        return True
    if resp.status == 200 and _challenge(resp.body):
        return True
    return False


def _signatures(responses):
    parts = []
    cookies = set()
    for resp in responses:
        if resp is None:
            continue
        parts.append((resp.body or b"")[:8000].decode("utf-8", "replace").lower())
        for key, value in resp.headers.items():
            if key == "set-cookie":
                cookies.update(name.lower() for name in _cookie_names(value))
                continue
            parts.append(f"{key}={(value or '')[:400].lower()}")
    blob = "\n".join(parts)
    names = []
    if cookies & _AKAMAI_COOKIES or "errors.edgesuite.net" in blob or "ak_p" in blob or "akamai" in blob:
        names.append("akamai")
    if "cloudflare" in blob or "cf-ray" in blob or "just a moment" in blob or cookies & _CF_COOKIES:
        names.append("cloudflare")
    if "datadome" in blob or "datadome" in cookies:
        names.append("datadome")
    if "perimeterx" in blob or "px-captcha" in blob or "pxf" in blob or cookies & _PX_COOKIES:
        names.append("perimeterx")
    return names


def _edge_origin_note(resp):
    if resp is None:
        return ""
    text = (resp.body or b"")[:8000].decode("utf-8", "replace").lower()
    if resp.status == 403 and "errors.edgesuite.net" in text and len(resp.body or b"") <= 8192:
        return "edge 403 (errors.edgesuite.net, small body): CDN block, not an origin miss"
    if resp.status == 404 and ("nginx" in text or "apache" in text):
        return "origin 404 (nginx/apache body): the origin has no such path"
    return ""


def _notable(resp):
    bits = []
    server = resp.headers.get("server")
    if server:
        bits.append(f"server={server}")
    timing = resp.headers.get("server-timing")
    if timing:
        bits.append(f"server-timing={timing}")
    names = _cookie_names(resp.headers.get("set-cookie", ""))
    if names:
        bits.append("set-cookie-names=" + ",".join(names))
    return "; ".join(bits)


def _decode_body(resp):
    body = resp.body or b""
    truncated = len(body) >= _MAX_BYTES
    url = (resp.url or "").lower()
    encoding = (resp.headers.get("content-encoding") or "").lower()
    if url.endswith(".gz") or "gzip" in encoding or body[:2] == b"\x1f\x8b":
        try:
            body = gzip.decompress(body)
        except Exception:
            pass
    if body.startswith(b"\xef\xbb\xbf"):
        body = body[3:]
    return body, truncated


def _local(tag):
    return str(tag).rsplit("}", 1)[-1]


def _parse_sitemap(body):
    children = []
    pages = []
    try:
        context = ET.iterparse(io.BytesIO(body), events=("end",))
    except ET.ParseError:
        raise
    for _event, elem in context:
        tag = _local(elem.tag)
        if tag == "sitemap":
            loc = ""
            for child in list(elem):
                if _local(child.tag) == "loc" and child.text:
                    loc = child.text.strip()
                    break
            if loc:
                children.append(loc)
            elem.clear()
        elif tag == "url":
            loc = ""
            langs = []
            for child in list(elem):
                if _local(child.tag) == "loc" and child.text and not loc:
                    loc = child.text.strip()
                elif _local(child.tag) == "link":
                    rel = (child.attrib.get("rel") or "alternate").lower()
                    lang = child.attrib.get("hreflang") or child.attrib.get("hrefLang") or ""
                    if rel == "alternate" and lang:
                        langs.append(lang.strip().lower())
            if loc:
                pages.append((loc, langs))
            elem.clear()
    return children, pages


def _parse_robots(text):
    sitemaps = []
    disallow = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key == "sitemap" and value:
            sitemaps.append(value)
        elif key == "disallow" and value:
            disallow.append(value)
    return sitemaps, disallow


def _is_sitemap_url(url):
    path = urlsplit(url).path.lower()
    name = path.rsplit("/", 1)[-1]
    return "sitemap" in name or name.endswith(".xml") or name.endswith(".xml.gz")


def _robots_blocks(url, rules):
    if _is_sitemap_url(url) or urlsplit(url).path.lower().endswith("/robots.txt"):
        return False
    path = urlsplit(url).path or "/"
    for rule in rules or []:
        if rule and path.startswith(rule):
            return True
    return False


def _product_id(loc):
    parts = [part for part in urlsplit(loc).path.split("/") if part]
    if not parts:
        return ""
    return urllib.parse.unquote(parts[-1])


def _is_product(loc, marker):
    if not marker:
        return False
    return marker.lower() in urlsplit(loc).path.lower()


def _brand(loc, marker, index):
    parts = [part for part in urlsplit(loc).path.split("/") if part]
    if index is not None:
        if 0 <= index < len(parts):
            return urllib.parse.unquote(parts[index])
        return ""
    marker_parts = [part.lower() for part in marker.split("/") if part]
    lowered = [part.lower() for part in parts]
    width = len(marker_parts)
    for start in range(0, len(lowered) - width + 1):
        if lowered[start:start + width] == marker_parts:
            nxt = start + width
            if nxt < len(parts):
                return urllib.parse.unquote(parts[nxt])
            return ""
    return ""


def _first_segment(loc):
    parts = [part for part in urlsplit(loc).path.split("/") if part]
    return urllib.parse.unquote(parts[0]) if parts else ""


def _detect_marker(locs, explicit):
    if explicit:
        return explicit
    paths = [urlsplit(loc).path.lower() for loc in locs]
    for candidate in ("/product/", "/shop/product/"):
        if any(candidate in path for path in paths):
            return candidate
    return "/product/"


def _locale_in(url, locale):
    if not locale:
        return True
    token = locale.lower()
    haystack = url.lower()
    return token in haystack or token.replace("-", "_") in haystack


def _absorb(state, loc, langs, source, marker, brand_index):
    if not _is_product(loc, marker):
        if loc not in state.category_urls and len(state.category_urls) < 5000:
            state.category_urls.add(loc)
            state.categories[_first_segment(loc)] += 1
        return False
    pid = _product_id(loc)
    if not pid:
        return False
    if pid not in state.products:
        state.products[pid] = loc
        state.id_child[pid] = source
        state.hreflang[pid] = set(langs)
        brand = _brand(loc, marker, brand_index)
        if brand:
            state.brands[brand] += 1
    else:
        state.hreflang.setdefault(pid, set()).update(langs)
    return True


def _label(url):
    base = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    return base or url


def _fetch_batch(session, urls):
    if len(urls) <= 1 or session.concurrency <= 1:
        out = []
        for url in urls:
            with session._lock:
                halted = session._halt
            if halted:
                out.append(None)
                continue
            out.append(session.fetch(url, choose=session.mode is None))
        return out
    results = [None] * len(urls)
    workers = max(1, min(session.concurrency, len(urls)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [(index, pool.submit(session.fetch, url, False)) for index, url in enumerate(urls)]
        for index, future in futures:
            results[index] = future.result()
    return results


def _consume(state, url, depth, resp, session, brand_index):
    if resp is None:
        state.stopped = session.stop_reason or state.stopped or "stopped"
        return []
    data, truncated = _decode_body(resp)
    if truncated:
        state.notes.append(f"truncated at {_MAX_BYTES} bytes: {url}")
    if not _usable(resp) and not _looks_like_sitemap(data):
        if session.mode == "dead" or "browser-required" in (session.stop_reason or ""):
            state.stopped = session.stop_reason or "browser-required for the sitemap tree"
        elif resp.status >= 400 or resp.status == 0:
            state.notes.append(f"failed: {url} HTTP {resp.status} {resp.error}".rstrip())
        return []
    try:
        children, pages = _parse_sitemap(data)
    except ET.ParseError as exc:
        state.notes.append(f"unparsed: {url} ({exc})")
        return []
    if pages and not state.marker:
        state.marker = _detect_marker([loc for loc, _langs in pages], "")
    marker = state.marker or "/product/"
    product_rows = 0
    for loc, langs in pages:
        if _is_product(loc, marker):
            product_rows += 1
        _absorb(state, loc, langs, url, marker, brand_index)
    if pages and (depth > 0 or not children):
        state.child_counts.append((_label(url), product_rows))
    absolute = []
    for child in children:
        parts = urlsplit(child.strip())
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            state.notes.append(f"skipped relative sitemap loc: {child}")
            continue
        absolute.append(child.strip())
        match = _LOCALE_IN_NAME.search(child)
        if match:
            token = match.group(1).lower().replace("_", "-")
            if token not in state.index_locales:
                state.index_locales.append(token)
    return absolute


def _walk_urls(start_urls, session, locale, max_depth, max_children, marker, brand_index, host):
    state = _Catalog()
    if marker:
        state.marker = marker
    seen = set()
    queue = [(url, 0) for url in start_urls if url]
    scheduled = 0
    while queue:
        if state.stopped and "browser-required" in state.stopped:
            break
        with session._lock:
            halted = session._halt
            reason = session.stop_reason
        if halted and reason and session.mode == "dead":
            state.stopped = reason
            break
        if halted and "consecutive" in (reason or ""):
            state.stopped = reason
            break
        depth0 = None
        batch = []
        rest = []
        for url, depth in queue:
            if url in seen:
                continue
            if depth0 is None:
                depth0 = depth
            if depth != depth0 or len(batch) >= max(1, session.concurrency):
                rest.append((url, depth))
                continue
            batch.append((url, depth))
            seen.add(url)
        queue = rest
        if not batch:
            break
        responses = _fetch_batch(session, [url for url, _depth in batch])
        for (url, depth), resp in zip(batch, responses):
            children = _consume(state, url, depth, resp, session, brand_index)
            if state.stopped and "browser-required" in state.stopped:
                break
            if not children or depth >= max_depth:
                continue
            picked = [child for child in children if _locale_in(child, locale)]
            if locale and not picked and depth == 0 and host:
                direct = f"https://{host}/sitemap_{locale}.xml"
                if direct not in seen:
                    picked = [direct]
            for child in picked:
                if scheduled >= max_children:
                    state.notes.append(f"stopped at max_children={max_children}")
                    break
                if child not in seen:
                    queue.append((child, depth + 1))
                    scheduled += 1
        if state.stopped and "browser-required" in state.stopped:
            break
    if not state.stopped and session.stop_reason and "consecutive" in session.stop_reason:
        state.stopped = session.stop_reason
    return state


def _hreflang_lines(state):
    lines = []
    if not state.products:
        lines.append("hreflang alternates: none present")
        return lines
    sets = []
    for pid in state.products:
        langs = frozenset(state.hreflang.get(pid) or ())
        if langs:
            sets.append((pid, langs))
    if not sets:
        lines.append("hreflang alternates: none present")
        return lines
    sizes = Counter(len(langs) for _pid, langs in sets)
    hist = ", ".join(f"{size}: {count}" for size, count in sorted(sizes.items()))
    lines.append(f"hreflang locale-set size histogram: {hist}")
    distinct = {langs for _pid, langs in sets}
    if len(distinct) == 1:
        only = ", ".join(sorted(next(iter(distinct))))
        lines.append(f"hreflang alternates are uniform across products: {only}")
    else:
        lines.append("sets vary per product: yes")
        lines.append(
            "warning: assuming the index locale list applies to every product over-counts availability"
        )
    universe = set()
    for _pid, langs in sets:
        universe.update(langs)
    shown = 0
    # Prefer one example of each distinct set, smallest sets first (absences).
    ordered = sorted(sets, key=lambda item: (len(item[1]), item[0]))
    seen_sets = set()
    for pid, langs in ordered:
        if langs in seen_sets:
            continue
        seen_sets.add(langs)
        absent = sorted(universe - langs)
        rendered = ", ".join(sorted(langs))
        if absent:
            lines.append(f"example {pid}: {rendered} (absent: {', '.join(absent)})")
        else:
            lines.append(f"example {pid}: {rendered}")
        shown += 1
        if shown >= 4:
            break
    if state.index_locales:
        lines.append("index locales: " + ", ".join(state.index_locales))
    return lines


def _catalog_lines(state, top):
    lines = []
    lines.append(f"catalogue size: {len(state.products)} unique product ids")
    lines.append("join key: last path segment")
    lines.append("id rule: last path segment, kept as text and never coerced to int")
    hist = Counter(len(pid) for pid in state.products)
    rendered = ", ".join(f"{length}: {count}" for length, count in sorted(hist.items()))
    lines.append(f"id length histogram: {rendered or 'none'}")
    if len(hist) > 1:
        lengths = ", ".join(str(length) for length in sorted(hist))
        lines.append(
            f"warning: product id lengths are not uniform ({lengths}); ids were not coerced to int"
        )
    elif hist:
        lines.append("id lengths uniform: yes")
    lines.append(f"product marker: {state.marker or '/product/'}")
    lines.append(f"distinct brands: {len(state.brands)}")
    lines.append("per-product brand segment (top):")
    if state.brands:
        for name, count in state.brands.most_common(top):
            lines.append(f"  {name}: {count}")
    else:
        lines.append("  (none)")
    lines.append(f"category urls: {len(state.category_urls)}")
    if state.categories:
        bits = ", ".join(f"{name}={count}" for name, count in state.categories.most_common(12))
        lines.append(f"category inventory by first path segment: {bits}")
    lines.append(f"child sitemaps walked: {len(state.child_counts)}")
    if state.child_counts:
        bits = ", ".join(f"{name}={count}" for name, count in state.child_counts)
        lines.append(f"per-child product counts: {bits}")
        counts = [count for _name, count in state.child_counts]
        lines.append(f"max per child: {max(counts)}")
        lines.append(f"min per child: {min(counts)}")
        if len(counts) >= 2:
            ordered = sorted(counts)
            median = ordered[len(ordered) // 2]
            for name, count in state.child_counts:
                if median == 0 or count < median * 0.5 or count > median * 1.5:
                    lines.append(
                        f"callout: {name} has {count} products, far from the median {median}; "
                        "the partition is not uniform"
                    )
    lines.extend(_hreflang_lines(state))
    lines.append("sitemap XML carries no price, stock, or currency")
    return lines


def _call_lines(calls):
    lines = ["urls called:"]
    shown = calls[:40]
    for mode, method, url, status, nbytes in shown:
        lines.append(f"  {mode} {method} {url} {status} {nbytes}")
    if len(calls) > len(shown):
        lines.append(f"  ... {len(calls) - len(shown)} more")
    return lines


def _finish(lines, payload, session):
    human = "\n".join(lines).rstrip() + "\n"
    blob = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True)
    text = _scrub(human + "--- json ---\n" + blob + "\n", session.secrets if session else [])
    if session is not None and session.save_dir is not None:
        session.save_dir.mkdir(parents=True, exist_ok=True)
        with (session.save_dir / "FINDINGS.txt").open("a", encoding="utf-8") as handle:
            handle.write(_scrub(human, session.secrets))
            if not human.endswith("\n"):
                handle.write("\n")
    return text


def _check_url(url):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        _fail(f"url must be an absolute http(s) URL: {url}")
    return url


def _clean_host(host):
    text = str(host or "").strip()
    if "://" in text:
        text = urlsplit(text).netloc
    text = text.split("/")[0].strip().lower()
    if not text:
        _fail("host is empty")
    return text


def _derive_slug(host, url, slug):
    if slug:
        token = str(slug).strip().lower()
    else:
        name = host or (urlsplit(url).netloc if url else "")
        name = name.lower().split(":")[0]
        if name.startswith("www."):
            name = name[4:]
        token = name.split(".")[0]
        token = re.sub(r"[^a-z0-9._-]+", "-", token).strip("-")
    if not token or not _SAFE.match(token):
        _fail(f"slug is not a safe sample directory name: {slug or token}")
    return token


def _sample_dir(repo_root, slug):
    return Path(repo_root).expanduser() / "docs" / "brands" / "samples" / slug


def _as_bool(value, default):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "y"}:
            return True
        if lowered in {"0", "false", "no", "n"}:
            return False
    _fail(f"expected a boolean, got {value!r}")
    return default


def _as_int(value, default, lo, hi, label):
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        _fail(f"{label} must be an integer")
        return default
    if number < lo or number > hi:
        _fail(f"{label} must be between {lo} and {hi}")
    return number


def _as_float(value, default, lo, hi, label):
    if value is None or value == "":
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        _fail(f"{label} must be a number")
        return default
    if number <= lo or number > hi:
        _fail(f"{label} must be between {lo} and {hi}")
    return number


def _as_list(value):
    if value is None or value == "":
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                _fail(f"could not parse list: {exc}")
        else:
            return [part.strip() for part in text.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    _fail("expected a list of strings")
    return []


def _ext_for(body, content_type):
    head = (body or b"").lstrip()[:200].lower()
    ctype = (content_type or "").lower()
    if "html" in ctype or head.startswith(b"<html") or head.startswith(b"<!doctype"):
        return ".html"
    if "xml" in ctype or head.startswith(b"<?xml") or b"<urlset" in head or b"<sitemapindex" in head:
        return ".xml"
    return ".txt"


def _stem_from_url(url):
    base = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1] or "index"
    if base.endswith(".gz"):
        base = base[:-3]
    for suffix in (".xml", ".html", ".txt"):
        if base.lower().endswith(suffix):
            base = base[: -len(suffix)]
            break
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-._")
    if base.upper() in {"REQUESTS", "FINDINGS"}:
        base = base + "-doc"
    return (base or "sample")[:80]


def _belongs(filename, stem):
    if filename == f"{stem}.headers":
        return True
    for ext in _BODY_EXTS:
        if filename in {f"{stem}{ext}", f"{stem}.raw{ext}.gz"}:
            return True
    return False


def _stem_taken(directory, stem):
    if not directory.is_dir():
        return False
    return any(path.is_file() and _belongs(path.name, stem) for path in directory.iterdir())


def _free_stem(directory, name):
    if not _stem_taken(directory, name):
        return name, False
    number = 2
    while _stem_taken(directory, f"{name}-{number}"):
        number += 1
        if number > 50:
            _fail(f"too many existing samples named {name}")
    return f"{name}-{number}", True


def _write_bytes(directory, stem, ext, text, raw, headers_text, resp, secrets):
    directory.mkdir(parents=True, exist_ok=True)
    chosen, renamed = _free_stem(directory, stem)
    body_path = directory / f"{chosen}{ext}"
    body_path.write_text(_scrub(text, secrets), encoding="utf-8")
    header_path = directory / f"{chosen}.headers"
    header_path.write_text(_scrub(headers_text, secrets), encoding="utf-8")
    raw_path = directory / f"{chosen}.raw{ext}.gz"
    payload = _scrub(raw.decode("utf-8", "replace"), secrets).encode("utf-8")
    raw_path.write_bytes(gzip.compress(payload))
    filename = body_path.name
    if resp is not None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = (
            f"{stamp} {resp.mode} GET {_scrub(resp.url, secrets)} "
            f"{resp.status} {len(resp.body or b'')} {filename}\n"
        )
        with (directory / "REQUESTS.txt").open("a", encoding="utf-8") as handle:
            handle.write(line)
    note = ""
    if renamed:
        note = f"note: {stem}{ext} already existed; wrote {filename} instead"
    return body_path.resolve(), note


def _headers_text(resp, data):
    lines = [f"HTTP {resp.status}"]
    if resp.headers.get("server"):
        lines.append(f"server: {resp.headers['server']}")
    if resp.headers.get("server-timing"):
        lines.append(f"server-timing: {resp.headers['server-timing']}")
    names = _cookie_names(resp.headers.get("set-cookie", ""))
    if names:
        lines.append("set-cookie-names: " + ", ".join(names))
    listed = ", ".join(sorted(resp.headers))
    lines.append("response-header-names: " + listed)
    ctype = resp.headers.get("content-type", "")
    if ctype:
        lines.append(f"content-type: {ctype}")
    if len(data) != len(resp.body or b""):
        lines.append(f"decoded-bytes: {len(data)}")
    lines.append("")
    return "\n".join(lines) + "\n"


def _write_sample(directory, url, resp, secrets):
    data, _truncated = _decode_body(resp)
    ext = _ext_for(data, resp.headers.get("content-type", ""))
    text = data.decode("utf-8", "replace")
    if len(text) > _TRIM:
        extra = len(text) - _TRIM
        text = text[:_TRIM] + f"\n... [trimmed, {extra} more characters]\n"
    elif not text.endswith("\n"):
        text += "\n"
    stem = _stem_from_url(url)
    return _write_bytes(directory, stem, ext, text, data, _headers_text(resp, data), resp, secrets)


def _write_proof(directory, stem, text, secrets):
    directory.mkdir(parents=True, exist_ok=True)
    chosen, renamed = _free_stem(directory, stem)
    path = directory / f"{chosen}.txt"
    cleaned = _scrub(text, secrets)
    if not cleaned.endswith("\n"):
        cleaned += "\n"
    path.write_text(cleaned, encoding="utf-8")
    (directory / f"{chosen}.raw.txt.gz").write_bytes(gzip.compress(cleaned.encode("utf-8")))
    note = ""
    if renamed:
        note = f"note: {stem}.txt already existed; wrote {path.name} instead"
    return path.resolve(), note


def _probe(url, timeout, impersonate, extras):
    attempts = [_http_get(url, timeout, None)]
    if _curl_requests() is None:
        missing = _Resp(0, {}, b"", url, f"curlcffi:{impersonate}", error="curl_cffi is not installed")
        return attempts + [missing]
    targets = []
    for name in [impersonate, *extras]:
        if name and name not in targets:
            targets.append(name)
    for target in targets:
        attempts.append(_http_get(url, timeout, target))
    return attempts


def _row_verdict(attempts):
    plain = attempts[0]
    curls = attempts[1:]
    if _usable(plain):
        return "browserless-plain"
    if any(_usable(item) for item in curls):
        return "browserless-curlcffi"
    real = [item for item in curls if item and not (item.error or "").startswith("curl_cffi is not installed")]
    sigs = _signatures(attempts)
    if real and sigs and all(_is_bot_block(item) for item in [plain, *real]):
        return "browser-required"
    return "blocked"


def _learn_robots(session, resp):
    if resp is None or not _usable(resp):
        return
    text = (resp.body or b"").decode("utf-8", "replace")
    sitemaps, rules = _parse_robots(text)
    session.robots_sitemaps = sitemaps
    session.disallow = rules


def _best_body(attempts):
    for resp in attempts:
        if _usable(resp) and _looks_like_sitemap(resp.body):
            data, _truncated = _decode_body(resp)
            return data
    for resp in attempts:
        if _usable(resp):
            data, _truncated = _decode_body(resp)
            return data
    return b""


def _format_attempt(resp):
    if resp is None:
        return "n/a"
    if (resp.error or "").startswith("curl_cffi is not installed"):
        return "not tested (curl_cffi is not installed)"
    if resp.status == 0:
        return f"error {resp.error}".strip()
    return f"{resp.status} {len(resp.body or b'')} bytes"


def _access(session, host, explicit_url, locale, timeout, impersonate, extras):
    base = f"https://{host}" if host else f"{urlsplit(explicit_url).scheme}://{urlsplit(explicit_url).netloc}"
    host = host or urlsplit(base).netloc
    targets = [base + "/robots.txt", base + "/sitemap.xml"]
    if explicit_url and explicit_url not in targets:
        targets.append(explicit_url)
    rows = []
    blocked_tree = False
    page_url = ""
    for url in targets:
        attempts = _probe(url, timeout, impersonate, extras)
        for resp in attempts:
            session._record(url, resp)
            if session.save_dir is not None and resp.status:
                session._save(url, resp)
        if url.endswith("/robots.txt"):
            usable = next((item for item in attempts if _usable(item)), None)
            _learn_robots(session, usable)
        verdict = _row_verdict(attempts)
        note = _edge_origin_note(next((item for item in attempts if item.status), attempts[0]))
        sigs = _signatures(attempts)
        rows.append((url, attempts, verdict, note, sigs))
        if _is_sitemap_url(url) and verdict == "browser-required":
            blocked_tree = True
            break
    if not blocked_tree:
        sitemap_row = next((row for row in rows if row[0].rstrip("/").endswith("/sitemap.xml")), None)
        discovered = b""
        if sitemap_row:
            discovered = _best_body(sitemap_row[1])
        children, pages = ([], [])
        if discovered and _looks_like_sitemap(discovered):
            try:
                children, pages = _parse_sitemap(discovered)
            except ET.ParseError:
                children, pages = [], []
        locale_url = ""
        for child in children:
            if locale and _locale_in(child, locale):
                locale_url = child
                break
        if not locale_url and locale:
            direct = f"https://{host}/sitemap_{locale}.xml"
            if direct not in {row[0] for row in rows}:
                locale_url = direct
        if not locale_url and children:
            locale_url = children[0]
        if locale_url and locale_url not in {row[0] for row in rows}:
            attempts = _probe(locale_url, timeout, impersonate, extras)
            for resp in attempts:
                session._record(locale_url, resp)
                if session.save_dir is not None and resp.status:
                    session._save(locale_url, resp)
            verdict = _row_verdict(attempts)
            rows.append((locale_url, attempts, verdict, _edge_origin_note(attempts[0]), _signatures(attempts)))
            if verdict == "browser-required":
                blocked_tree = True
            else:
                body = _best_body(attempts)
                if body:
                    try:
                        _kids, pages = _parse_sitemap(body)
                    except ET.ParseError:
                        pages = []
        if not blocked_tree and pages:
            marker = _detect_marker([loc for loc, _langs in pages], "")
            chosen = ""
            for loc, _langs in pages:
                if _is_product(loc, marker) and not _robots_blocks(loc, session.disallow):
                    chosen = loc
                    break
            if not chosen:
                for loc, _langs in pages:
                    if not _robots_blocks(loc, session.disallow):
                        chosen = loc
                        break
            if chosen:
                page_url = chosen
                attempts = _probe(chosen, timeout, impersonate, extras)
                for resp in attempts:
                    session._record(chosen, resp)
                    if session.save_dir is not None and resp.status:
                        session._save(chosen, resp)
                rows.append((chosen, attempts, _row_verdict(attempts), _edge_origin_note(attempts[0]), _signatures(attempts)))
    sitemap_verdicts = [row[2] for row in rows if _is_sitemap_url(row[0])]
    if sitemap_verdicts and all(item == "browser-required" for item in sitemap_verdicts):
        overall = "browser-required for the sitemap tree"
    elif "browserless-plain" in sitemap_verdicts:
        overall = "browserless-plain"
    elif "browserless-curlcffi" in sitemap_verdicts:
        overall = "browserless-curlcffi"
    elif sitemap_verdicts:
        overall = sitemap_verdicts[-1]
    else:
        overall = "blocked"
    lines = [f"action: access", f"host: {host}", f"impersonate: {impersonate}"]
    if _curl_requests() is None:
        lines.append(
            "curl_cffi is not installed; fell back to plain urllib; "
            "impersonation posture could not be tested"
        )
    if session.mode_note:
        lines.append(session.mode_note)
    for url, attempts, verdict, note, sigs in rows:
        lines.append(url)
        lines.append(f"  plain: {_format_attempt(attempts[0])}")
        for resp in attempts[1:]:
            lines.append(f"  {resp.mode}: {_format_attempt(resp)}")
        notable = _notable(attempts[0] if attempts[0].status else attempts[-1])
        if notable:
            lines.append(f"  headers: {notable}")
        if note:
            lines.append(f"  {note}")
        if sigs:
            lines.append("  signature: " + ", ".join(sigs))
        lines.append(f"  verdict: {verdict}")
    lines.append(f"sitemap tree: {overall}")
    if blocked_tree or overall.startswith("browser-required"):
        sigs = []
        for _url, _attempts, _verdict, _note, row_sigs in rows:
            for name in row_sigs:
                if name not in sigs:
                    sigs.append(name)
        if sigs:
            lines.append("signature: " + ", ".join(sigs))
        lines.append("stopped: sitemap blocked under every impersonation target; not walking further")
    if page_url:
        lines.append(f"probed page: {page_url}")
    lines.extend(session.sample_notes)
    lines.extend(_call_lines(session.calls))
    payload = {
        "action": "access",
        "host": host,
        "sitemap_tree": overall,
        "rows": [
            {
                "url": url,
                "verdict": verdict,
                "plain": _format_attempt(attempts[0]),
                "signature": sigs,
            }
            for url, attempts, verdict, _note, sigs in rows
        ],
    }
    return _finish(lines, payload, session)


def _discover_starts(session, host, url, locale):
    if url:
        return [_check_url(url)]
    if not host:
        _fail("walk requires url or host")
    robots_url = f"https://{host}/robots.txt"
    # Robots is only a pointer. Do not lock the transport choice, or a
    # curl-friendly robots.txt would hide a sitemap that still needs plain HTTP.
    resp = session.fetch(robots_url, choose=True)
    if resp is not None and _usable(resp):
        _learn_robots(session, resp)
    session.mode = None
    session._halt = False
    session.stop_reason = ""
    session._streak = 0
    starts = list(session.robots_sitemaps)
    if not starts:
        starts = [f"https://{host}/sitemap.xml"]
    if locale:
        matched = [item for item in starts if _locale_in(item, locale)]
        if matched:
            return matched
    return starts


def _summarize_walk(action, state, session, top, extra_lines=None):
    lines = [f"action: {action}"]
    if session.mode_note:
        lines.append(session.mode_note)
    if state.stopped:
        lines.append(f"stopped: {state.stopped}")
    lines.extend(_catalog_lines(state, top))
    for note in state.notes:
        lines.append(note)
    for note in session.sample_notes:
        lines.append(note)
    if extra_lines:
        lines.extend(extra_lines)
    if session.sample_paths:
        lines.append("samples:")
        for path in session.sample_paths:
            lines.append(f"  {path}")
    lines.extend(_call_lines(session.calls))
    payload = {
        "action": action,
        "catalogue_size": len(state.products),
        "join_key": "last path segment",
        "product_marker": state.marker,
        "brands": state.brands.most_common(top),
        "id_length_histogram": dict(Counter(len(pid) for pid in state.products)),
        "child_counts": state.child_counts,
        "stopped": state.stopped,
        "no_price_stock_currency": True,
    }
    return _finish(lines, payload, session)


def _do_walk(session, host, url, locale, max_depth, max_children, marker, brand_index, top):
    session.reset_locale()
    starts = _discover_starts(session, host, url, locale)
    # Discovery may have chosen a transport. Children of an explicit URL still choose.
    state = _walk_urls(starts, session, locale, max_depth, max_children, marker, brand_index, host)
    return state


def _extract_block(xml_text, product_id):
    needle = "/" + product_id
    start = 0
    index = -1
    while True:
        found = xml_text.find(needle, start)
        if found < 0:
            return ""
        after = xml_text[found + len(needle):found + len(needle) + 1]
        if after in {"<", '"', "'", "?", " ", "\n", "\r", "\t", ""}:
            index = found
            break
        start = found + 1
    begins = list(re.finditer(r"<[\w:.-]*url\b", xml_text[:index], re.I))
    if not begins:
        return ""
    begin = begins[-1].start()
    match = re.search(r"</[\w:.-]*url>", xml_text[index:], re.I)
    if not match:
        return ""
    end = index + match.end()
    return xml_text[begin:end]


def _do_compare(session, host, locales, template, max_depth, max_children, marker, brand_index, top):
    per_locale = {}
    for locale in locales:
        if session.mode == "dead" and "browser-required" in (session.stop_reason or ""):
            break
        session.reset_locale()
        if session.mode == "dead":
            session.mode = None
            session._halt = False
            session.stop_reason = ""
        url = template.format(locale=locale)
        _check_url(url)
        state = _walk_urls([url], session, "", max_depth, max_children, marker, brand_index, host)
        per_locale[locale] = state
        if state.stopped and "browser-required" in state.stopped:
            break
    lines = ["action: compare", f"locales: {', '.join(locales)}"]
    if session.mode_note:
        lines.append(session.mode_note)
    sets = {locale: set(state.products) for locale, state in per_locale.items()}
    for locale in locales:
        if locale in sets:
            lines.append(f"locale {locale}: {len(sets[locale])} unique ids")
        else:
            lines.append(f"locale {locale}: not walked")
    names = [locale for locale in locales if locale in sets]
    pairwise_best = set()
    pairwise_pair = None
    for left in range(len(names)):
        for right in range(left + 1, len(names)):
            a_name, b_name = names[left], names[right]
            both = sets[a_name] & sets[b_name]
            lines.append(
                f"pairwise {a_name} vs {b_name}: intersection {len(both)}, "
                f"only {a_name} {len(sets[a_name] - sets[b_name])}, "
                f"only {b_name} {len(sets[b_name] - sets[a_name])}"
            )
            if len(both) > len(pairwise_best):
                pairwise_best = both
                pairwise_pair = (a_name, b_name)
    if len(sets) >= 2:
        shared = set.intersection(*(sets[name] for name in names)) if names else set()
        union = set.union(*(sets[name] for name in names)) if names else set()
    elif len(sets) == 1:
        only = next(iter(sets.values()))
        shared, union = set(), set(only)
    else:
        shared, union = set(), set()
    lines.append(f"all-locales intersection: {len(shared)}")
    lines.append(f"union: {len(union)}")
    proof_ids = shared or pairwise_best
    proof_pair = pairwise_pair
    if shared and len(names) >= 2:
        proof_pair = (names[0], names[1])
    proof_path = ""
    if proof_ids and proof_pair:
        pid = sorted(proof_ids)[0]
        blocks = []
        file_parts = [f"# product id: {pid}"]
        for locale in proof_pair:
            state = per_locale[locale]
            source = state.id_child.get(pid) or template.format(locale=locale)
            resp = session.fetch(source, choose=False)
            xml_text = ""
            if resp is not None and resp.body:
                data, _truncated = _decode_body(resp)
                xml_text = data.decode("utf-8", "replace")
            block = _extract_block(xml_text, pid) if xml_text else ""
            blocks.append((locale, block))
            file_parts.append(f"# locale: {locale}")
            file_parts.append(block or "(url block not found)")
        lines.append(f"proof product id: {pid}")
        for locale, block in blocks:
            lines.append(f"proof locale {locale}:")
            lines.append(block or "(url block not found)")
        if session.save_dir is not None:
            stem = _stem_from_url(f"proof-{pid}-{proof_pair[0]}-{proof_pair[1]}.txt")
            path, note = _write_proof(session.save_dir, stem, "\n".join(file_parts) + "\n", session.secrets)
            proof_path = str(path)
            session.sample_paths.append(proof_path)
            if note:
                lines.append(note)
            lines.append(f"proof sample: {proof_path}")
    else:
        lines.append("proof product id: none (no shared id)")
    lines.append("sitemap XML carries no price, stock, or currency")
    for state in per_locale.values():
        for note in state.notes:
            if note not in lines:
                lines.append(note)
        if state.stopped:
            lines.append(f"stopped: {state.stopped}")
    for note in session.sample_notes:
        lines.append(note)
    if session.sample_paths:
        lines.append("samples:")
        for path in session.sample_paths:
            lines.append(f"  {path}")
    lines.extend(_call_lines(session.calls))
    payload = {
        "action": "compare",
        "locales": {locale: len(ids) for locale, ids in sets.items()},
        "all_locales_intersection": len(shared),
        "union": len(union),
        "proof_sample": proof_path,
        "no_price_stock_currency": True,
    }
    return _finish(lines, payload, session)


def _do_search(session, host, url, locale, ids, max_depth, max_children, marker, brand_index):
    state = _do_walk(session, host, url, locale, max_depth, max_children, marker, brand_index, 15)
    lines = ["action: search_ids"]
    if session.mode_note:
        lines.append(session.mode_note)
    for pid in ids:
        loc = state.products.get(pid, "")
        if not loc:
            lines.append(f"product id {pid}: not found")
            continue
        langs = ", ".join(sorted(state.hreflang.get(pid) or [])) or "(none)"
        lines.append(f"product id {pid}: {loc}")
        lines.append(f"hreflang: {langs}")
    lines.append("sitemap XML carries no price, stock, or currency")
    if state.stopped:
        lines.append(f"stopped: {state.stopped}")
    lines.extend(_call_lines(session.calls))
    payload = {
        "action": "search_ids",
        "found": {pid: state.products.get(pid, "") for pid in ids},
    }
    return _finish(lines, payload, session)


def _do_list(repo_root, slug):
    directory = _sample_dir(repo_root, slug)
    if not directory.is_dir():
        return (
            f"action: list\nslug: {slug}\n"
            "no samples yet: directory does not exist\ncount: 0\n"
        )
    files = sorted(path for path in directory.iterdir() if path.is_file())
    lines = [f"action: list", f"slug: {slug}", f"directory: {directory.resolve()}"]
    for path in files:
        lines.append(f"- {path.name} ({path.stat().st_size} bytes)")
    lines.append(f"count: {len(files)}")
    return "\n".join(lines) + "\n"


def _prepare_save(repo_root, slug, host, url, save):
    if not save:
        return None
    root = Path(repo_root).expanduser()
    if not root.is_dir():
        _fail(f"repo_root is not a directory: {repo_root}")
    token = _derive_slug(host, url, slug)
    directory = _sample_dir(root, token)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _run(
    action,
    url=None,
    host=None,
    slug=None,
    repo_root=None,
    impersonate=None,
    impersonate_list=None,
    product_marker=None,
    brand_segment_index=None,
    max_depth=None,
    max_children=None,
    concurrency=None,
    timeout=None,
    locales=None,
    locale_template=None,
    product_ids=None,
    product_id=None,
    locale=None,
    save=None,
    top=None,
    notes=None,
):
    action = str(action or "").strip().lower()
    if action not in _ACTIONS:
        _fail("action must be one of: " + ", ".join(_ACTIONS))
    repo = repo_root or _DEFAULT_REPO
    timeout_s = _as_float(timeout, 60, 0, 600, "timeout")
    depth = _as_int(max_depth, 2, 0, 6, "max_depth")
    child_cap = _as_int(max_children, 500, 1, 5000, "max_children")
    workers = _as_int(concurrency, 6, 1, 16, "concurrency")
    top_n = _as_int(top, 15, 1, 200, "top")
    brand_index = None
    if brand_segment_index is not None and brand_segment_index != "":
        brand_index = _as_int(brand_segment_index, 0, 0, 40, "brand_segment_index")
    marker = str(product_marker).strip() if product_marker else ""
    locale_token = str(locale).strip().lower() if locale else ""
    impersonate_name = str(impersonate).strip() if impersonate else "chrome131"
    extras = _as_list(impersonate_list)
    clean_host = _clean_host(host) if host else ""
    explicit = _check_url(url) if url else ""
    if action == "list":
        token = _derive_slug(clean_host, explicit, slug)
        return _do_list(repo, token)
    default_save = action in {"walk", "compare"}
    do_save = _as_bool(save, default_save)
    save_dir = _prepare_save(repo, slug, clean_host, explicit, do_save)
    session = _Session(timeout_s, impersonate_name, extras, workers, save_dir)
    if action == "access":
        if not clean_host and not explicit:
            _fail("access requires url or host")
        text = _access(session, clean_host, explicit, locale_token, timeout_s, impersonate_name, extras)
    elif action == "walk":
        if not clean_host and not explicit:
            _fail("walk requires url or host")
        state = _do_walk(
            session, clean_host, explicit, locale_token, depth, child_cap, marker, brand_index, top_n
        )
        extra = [f"notes: {notes}"] if notes else None
        text = _summarize_walk("walk", state, session, top_n, extra)
    elif action == "compare":
        locale_list = _as_list(locales)
        if len(locale_list) < 2:
            _fail("compare requires locales (at least two, e.g. en-gb, en-us)")
        if locale_template:
            template = str(locale_template)
        elif explicit and "{locale}" in explicit:
            template = explicit
        elif clean_host:
            template = f"https://{clean_host}/sitemap_{{locale}}.xml"
        else:
            _fail("compare requires locale_template, a url containing {locale}, or host")
            template = ""
        if "{locale}" not in template:
            _fail("locale_template must contain {locale}")
        text = _do_compare(
            session, clean_host, locale_list, template, depth, child_cap, marker, brand_index, top_n
        )
    else:
        ids = _as_list(product_ids)
        if product_id:
            ids = [str(product_id).strip(), *ids]
        ids = [item for item in ids if item]
        if not ids:
            _fail("search_ids requires product_id or product_ids")
        if not clean_host and not explicit:
            _fail("search_ids requires url or host")
        text = _do_search(
            session, clean_host, explicit, locale_token, ids, depth, child_cap, marker, brand_index
        )
    if notes and action != "walk":
        text = f"notes: {notes}\n" + text
    return text


def _sitemap_recon(
    action,
    url=None,
    host=None,
    slug=None,
    repo_root=None,
    impersonate=None,
    impersonate_list=None,
    product_marker=None,
    brand_segment_index=None,
    max_depth=None,
    max_children=None,
    concurrency=None,
    timeout=None,
    locales=None,
    locale_template=None,
    product_ids=None,
    product_id=None,
    locale=None,
    save=None,
    top=None,
    notes=None,
):
    try:
        return _run(
            action,
            url=url,
            host=host,
            slug=slug,
            repo_root=repo_root,
            impersonate=impersonate,
            impersonate_list=impersonate_list,
            product_marker=product_marker,
            brand_segment_index=brand_segment_index,
            max_depth=max_depth,
            max_children=max_children,
            concurrency=concurrency,
            timeout=timeout,
            locales=locales,
            locale_template=locale_template,
            product_ids=product_ids,
            product_id=product_id,
            locale=locale,
            save=save,
            top=top,
            notes=notes,
        )
    except _ToolError as exc:
        return str(exc)
    except Exception as exc:
        return f"error: {type(exc).__name__}: {exc}"


_DESCRIPTION = (
    "Walk and analyse a storefront's XML sitemap tree browserlessly for Acme Reports "
    "brand recon, and establish the sitemap's access posture. Use during any "
    "reverse-engineering recon pass when a storefront exposes sitemap.xml / "
    "sitemap_index.xml / sitemap_<locale>.xml, to enumerate its catalogue over "
    "plain HTTP instead of driving a browser: it follows sitemapindex -> child "
    "sitemaps, extracts product URLs, derives the product join key, the per-product "
    "brand segment, the category inventory, and (when the sitemaps carry xhtml:link "
    "hreflang alternates) each product's per-market availability list; it can also "
    "compare two locales' product-id sets and pull a raw same-product two-market "
    "proof pair. Also tests whether robots.txt and the sitemap tree answer plain "
    "HTTP, curl_cffi Chrome impersonation, or need a browser. Saves trimmed + "
    "gzipped raw samples into docs/brands/samples/<slug>/ with a REQUESTS.txt "
    "manifest, and can scaffold/append findings."
)

register(
    Tool(
        name="sitemap_recon",
        # Sample names are claim-then-write, and a walk shares one session mode.
        parallel_safe=False,
        description=_DESCRIPTION,
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_ACTIONS),
                    "description": (
                        "access (probe robots.txt and the sitemap tree first), "
                        "walk (enumerate a sitemap index or locale sitemap), "
                        "compare (product-id sets across locales plus a proof pair), "
                        "search_ids (locate ids and their hreflang set), "
                        "list (samples already saved for a slug)."
                    ),
                },
                "url": {
                    "type": "string",
                    "description": (
                        "Absolute sitemap URL (index or sitemap_<locale>.xml). "
                        "Required for walk/access/search_ids when host is omitted. "
                        "For compare, a template containing {locale}."
                    ),
                },
                "host": {
                    "type": "string",
                    "description": (
                        "Storefront host, e.g. www.net-a-porter.com. Used when url "
                        "is omitted: robots.txt Sitemap: lines, else /sitemap.xml."
                    ),
                },
                "slug": {
                    "type": "string",
                    "description": (
                        "Sample directory name under docs/brands/samples/. "
                        "Required for list. Defaults to the host's first label."
                    ),
                },
                "repo_root": {
                    "type": "string",
                    "description": f"Acme Reports repo. Default {_DEFAULT_REPO}.",
                },
                "locale": {
                    "type": "string",
                    "description": (
                        "Walk only child sitemaps for this locale, e.g. en-gb. "
                        "Omit to walk the whole tree."
                    ),
                },
                "locales": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "compare: two or more locale codes, e.g. ['en-gb','en-us'].",
                },
                "locale_template": {
                    "type": "string",
                    "description": (
                        "compare: URL template containing {locale}, "
                        "e.g. https://host/sitemap_{locale}.xml. "
                        "Defaults to https://<host>/sitemap_{locale}.xml."
                    ),
                },
                "product_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "search_ids: product ids to locate in the tree.",
                },
                "product_id": {
                    "type": "string",
                    "description": "search_ids: a single product id. Same as one entry of product_ids.",
                },
                "product_marker": {
                    "type": "string",
                    "description": (
                        "Path fragment that marks a product URL. Default auto-detects "
                        "/product/ then /shop/product/."
                    ),
                },
                "brand_segment_index": {
                    "type": "integer",
                    "description": (
                        "Zero-based path segment used as the brand. "
                        "Default: the segment immediately after the product marker."
                    ),
                },
                "impersonate": {
                    "type": "string",
                    "description": "curl_cffi impersonation target. Default chrome131.",
                },
                "impersonate_list": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Extra curl_cffi impersonation targets tried after impersonate.",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "How deep to follow sitemapindex children. Default 2.",
                },
                "max_children": {
                    "type": "integer",
                    "description": "Maximum child sitemap files to fetch. Default 500.",
                },
                "concurrency": {
                    "type": "integer",
                    "description": "Parallel child fetches. Default 6.",
                },
                "timeout": {
                    "type": "number",
                    "description": "Per-request timeout in seconds. Default 60.",
                },
                "save": {
                    "type": "boolean",
                    "description": (
                        "Write trimmed body, headers, and gzipped raw samples. "
                        "Default true for walk and compare, false otherwise."
                    ),
                },
                "top": {
                    "type": "integer",
                    "description": "How many brands to list in the summary. Default 15.",
                },
                "notes": {
                    "type": "string",
                    "description": "Free text appended to the findings summary.",
                },
            },
            "required": ["action"],
        },
        handler=_sitemap_recon,
    )
)
