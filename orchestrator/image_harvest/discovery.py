"""Name / category / topic seeded discovery for image harvest.

Expands seeds via free public Wikipedia + Wikimedia Commons APIs (no API
key) into page URLs that are enqueued into the normal harvest frontier.
Respects the same politeness budget (1 req/s, robots via the fetch layer
when pages are later crawled). Does NOT scrape personal social profiles
or anything behind a login.

``IMAGE_HARVEST_THUMB_WIDTH`` (default 1280) controls Commons ``iiurlwidth``
and ``Special:FilePath?width=`` renditions so the frontier gets rendered
thumbnails instead of multi-MB originals.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import quote, unquote, urlparse

import requests

from . import fetch, filters, runner, store
from .extract import normalize_url

# Wikipedia REST search — more permissive fallback when action=query search 403s.
_WIKI_REST_TITLE = "https://en.wikipedia.org/w/rest.php/v1/search/title"
_WIKI_REST_PAGE = "https://en.wikipedia.org/w/rest.php/v1/search/page"

# Built-in default seeds — heavy on Indian people/categories + global portraits.
DEFAULT_NAMES: tuple[str, ...] = (
    "A. R. Rahman",
    "Mary Kom",
    "Sachin Tendulkar",
    "A. P. J. Abdul Kalam",
    "Indira Gandhi",
    "Rabindranath Tagore",
    "M. S. Subbulakshmi",
    "Lata Mangeshkar",
    "Satyajit Ray",
    "Ratan Tata",
    "Kalpana Chawla",
    "P. V. Sindhu",
    "Virat Kohli",
    "Sania Mirza",
    "A. R. Kardar",
    "Nelson Mandela",
    "Marie Curie",
    "Malala Yousafzai",
)

DEFAULT_CATEGORIES: tuple[str, ...] = (
    "Category:Portrait photographs",
    "Category:People of India",
    "Category:Indian film actresses",
    "Category:Indian film actors",
    "Category:Indian women politicians",
    "Category:Indian politicians",
    "Category:Indian classical musicians",
    "Category:Indian cricketers",
    "Category:Nobel laureates",
    "Category:Heads of state",
)

# ── Broad, no-name-required, no-notability-filter category pool ───────
# General Indian population imagery: ordinary people, not just celebrities.
# Commons has deep place + occupation/activity category trees; these seed
# ``expand_seeds(categories=..., max_depth>=1)`` which walks subcategories
# too, so each root here fans out into many more. Some of these categories
# may not exist on Commons for every place/term — that is harmless: a
# missing category simply returns zero members (see ``_commons_category_members``)
# and the crawl moves on to the next seed.
INDIA_STATES_UTS: tuple[str, ...] = (
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh",
    "Goa", "Gujarat", "Haryana", "Himachal Pradesh", "Jharkhand", "Karnataka",
    "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya",
    "Mizoram", "Nagaland", "Odisha", "Punjab, India", "Rajasthan", "Sikkim",
    "Tamil Nadu", "Telangana", "Tripura", "Uttar Pradesh", "Uttarakhand",
    "West Bengal", "Delhi", "Jammu and Kashmir", "Ladakh", "Puducherry",
    "Chandigarh", "Andaman and Nicobar Islands",
)

INDIA_CITIES: tuple[str, ...] = (
    "Mumbai", "Delhi", "Bangalore", "Chennai", "Kolkata", "Hyderabad",
    "Pune", "Ahmedabad", "Jaipur", "Lucknow", "Surat", "Varanasi", "Agra",
    "Amritsar", "Kanpur", "Nagpur", "Indore", "Bhopal", "Patna", "Vadodara",
    "Ludhiana", "Coimbatore", "Kochi", "Visakhapatnam", "Nashik", "Madurai",
    "Meerut", "Rajkot", "Guwahati", "Chandigarh", "Thiruvananthapuram",
    "Bhubaneswar", "Mysore", "Jodhpur", "Ranchi", "Raipur", "Dehradun",
    "Shimla", "Srinagar", "Udaipur",
)

INDIA_OCCUPATION_ACTIVITY: tuple[str, ...] = (
    "Farmers of India", "Farmers in India", "Fishermen of India",
    "Fishing in India", "Weavers of India", "Potters of India",
    "Textile industry in India", "Handicrafts of India",
    "Tea plantations in India", "Tea pickers", "Agriculture in India",
    "Street vendors in India", "Markets in India", "Bazaars in India",
    "Street food in India", "Street photography in India",
    "Vendors in India", "Craftspeople of India", "Artisans of India",
    "Blacksmiths", "Carpenters", "Construction workers",
    "Labour in India", "Working class culture in India",
    "Rural life in India", "Villages in India", "Slums in India",
    "Urban culture in India", "Daily life in India",
    "Education in India", "Schoolchildren in India", "Schools in India",
    "Universities in India", "Students of India", "Teachers of India",
    "Healthcare in India", "Hospitals in India", "Nurses of India",
    "Doctors of India", "Public transport in India", "Railway stations in India",
    "Indian Railways", "Auto rickshaws in India", "Bus stations in India",
    "Temples in India", "Pilgrimage in India", "Pilgrims",
    "Religious festivals in India", "Festivals in India",
    "Weddings in India", "Indian wedding traditions",
    "Diwali", "Holi", "Durga Puja", "Ganesh Chaturthi", "Pongal", "Onam",
    "Eid al-Fitr in India", "Christmas in India", "Kumbh Mela",
    "Crowds in India", "Elections in India", "Protests in India",
    "Sports in India", "Cricket in India", "Kabaddi", "Wrestling in India",
    "Yoga in India", "Dance of India", "Folk dances of India",
    "Musicians of India", "Street musicians", "Traditional occupations of India",
    "Tribal people of India", "Indigenous peoples of India",
    "Women of India", "Men of India", "Children of India",
    "Elderly people of India", "Families of India",
    "Portraits of people of India", "People by state of India",
    "People by city in India",
)

# Hosts that either serve no image content at all (donation/stats/policy
# pages) or exist purely for site infrastructure — enqueuing them just
# burns per-host page budget that could go toward real photo content.
BLOCKED_HOSTS: frozenset[str] = frozenset(
    {
        "donate.wikimedia.org",
        "foundation.wikimedia.org",
        "wikimediafoundation.org",
        "pageviews.wmcloud.org",
        "stats.wikimedia.org",
        "analytics.wikimedia.org",
        "phabricator.wikimedia.org",
        "gerrit.wikimedia.org",
        "wikitech.wikimedia.org",
        "office.wikimedia.org",
        "meta.wikimedia.org",
        "outreach.wikimedia.org",
        "wikimediafoundation.wufoo.com",
    }
)


def _extra_blocked_hosts() -> frozenset[str]:
    raw = (os.environ.get("IMAGE_HARVEST_BLOCKED_HOSTS") or "").strip()
    if not raw:
        return frozenset()
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


def is_blocked_host(host_or_url: str) -> bool:
    """True for hosts that never yield photo content (donation/stats/infra pages)."""
    raw = (host_or_url or "").strip()
    if not raw:
        return False
    host = (urlparse(raw).hostname or raw).lower() if "://" in raw else raw.lower()
    if not host:
        return False
    if host in BLOCKED_HOSTS or host in _extra_blocked_hosts():
        return True
    return False


def default_broad_categories() -> list[str]:
    """The full broad pool: root categories + every state/city/occupation seed."""
    out: list[str] = list(DEFAULT_CATEGORIES)
    for state in INDIA_STATES_UTS:
        out.append(f"Category:People of {state}")
    for city in INDIA_CITIES:
        out.append(f"Category:People of {city}")
    for term in INDIA_OCCUPATION_ACTIVITY:
        out.append(f"Category:{term}")
    # Dedup while preserving order.
    seen: set[str] = set()
    uniq: list[str] = []
    for c in out:
        k = c.casefold()
        if k in seen:
            continue
        seen.add(k)
        uniq.append(c)
    return uniq

_WIKI_API = "https://en.wikipedia.org/w/api.php"
_COMMONS_API = "https://commons.wikimedia.org/w/api.php"

# Only enqueue real image files — skip audio/video/pdf/svg chrome.
_IMAGE_FILE_EXTS = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".gif"}
)
_NON_IMAGE_FILE_EXTS = frozenset(
    {
        ".ogg",
        ".oga",
        ".ogv",
        ".mp3",
        ".mp4",
        ".webm",
        ".wav",
        ".flac",
        ".pdf",
        ".djvu",
        ".svg",
        ".svgz",
        ".stl",
        ".mid",
        ".midi",
        ".xcf",
        ".opus",
    }
)
_JUNK_FILE_NAME_RE = re.compile(
    r"(?:"
    r"\blogo\b|commons[-_]?logo|wikimedia[-_]?logo|wikipedia[-_]?logo|"
    r"\bsignature\b|[-_]sign(?:ature)?\b|"
    r"\bfavicon\b|wordmark|brandmark|"
    r"icon[-_]?(?:set)?\b|spacer|placeholder|pixel\.gif"
    r")",
    re.IGNORECASE,
)

HttpGet = Callable[[str, dict], dict]


def _file_title_ext(title: str) -> str:
    """Extension of a Commons ``File:…`` title or URL path, lowercased."""
    raw = (title or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        path = unquote(urlparse(raw).path or "")
        name = path.rsplit("/", 1)[-1]
    else:
        name = raw
        if name.lower().startswith("file:"):
            name = name.split(":", 1)[1]
        name = unquote(name.replace(" ", "_"))
    if "." not in name:
        return ""
    return "." + name.rsplit(".", 1)[-1].lower()


def is_plausible_image_file(title_or_url: str) -> bool:
    """True when a Commons File: title / URL looks like a real photograph/image.

    Rejects audio/video/pdf/svg and logo/signature-ish names at enqueue time
    so junk never enters the frontier. Also applies the furniture filename
    filter when available.
    """
    raw = (title_or_url or "").strip()
    if not raw:
        return False
    ext = _file_title_ext(raw)
    if ext in _NON_IMAGE_FILE_EXTS:
        return False
    if ext and ext not in _IMAGE_FILE_EXTS:
        return False
    # Name without scheme for pattern checks.
    name = raw
    if "://" in raw:
        name = unquote(urlparse(raw).path or "")
    if name.lower().startswith("file:"):
        name = name.split(":", 1)[1]
    name = name.replace("_", " ")
    if _JUNK_FILE_NAME_RE.search(name):
        return False
    # Reuse furniture helpers (logo/sprite/icon tokens) when they apply.
    try:
        from .extract import ImageCandidate

        cand = ImageCandidate(
            image_url=raw if "://" in raw else f"https://commons.wikimedia.org/wiki/File:{name}",
            source_kind="img",
            alt="",
            title=name,
        )
        drop = filters.drop_reason_metadata(cand)
        if drop is not None and drop.reason in (
            "furniture_filename",
            "furniture_text",
            "excluded_kind",
        ):
            return False
    except Exception:
        pass
    # Bare File: titles with no extension — only accept if imageinfo later
    # supplies a real image URL; treat as not-yet-known here.
    if not ext:
        return False
    return True


def thumb_width() -> int:
    """Rendered Commons/Openverse width. ``IMAGE_HARVEST_THUMB_WIDTH`` (default 1280)."""
    return max(64, min(_env_int("IMAGE_HARVEST_THUMB_WIDTH", 1280), 4096))


def _wikimedia_image_host(host: str) -> bool:
    """True for hosts that serve Commons file bytes (upload or thumb CDN)."""
    h = (host or "").lower()
    return h in ("upload.wikimedia.org", "thumb.wikimedia.org") or h.endswith(
        ".upload.wikimedia.org"
    )


def commons_filepath_url(title_or_filename: str, *, width: int | None = None) -> str:
    """Build ``Special:FilePath/<name>?width=N`` — Commons renders a thumbnail.

    Prefer this over a raw multi-MB original when imageinfo has no ``thumburl``.
    """
    raw = (title_or_filename or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        path = unquote(urlparse(raw).path or "")
        # Special:FilePath/<name> or …/commons/…/Name.jpg
        if "Special:FilePath/" in path or "special:filepath/" in path.lower():
            raw = path.split("FilePath/", 1)[-1].split("filepath/", 1)[-1]
        else:
            raw = path.rsplit("/", 1)[-1]
            # Drop a 1280px- prefix if we landed on a thumb basename.
            for prefix in (
                "1280px-",
                "1024px-",
                "800px-",
                "640px-",
                "320px-",
            ):
                if raw.startswith(prefix):
                    raw = raw[len(prefix) :]
                    break
    if raw.lower().startswith("file:"):
        raw = raw.split(":", 1)[1]
    raw = raw.replace(" ", "_")
    if not raw:
        return ""
    w = int(width) if width is not None else thumb_width()
    return (
        "https://commons.wikimedia.org/wiki/Special:FilePath/"
        + quote(raw, safe="")
        + f"?width={w}"
    )


def direct_upload_url(
    imageinfo: dict | None, *, thumb_width: int | None = None
) -> str:
    """Prefer a rendered Commons thumbnail URL from imageinfo.

    Callers should request ``iiurlwidth`` (see ``_commons_file_info``) so
    ``thumburl`` is populated. Prefers ``thumburl`` (often on
    ``thumb.wikimedia.org`` or ``…/thumb/…/Npx-…``) over the full ``url``
    original. Accepts both upload and thumb CDN hosts — an upload-only
    host check used to drop thumb CDN URLs and enqueue multi-MB originals.

    ``thumb_width`` is accepted for call-site clarity; the rendered size is
    whatever the API put in ``thumburl`` (driven by ``iiurlwidth``).
    """
    if not imageinfo:
        return ""
    # thumb_width is unused here — size lives in thumburl from iiurlwidth.
    if thumb_width is None:
        pass
    thumb = (imageinfo.get("thumburl") or "").strip()
    url = (imageinfo.get("url") or "").strip()
    for candidate in (thumb, url):
        if not candidate:
            continue
        host = (urlparse(candidate).hostname or "").lower()
        if _wikimedia_image_host(host) and is_plausible_image_file(candidate):
            return candidate
    return ""


@dataclass
class DiscoveryHit:
    url: str
    seed: str
    source: str  # wikipedia | commons
    kind: str = "page"  # page | file | category
    title: str = ""
    seed_category: str = ""  # category seed that led here (empty for name seeds)
    license: str = ""
    attribution: str = ""
    creator: str = ""
    credit: str = ""


@dataclass
class DiscoveryResult:
    hits: list[DiscoveryHit] = field(default_factory=list)
    pages_fetched: int = 0
    errors: list[str] = field(default_factory=list)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def discovery_rps() -> float:
    raw = os.environ.get("IMAGE_HARVEST_DISCOVERY_RPS")
    if raw is None or raw.strip() == "":
        return 1.0
    try:
        return max(0.1, float(raw))
    except ValueError:
        return 1.0


class _RateLimitedSession:
    """Polite Wikimedia API client: same UA as the crawler, ~1 req/s, retries.

    ``requests.Session`` ships with ``User-Agent: python-requests/...``, which
    Wikimedia rejects with 403. Always *assign* our crawler UA (never
    ``setdefault``) and send ``Accept: application/json``.
    """

    def __init__(
        self,
        rps: float | None = None,
        session: requests.Session | None = None,
        *,
        sleeper: Callable[[float], None] | None = None,
        max_attempts: int | None = None,
    ):
        self.rps = rps if rps is not None else discovery_rps()
        self._session = session or requests.Session()
        self._sleep = sleeper or time.sleep
        self._max_attempts = (
            max_attempts if max_attempts is not None else max(1, fetch.max_retries())
        )
        # Overwrite the library default UA — setdefault would leave python-requests.
        self._session.headers["User-Agent"] = fetch.user_agent()
        self._session.headers["Accept"] = "application/json"
        self._session.headers.setdefault("Accept-Encoding", "gzip, deflate")
        self._last = 0.0

    def _pace(self) -> None:
        gap = 1.0 / self.rps if self.rps > 0 else 0.0
        now = time.monotonic()
        wait = self._last + gap - now
        if wait > 0:
            self._sleep(wait)

    def get_json(self, url: str, params: dict) -> dict:
        """GET JSON with pacing + bounded retry on 403/429/5xx (Retry-After aware)."""
        last_exc: Exception | None = None
        for attempt in range(self._max_attempts):
            self._pace()
            try:
                resp = self._session.get(
                    url,
                    params=params,
                    timeout=(fetch.connect_timeout(), fetch.read_timeout()),
                    headers={
                        "User-Agent": fetch.user_agent(),
                        "Accept": "application/json",
                    },
                )
            except requests.RequestException as exc:
                self._last = time.monotonic()
                last_exc = exc
                self._sleep(fetch._backoff(attempt))
                continue
            self._last = time.monotonic()
            code = resp.status_code
            if code in (403, 429) or code >= 500:
                retry_after = fetch._parse_retry_after(resp.headers.get("Retry-After"))
                wait = (
                    retry_after
                    if retry_after is not None
                    else fetch._backoff(attempt)
                )
                last_exc = requests.HTTPError(
                    f"{code} Client Error: {resp.reason} for url: {resp.url}",
                    response=resp,
                )
                self._sleep(wait)
                continue
            try:
                resp.raise_for_status()
            except requests.HTTPError:
                # Non-retryable 4xx (other than 403, already handled).
                raise
            try:
                return resp.json()
            except ValueError as exc:
                raise requests.HTTPError(
                    f"invalid JSON from {resp.url}: {exc}", response=resp
                ) from exc
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"discovery GET failed after {self._max_attempts} attempts: {url}")

    def get_json_once(
        self, url: str, params: dict, *, timeout: tuple[float, float] | None = None
    ) -> dict:
        """Single-attempt GET JSON — NO retry/backoff, paced like ``get_json``.

        For optional "bonus" sources (open-image APIs that may be dead/
        unreachable, per ``open_sources.py``) that must never storm-retry
        against a downed host or stall the crawl waiting out the full
        Wikimedia-tuned connect/read timeout. Raises on failure — callers
        wrap this in their own try/except, same as every other source fn.
        """
        self._pace()
        resp = self._session.get(
            url,
            params=params,
            timeout=timeout or (fetch.connect_timeout(), fetch.read_timeout()),
            headers={"User-Agent": fetch.user_agent(), "Accept": "application/json"},
        )
        self._last = time.monotonic()
        resp.raise_for_status()
        return resp.json()


def _norm_category(name: str) -> str:
    n = (name or "").strip()
    if not n:
        return ""
    if not n.lower().startswith("category:"):
        n = "Category:" + n
    return n.replace("_", " ")


def _titles_from_wiki_search_payload(data: dict) -> list[str]:
    return [
        r["title"]
        for r in (data.get("query") or {}).get("search") or []
        if r.get("title")
    ]


def _titles_from_rest_search(data: dict) -> list[str]:
    """Wikipedia REST ``/search/title`` or ``/search/page`` → title list."""
    out: list[str] = []
    for p in data.get("pages") or []:
        title = (p.get("title") or "").strip()
        if not title:
            key = (p.get("key") or "").strip()
            title = key.replace("_", " ") if key else ""
        if title:
            out.append(title)
    return out


def _wiki_search(session: _RateLimitedSession, query: str, limit: int = 5) -> list[str]:
    """Resolve a person/topic name to Wikipedia article titles.

    Tries MediaWiki ``list=search``, then REST title/page search. Raises only
    when every path errors — empty results return ``[]`` (caller may enqueue a
    direct article URL guess). Per-seed callers catch so one failure never
    aborts the whole discovery run.
    """
    last_exc: Exception | None = None
    saw_success = False

    try:
        data = session.get_json(
            _WIKI_API,
            {
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srlimit": limit,
                "srnamespace": 0,
                "format": "json",
            },
        )
        saw_success = True
        titles = _titles_from_wiki_search_payload(data)
        if titles:
            return titles
    except Exception as exc:
        last_exc = exc

    for rest_url in (_WIKI_REST_TITLE, _WIKI_REST_PAGE):
        try:
            data = session.get_json(rest_url, {"q": query, "limit": limit})
            saw_success = True
            titles = _titles_from_rest_search(data)
            if titles:
                return titles
        except Exception as exc:
            last_exc = exc

    if saw_success:
        return []
    if last_exc is not None:
        raise last_exc
    return []


def _wiki_page_images(
    session: _RateLimitedSession, titles: list[str]
) -> list[tuple[str, str]]:
    """Return list of (page_title, File:title) from prop=images."""
    if not titles:
        return []
    data = session.get_json(
        _WIKI_API,
        {
            "action": "query",
            "prop": "images",
            "titles": "|".join(titles[:10]),
            "imlimit": 50,
            "format": "json",
        },
    )
    out: list[tuple[str, str]] = []
    pages = (data.get("query") or {}).get("pages") or {}
    for page in pages.values():
        title = page.get("title") or ""
        for im in page.get("images") or []:
            ft = im.get("title") or ""
            if ft.lower().startswith("file:"):
                out.append((title, ft))
    return out


def _wiki_article_url(title: str) -> str:
    return "https://en.wikipedia.org/wiki/" + quote(title.replace(" ", "_"), safe=":_()/")


def _commons_file_url(title: str) -> str:
    return "https://commons.wikimedia.org/wiki/" + quote(
        title.replace(" ", "_"), safe=":_()/"
    )


def _extmetadata_value(meta: dict, key: str) -> str:
    """Commons imageinfo.extmetadata values are ``{value, source, hidden?}``."""
    if not meta:
        return ""
    entry = meta.get(key)
    if entry is None:
        return ""
    if isinstance(entry, dict):
        return str(entry.get("value") or "").strip()
    return str(entry).strip()


def _license_fields_from_page(page: dict) -> dict[str, str]:
    """Pull LicenseShortName / Artist / Credit from Commons imageinfo."""
    infos = page.get("imageinfo") or []
    if not infos:
        return {}
    info0 = infos[0]
    meta = info0.get("extmetadata") or {}
    license_name = _extmetadata_value(meta, "LicenseShortName") or _extmetadata_value(
        meta, "License"
    )
    artist = _extmetadata_value(meta, "Artist")
    credit = _extmetadata_value(meta, "Credit")
    # Strip trivial HTML from Artist/Credit (Commons often wraps in <a>).
    import re as _re

    def _strip_html(s: str) -> str:
        return _re.sub(r"<[^>]+>", "", s).strip()

    artist = _strip_html(artist)[:500]
    credit = _strip_html(credit)[:500]
    attribution = ""
    if _extmetadata_value(meta, "AttributionRequired").lower() in ("true", "1", "yes"):
        attribution = credit or artist or license_name
    out = {
        "license": license_name[:200] if license_name else "",
        "creator": artist,
        "credit": credit,
        "attribution": attribution[:500] if attribution else "",
    }
    # Keep raw imageinfo so callers can pick upload.wikimedia.org URLs.
    out["_imageinfo"] = info0  # type: ignore[assignment]
    return out


def _commons_file_info(session: _RateLimitedSession, titles: list[str]) -> dict[str, dict]:
    """Map File:title → license fields (+ imageinfo) via prop=imageinfo."""
    if not titles:
        return {}
    # Drop non-image File: titles before the API round-trip.
    titles = [t for t in titles if is_plausible_image_file(t)]
    if not titles:
        return {}
    data = session.get_json(
        _COMMONS_API,
        {
            "action": "query",
            "titles": "|".join(titles[:10]),
            "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata",
            "iiurlwidth": thumb_width(),
            "format": "json",
        },
    )
    out: dict[str, dict] = {}
    for page in ((data.get("query") or {}).get("pages") or {}).values():
        title = page.get("title") or ""
        if title:
            out[title] = _license_fields_from_page(page)
    return out


def _commons_category_members(
    session: _RateLimitedSession,
    category: str,
    *,
    limit: int = 40,
    cmtype: str = "file|subcat",
) -> list[dict]:
    data = session.get_json(
        _COMMONS_API,
        {
            "action": "query",
            "generator": "categorymembers",
            "gcmtitle": category,
            "gcmtype": cmtype,
            "gcmlimit": min(50, max(1, limit)),
            "prop": "imageinfo|info",
            "iiprop": "url|size|mime|extmetadata",
            "iiurlwidth": thumb_width(),
            "inprop": "url",
            "format": "json",
        },
    )
    pages = (data.get("query") or {}).get("pages") or {}
    return list(pages.values())


def expand_seeds(
    *,
    names: list[str] | None = None,
    categories: list[str] | None = None,
    max_pages: int = 100,
    max_depth: int = 1,
    use_defaults: bool = False,
    http_get: HttpGet | None = None,
) -> DiscoveryResult:
    """Expand names/categories into DiscoveryHit page URLs (bounded)."""
    result = DiscoveryResult()
    name_list = [n.strip() for n in (names or []) if n and str(n).strip()]
    cat_list = [_norm_category(c) for c in (categories or []) if c and str(c).strip()]
    cat_list = [c for c in cat_list if c]
    if use_defaults or (not name_list and not cat_list):
        for n in DEFAULT_NAMES:
            if n not in name_list:
                name_list.append(n)
        for c in DEFAULT_CATEGORIES:
            nc = _norm_category(c)
            if nc not in cat_list:
                cat_list.append(nc)

    max_pages = max(1, min(int(max_pages or 100), _env_int("IMAGE_HARVEST_DISCOVERY_MAX_PAGES", 500)))
    max_depth = max(0, min(int(max_depth if max_depth is not None else 1), 3))

    if http_get is not None:
        # Test seam: wrap a plain callable as the session.get_json.
        class _Stub:
            def get_json(self, url: str, params: dict) -> dict:
                return http_get(url, params)

        session: Any = _Stub()
    else:
        session = _RateLimitedSession()

    seen_urls: set[str] = set()

    def _add(hit: DiscoveryHit) -> bool:
        if len(result.hits) >= max_pages:
            return False
        n = normalize_url(hit.url) or hit.url
        if not n or n in seen_urls:
            return True
        if is_blocked_host(n):
            return True
        seen_urls.add(n)
        hit.url = n
        result.hits.append(hit)
        return len(result.hits) < max_pages

    # Names → Wikipedia search → article pages (+ their File: pages lightly).
    for name in name_list:
        if len(result.hits) >= max_pages:
            break
        try:
            titles = _wiki_search(session, name, limit=3)
            result.pages_fetched += 1
        except Exception as exc:
            result.errors.append(f"wiki search {name!r}: {exc}")
            continue
        if not titles:
            # Still enqueue a direct article URL guess.
            _add(
                DiscoveryHit(
                    url=_wiki_article_url(name),
                    seed=name,
                    source="wikipedia",
                    kind="page",
                    title=name,
                )
            )
            continue
        for title in titles:
            if not _add(
                DiscoveryHit(
                    url=_wiki_article_url(title),
                    seed=name,
                    source="wikipedia",
                    kind="page",
                    title=title,
                )
            ):
                break
        try:
            files = _wiki_page_images(session, titles[:2])
            result.pages_fetched += 1
            file_titles = [ft for _p, ft in files[:8]]
            lic_map: dict[str, dict] = {}
            try:
                lic_map = _commons_file_info(session, file_titles)
                result.pages_fetched += 1
            except Exception as exc:
                result.errors.append(f"commons meta {name!r}: {exc}")
            for _page, ftitle in files[:8]:
                if not is_plausible_image_file(ftitle):
                    continue
                meta = lic_map.get(ftitle) or {}
                info = meta.get("_imageinfo") if isinstance(meta, dict) else None
                direct = direct_upload_url(info if isinstance(info, dict) else None)
                # Prefer a rendered thumb; Special:FilePath?width= beats a File: page.
                enqueue_url = (
                    direct
                    or commons_filepath_url(ftitle)
                    or _commons_file_url(ftitle)
                )
                if not _add(
                    DiscoveryHit(
                        url=enqueue_url,
                        seed=name,
                        source="commons",
                        kind="file",
                        title=ftitle,
                        license=meta.get("license") or "",
                        attribution=meta.get("attribution") or "",
                        creator=meta.get("creator") or "",
                        credit=meta.get("credit") or "",
                    )
                ):
                    break
        except Exception as exc:
            result.errors.append(f"wiki images {name!r}: {exc}")

    # Categories → Commons categorymembers (files + optional subcats).
    pending_cats: list[tuple[str, int, str]] = [
        (c, 0, c) for c in cat_list
    ]  # (category, depth, root_seed)
    seen_cats: set[str] = set()
    while pending_cats and len(result.hits) < max_pages:
        cat, depth, root = pending_cats.pop(0)
        key = cat.lower()
        if key in seen_cats:
            continue
        seen_cats.add(key)
        try:
            members = _commons_category_members(session, cat, limit=40)
            result.pages_fetched += 1
        except Exception as exc:
            result.errors.append(f"commons {cat!r}: {exc}")
            continue
        for page in members:
            title = page.get("title") or ""
            ns = page.get("ns")
            canonical = (page.get("canonicalurl") or page.get("fullurl") or "").strip()
            if ns == 14 or title.lower().startswith("category:"):
                if depth < max_depth:
                    pending_cats.append((_norm_category(title), depth + 1, root))
                continue
            if title.lower().startswith("file:") and not is_plausible_image_file(title):
                continue
            meta = _license_fields_from_page(page)
            info = meta.get("_imageinfo") if isinstance(meta, dict) else None
            direct = direct_upload_url(info if isinstance(info, dict) else None)
            url = (
                direct
                or (commons_filepath_url(title) if title.lower().startswith("file:") else "")
                or canonical
                or _commons_file_url(title)
            )
            # Drop non-image direct/canonical URLs that slipped through.
            if title.lower().startswith("file:") and not is_plausible_image_file(
                direct or title
            ):
                continue
            if not _add(
                DiscoveryHit(
                    url=url,
                    seed=root,
                    source="commons",
                    kind="file" if title.lower().startswith("file:") else "page",
                    title=title,
                    seed_category=root,
                    license=meta.get("license") or "",
                    attribution=meta.get("attribution") or "",
                    creator=meta.get("creator") or "",
                    credit=meta.get("credit") or "",
                )
            ):
                break

    return result


def harvest_discover(
    *,
    names: list[str] | None = None,
    categories: list[str] | None = None,
    names_file: str | None = None,
    focus: str | None = None,
    max_pages: int | None = None,
    max_depth: int | None = None,
    label: str | None = None,
    run_id: int | None = None,
    use_defaults: bool = False,
    http_get: HttpGet | None = None,
    storage=None,
    fetcher=None,
    run_now: bool = True,
) -> str:
    """Discover seed pages, enqueue into a harvest run, optionally run the frontier."""
    if names_file:
        try:
            text = open(os.path.expanduser(names_file), encoding="utf-8").read()
        except OSError as exc:
            return f"error: could not read names_file: {exc}"
        extra = [ln.strip() for ln in text.replace(",", "\n").splitlines() if ln.strip()]
        names = list(names or []) + extra

    if focus:
        os.environ["IMAGE_HARVEST_FOCUS"] = focus

    result = expand_seeds(
        names=names,
        categories=categories,
        max_pages=max_pages or _env_int("IMAGE_HARVEST_DISCOVERY_MAX_PAGES", 100),
        max_depth=max_depth if max_depth is not None else 1,
        use_defaults=use_defaults or (not names and not categories),
        http_get=http_get,
    )
    if not result.hits:
        err = "; ".join(result.errors[:3]) if result.errors else "no hits"
        return f"error: discovery produced no URLs ({err})"

    hr = runner.HarvestRunner(storage=storage, fetcher=fetcher)
    if run_id is None:
        # One representative seed for the runs row; full set goes through enqueue
        # with discovery provenance below.
        rid, err = hr.start_run(
            [result.hits[0].url],
            scope="page",
            label=label or "discover",
            max_pages_override=max_pages or len(result.hits),
            max_depth_override=0,
        )
        if err:
            return err
        assert rid is not None
        run_id = rid
    else:
        run = store.get_run(int(run_id))
        if run is None:
            return f"error: run #{run_id} not found (or database unavailable)"
        store.set_run_status(int(run_id), "running")

    batch_by_key: dict[tuple, list[tuple[str, int]]] = {}
    for hit in result.hits:
        key = (
            hit.seed or "",
            hit.seed_category or "",
            hit.source or "discover",
            hit.license or "",
            hit.attribution or "",
            hit.creator or "",
            hit.credit or "",
        )
        batch_by_key.setdefault(key, []).append((hit.url, 0))

    enqueued = 0
    for key, urls in batch_by_key.items():
        seed, seed_category, source, license_, attribution, creator, credit = key
        enqueued += store.enqueue_urls(
            int(run_id),
            urls,
            seed=seed or None,
            seed_category=seed_category or None,
            discovery_source=source,
            license=license_ or None,
            attribution=attribution or None,
            creator=creator or None,
            credit=credit or None,
        )

    n_names = len([n for n in (names or []) if n])
    n_cats = len([c for c in (categories or []) if c])
    summary = (
        f"Discovery enqueued {len(result.hits)} URL(s) "
        f"({enqueued} new frontier rows) into run #{run_id} "
        f"from {n_names or 'default'} name(s) / {n_cats or 'default'} categor(ies); "
        f"api_calls≈{result.pages_fetched}."
    )
    if result.errors:
        summary += f" Warnings: {'; '.join(result.errors[:3])}."

    if not run_now:
        return summary + " (not started — call resume_run to process)."

    stats = hr.run_until_done(int(run_id))
    from . import report

    return summary + " " + report.short_summary(stats, int(run_id), stats.get("report_path"))
