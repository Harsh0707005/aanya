"""Name → image search sources for the image-harvest seed loop.

Reuses discovery helpers (rate-limited session, image-file filters, Commons
imageinfo → rendered thumbnail URLs). Each network call is independently
try/except'd so one failing source never aborts the others.

Env knobs (shared with discovery / the name loop where noted):
- ``IMAGE_HARVEST_THUMB_WIDTH`` (default 1280) — Commons ``iiurlwidth`` /
  ``Special:FilePath?width=`` / preferred Openverse thumbnail size.
- ``IMAGE_HARVEST_NAME_HITS_PER_NAME`` (default 25) — cap on URLs kept per name.
- ``IMAGE_HARVEST_NAMESEARCH_SOURCES`` — comma list of source keys.
- ``IMAGE_HARVEST_SOURCE_TIMEOUT`` — per-request timeout seconds.
- ``IMAGE_HARVEST_ARCHIVE_ORG_ENABLED`` — opt-in Archive.org search.
- ``IMAGE_HARVEST_OPENVERSE_CLIENT_ID`` / ``_CLIENT_SECRET`` — optional auth.

Never scrapes Google/Bing Images or personal social-media profiles.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import quote, urlparse
from urllib.robotparser import RobotFileParser

from .. import credentials
from . import discovery, fetch, names
from .extract import normalize_url
from .namegen import NameSeed

_WIKIDATA_API = "https://www.wikidata.org/w/api.php"
_WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
_COMMONS_API = "https://commons.wikimedia.org/w/api.php"
_OPENVERSE_API = "https://api.openverse.org/v1/images/"
_OPENVERSE_TOKEN = "https://api.openverse.org/v1/auth_tokens/token/"
_ARCHIVE_SEARCH = "https://archive.org/advancedsearch.php"
_ARCHIVE_META = "https://archive.org/metadata/"

_INDIA_QID = "Q668"
_HUMAN_QID = "Q5"

# In-process caches.
_QID_CACHE: dict[str, str | None] = {}
_OPENVERSE_TOKEN_CACHE: dict[str, Any] = credentials.UserScopedCache()  # an owner's cached token must never serve another user
_ROBOTS_CACHE: dict[str, RobotFileParser | None] = {}

HttpSession = Any  # duck-typed: get_json(url, params) and optionally get(url, params)


@dataclass
class SourceHit:
    url: str
    source: str
    seed: str = ""
    person_name: str = ""
    qid: str = ""
    kind: str = "file"
    title: str = ""
    license: str = ""
    attribution: str = ""
    creator: str = ""
    credit: str = ""
    context: str = ""


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def namesearch_sources() -> list[str]:
    # "openverse" removed from the default 2026-09-13: live testing found
    # api.openverse.org unreachable (connection times out entirely, 0 bytes
    # from two different networks) — leaving it in the default would stall
    # EVERY name lookup, not just an occasional bonus call. The Wikimedia
    # Commons trio here remains the primary, reliable path; openverse's own
    # search function (still fail-fast, single-attempt — see
    # ``_session_get_json_once``) stays available via explicit override,
    # e.g. IMAGE_HARVEST_NAMESEARCH_SOURCES=commons_depicts,commons_search,wikipedia,openverse
    raw = (
        os.environ.get("IMAGE_HARVEST_NAMESEARCH_SOURCES")
        or "commons_depicts,commons_search,wikipedia"
    )
    return [p.strip() for p in raw.split(",") if p.strip()]


def hits_per_name_cap() -> int:
    return max(1, _env_int("IMAGE_HARVEST_NAME_HITS_PER_NAME", 25))


def source_timeout() -> float:
    return max(5.0, _env_float("IMAGE_HARVEST_SOURCE_TIMEOUT", 25.0))


def archive_org_enabled() -> bool:
    return _env_bool("IMAGE_HARVEST_ARCHIVE_ORG_ENABLED", False)


def _default_session(rps: float | None = None) -> discovery._RateLimitedSession:
    return discovery._RateLimitedSession(rps=rps)


def _ensure_session(
    session: HttpSession | None, *, rps: float | None = None
) -> HttpSession:
    """Use the caller's session, or build the module default when None."""
    return session if session is not None else _default_session(rps=rps)


def _session_get_json(session: HttpSession, url: str, params: dict | None = None) -> dict:
    """Call session.get_json if present, else session.get(...).json()."""
    params = params or {}
    if hasattr(session, "get_json"):
        return session.get_json(url, params)
    resp = session.get(url, params=params, timeout=source_timeout())
    if hasattr(resp, "json"):
        return resp.json()
    if isinstance(resp, dict):
        return resp
    raise TypeError("session.get must return a response with .json() or a dict")


def _session_get_json_once(
    session: HttpSession,
    url: str,
    params: dict | None = None,
    *,
    timeout: tuple[float, float] | None = None,
) -> dict:
    """Like ``_session_get_json``, but NEVER retries — for optional "bonus"
    sources (open-image APIs) that must fail fast when unreachable rather
    than storm-retry against a downed host. Prefers the session's own
    single-attempt method when it has one (the real, shared
    ``discovery._RateLimitedSession``); test doubles that only implement
    ``get_json``/``get`` already make one attempt, so they're used as-is."""
    params = params or {}
    once = getattr(session, "get_json_once", None)
    if callable(once):
        return once(url, params, timeout=timeout)
    if hasattr(session, "get_json"):
        return session.get_json(url, params)
    resp = session.get(url, params=params, timeout=timeout or fetch.bonus_source_timeout())
    if hasattr(resp, "json"):
        return resp.json()
    if isinstance(resp, dict):
        return resp
    raise TypeError("session.get must return a response with .json() or a dict")


def _session_get(
    session: HttpSession, url: str, params: dict | None = None, **kwargs: Any
) -> Any:
    """Raw GET for endpoints that need headers/status (Openverse rate limits)."""
    params = params or {}
    if hasattr(session, "get") and not isinstance(
        getattr(session, "get"), type(None)
    ):
        try:
            return session.get(url, params=params, timeout=source_timeout(), **kwargs)
        except TypeError:
            # Stub that only accepts (url, params).
            return session.get(url, params)
    # Fall back through get_json for hermetic stubs.
    return _session_get_json(session, url, params)


# ── robots ───────────────────────────────────────────────────────────


def robots_allows(host_or_url: str, *, ua: str | None = None) -> bool:
    """True when robots.txt allows our UA to fetch the URL/host.

    Fetches /robots.txt at most once per host (in-process cache). Fail CLOSED
    for page crawls only when robots is explicitly disallowing; missing/
    unreadable robots defaults to allow (same spirit as fetch.RobotsCache 404).
    """
    raw = (host_or_url or "").strip()
    if not raw:
        return True
    if "://" in raw:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
    else:
        host = raw.lower().split("/")[0]
        path = "/"
    if not host:
        return True
    if host in _ROBOTS_CACHE:
        rp = _ROBOTS_CACHE[host]
        if rp is None:
            return True
        return bool(rp.can_fetch(ua or fetch.user_agent(), path))

    rp = RobotFileParser()
    robots_url = f"https://{host}/robots.txt"
    try:
        import urllib.request

        req = urllib.request.Request(
            robots_url,
            headers={"User-Agent": ua or fetch.user_agent()},
        )
        with urllib.request.urlopen(req, timeout=min(10.0, source_timeout())) as resp:
            body = resp.read().decode("utf-8", "replace")
        rp.parse(body.splitlines())
        _ROBOTS_CACHE[host] = rp
        return bool(rp.can_fetch(ua or fetch.user_agent(), path))
    except Exception:
        # Unreachable / missing → allow (one request spent learning that).
        _ROBOTS_CACHE[host] = None
        return True


# ── Wikidata ─────────────────────────────────────────────────────────


def resolve_qid(session: HttpSession | None, name: str) -> str | None:
    """Resolve a personal name to a Wikidata QID (prefer P27=India humans).

    ``session=None`` falls back to ``_default_session()``. Internal errors
    (network, bad session, parse failures) return None WITHOUT poisoning the
    in-process cache — only a genuine empty/failed lookup is cached as a miss.
    """
    key = (name or "").strip().casefold()
    if not key:
        return None
    if key in _QID_CACHE:
        return _QID_CACHE[key]
    sess = _ensure_session(session)
    try:
        data = _session_get_json(
            sess,
            _WIKIDATA_API,
            {
                "action": "wbsearchentities",
                "search": name,
                "language": "en",
                "uselang": "en",
                "type": "item",
                "limit": 5,
                "format": "json",
            },
        )
    except Exception:
        # Do NOT cache — a transient/internal failure must not permanently
        # skip commons_depicts for this name in-process.
        return None

    hits = data.get("search") or []
    if not hits:
        _QID_CACHE[key] = None
        return None

    # Prefer an entity whose description mentions India / Indian, else first.
    chosen: str | None = None
    for h in hits:
        qid = (h.get("id") or "").strip()
        if not qid.startswith("Q"):
            continue
        desc = (h.get("description") or "").casefold()
        if "india" in desc or "indian" in desc:
            # Prefer human-ish descriptions.
            if any(
                t in desc
                for t in (
                    "politician",
                    "actor",
                    "actress",
                    "cricketer",
                    "singer",
                    "writer",
                    "scientist",
                    "athlete",
                    "player",
                    "minister",
                    "judge",
                    "journalist",
                    "businessperson",
                    "businessman",
                    "businesswoman",
                    "author",
                    "poet",
                    "musician",
                    "director",
                    "human",
                    "person",
                )
            ) or "indian" in desc:
                chosen = qid
                break
            if chosen is None:
                chosen = qid
    if chosen is None:
        chosen = (hits[0].get("id") or "").strip() or None
    # Cache real lookup outcomes only (including a genuine "no QID" miss).
    _QID_CACHE[key] = chosen
    return chosen


def _sparql_bindings(data: dict) -> list[dict]:
    return (data.get("results") or {}).get("bindings") or []


def _sparql_value(binding: dict, key: str) -> str:
    entry = binding.get(key) or {}
    return str(entry.get("value") or "").strip()


def _wikidata_humans_sparql(
    *,
    offset: int,
    limit: int,
    occupation_qid: str | None = None,
) -> str:
    """One SPARQL row = one person (subquery DISTINCT + outer GROUP BY).

    A flat ``SELECT ?p ?pLabel ?occLabel … LIMIT N`` fans out one row per
    occupation (and per alt-label binding), so ``LIMIT 8`` could collapse to a
    single human after Python de-dup. Inner ``SELECT DISTINCT ?p`` pages by
    person; the outer query aggregates occupations / image / alts.
    """
    occ_clause = ""
    if occupation_qid:
        occ_clause = f" ; wdt:P106 wd:{occupation_qid}"
    return f"""
SELECT ?p ?pLabel
       (GROUP_CONCAT(DISTINCT ?occLabel; SEPARATOR=", ") AS ?occupations)
       (SAMPLE(?image) AS ?image)
       (SAMPLE(?pAltLabel) AS ?pAltLabel)
WHERE {{
  {{
    SELECT DISTINCT ?p WHERE {{
      ?p wdt:P31 wd:{_HUMAN_QID} ;
         wdt:P27 wd:{_INDIA_QID}{occ_clause} .
    }}
    LIMIT {limit}
    OFFSET {offset}
  }}
  OPTIONAL {{ ?p wdt:P18 ?image . }}
  OPTIONAL {{ ?p wdt:P106 ?occ . }}
  SERVICE wikibase:label {{
    bd:serviceParam wikibase:language "en,hi,ta,te,bn,mr,gu,pa,ml,kn,or,as" .
    ?p rdfs:label ?pLabel .
    ?p skos:altLabel ?pAltLabel .
    ?occ rdfs:label ?occLabel .
  }}
}}
GROUP BY ?p ?pLabel
""".strip()


def wikidata_humans(
    *,
    offset: int = 0,
    limit: int = 200,
    occupation_qid: str | None = None,
    session: HttpSession | None = None,
) -> list[NameSeed]:
    """Enumerate documented Indian humans via WDQS SPARQL (P31=Q5, P27=Q668).

    Emits ONE NameSeed per QID — the English label with leading honorifics
    stripped — and stashes alias/native-label forms in ``rationale`` so the
    variant leg can use them without polluting the queue with one row per
    alias. ``region`` is left empty (citizenship is not a region).

    The SPARQL itself returns one aggregated row per person (see
    ``_wikidata_humans_sparql``); the per-QID collapse below remains as a
    safety net for hermetic fixtures / residual duplicates.
    """
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    query = _wikidata_humans_sparql(
        offset=offset, limit=limit, occupation_qid=occupation_qid
    )
    sess = _ensure_session(
        session, rps=_env_float("IMAGE_HARVEST_WIKIDATA_RPS", 1.0)
    )
    try:
        # SPARQL endpoint accepts GET with query=…
        if hasattr(sess, "get_json"):
            data = sess.get_json(
                _WIKIDATA_SPARQL,
                {"query": query, "format": "json"},
            )
        else:
            data = _session_get_json(
                sess, _WIKIDATA_SPARQL, {"query": query, "format": "json"}
            )
    except Exception:
        # 60s timeouts / 429s are normal — skip this page, caller keeps offset.
        return []

    # Collapse multi-occupation / multi-alias bindings into one seed per QID
    # (also covers hermetic fixtures that still emit one row per occupation).
    by_qid: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for b in _sparql_bindings(data if isinstance(data, dict) else {}):
        label = _sparql_value(b, "pLabel")
        qid_url = _sparql_value(b, "p")
        qid = qid_url.rsplit("/", 1)[-1] if qid_url else ""
        if not qid.startswith("Q"):
            continue
        # Live SPARQL uses GROUP_CONCAT → ?occupations; fixtures may still
        # send a single ?occLabel per row.
        occ = _sparql_value(b, "occupations") or _sparql_value(b, "occLabel")
        image = _sparql_value(b, "image")
        alts_raw = _sparql_value(b, "pAltLabel")
        entry = by_qid.get(qid)
        if entry is None:
            entry = {
                "label": label,
                "occs": [],
                "occ_seen": set(),
                "image": image,
                "alts": [],
                "alt_seen": set(),
            }
            by_qid[qid] = entry
            order.append(qid)
        elif label and not entry["label"]:
            entry["label"] = label
        if image and not entry["image"]:
            entry["image"] = image
        if occ and not occ.startswith("http"):
            # Split both pre-aggregated "a, b" and single-label rows.
            for part in re.split(r"\s*,\s*", occ):
                part = part.strip()
                if not part or part.startswith("http"):
                    continue
                occ_key = part.casefold()
                if occ_key not in entry["occ_seen"]:
                    entry["occ_seen"].add(occ_key)
                    entry["occs"].append(part)
        variants = [label] if label else []
        if alts_raw:
            for a in re.split(r"\s*,\s*", alts_raw):
                a = a.strip()
                if a and a not in variants:
                    variants.append(a)
        for v in variants:
            vk = v.casefold()
            if vk and vk not in entry["alt_seen"]:
                entry["alt_seen"].add(vk)
                entry["alts"].append(v)

    out: list[NameSeed] = []
    for qid in order:
        entry = by_qid[qid]
        raw_label = (entry["label"] or "").strip()
        if not raw_label and entry["alts"]:
            raw_label = entry["alts"][0]
        if not raw_label:
            continue
        canonical, _roles = names.split_honorific_and_role(raw_label)
        canonical = names.normalize_display_name(canonical) or names.normalize_display_name(
            raw_label
        )
        if not canonical:
            continue
        # Aliases = every other form (incl. honorific-bearing label), not the
        # canonical itself — for the variant leg to consume without queue rows.
        canon_key = canonical.casefold()
        alias_forms: list[str] = []
        alias_seen: set[str] = {canon_key}
        for v in entry["alts"]:
            cleaned = names.normalize_display_name(v)
            if not cleaned:
                continue
            ck = cleaned.casefold()
            if ck in alias_seen:
                continue
            # Also skip forms that normalize to the same person after honorific strip.
            stripped, _ = names.split_honorific_and_role(cleaned)
            stripped = names.normalize_display_name(stripped)
            if stripped and stripped.casefold() == canon_key and cleaned.casefold() != canon_key:
                # Keep the honorific form as a useful search variant.
                alias_seen.add(ck)
                alias_forms.append(cleaned)
                continue
            if stripped and stripped.casefold() == canon_key:
                continue
            alias_seen.add(ck)
            alias_forms.append(cleaned)

        rationale_parts = [qid]
        if alias_forms:
            rationale_parts.append("aliases: " + ", ".join(alias_forms[:20]))
        if entry["image"]:
            rationale_parts.append(f"P18={entry['image']}")
        occ_label = ", ".join(entry["occs"][:3]) if entry["occs"] else ""
        out.append(
            NameSeed(
                name=canonical,
                gender="",
                region="",  # citizenship≠region; leave empty
                occupation=occ_label,
                source="wikidata",
                rationale=" | ".join(rationale_parts),
                qid=qid,
            )
        )
    return out


def _commons_titles_from_imageinfo(
    session: HttpSession | None,
    titles: list[str],
    *,
    person_name: str = "",
    qid: str = "",
    source: str = "commons",
    seed: str = "",
) -> list[SourceHit]:
    """imageinfo → SourceHit list with rendered thumbnail URLs (not originals)."""
    if not titles:
        return []
    titles = [t for t in titles if discovery.is_plausible_image_file(t)]
    if not titles:
        return []
    sess = _ensure_session(session)
    width = discovery.thumb_width()
    out: list[SourceHit] = []
    # Batch in chunks of 10 (MediaWiki titles= limit courtesy).
    for i in range(0, len(titles), 10):
        chunk = titles[i : i + 10]
        try:
            lic_map = discovery._commons_file_info(sess, chunk)
        except Exception:
            continue
        for title, meta in lic_map.items():
            info = meta.get("_imageinfo") if isinstance(meta, dict) else None
            direct = discovery.direct_upload_url(
                info if isinstance(info, dict) else None,
                thumb_width=width,
            )
            # If imageinfo only gave the original (small files where thumburl
            # equals url, or a missing thumb), prefer Special:FilePath?width=
            # so the frontier never holds a bare multi-MB original.
            if direct:
                host = (urlparse(direct).hostname or "").lower()
                path = urlparse(direct).path or ""
                if "thumb.wikimedia.org" not in host and "/thumb/" not in path:
                    direct = (
                        discovery.commons_filepath_url(title, width=width) or direct
                    )
            else:
                direct = discovery.commons_filepath_url(title, width=width)
            if not direct:
                continue
            out.append(
                SourceHit(
                    url=direct,
                    source=source,
                    seed=seed or person_name,
                    person_name=person_name,
                    qid=qid,
                    kind="file",
                    title=title,
                    license=meta.get("license") or "",
                    attribution=meta.get("attribution") or "",
                    creator=meta.get("creator") or "",
                    credit=meta.get("credit") or "",
                )
            )
    return out


def p18_filepath_url(filename_or_url: str, *, width: int | None = None) -> str:
    """Wikidata P18 → ``Special:FilePath/<name>?width=N`` thumbnail form."""
    return discovery.commons_filepath_url(filename_or_url, width=width)


def wikidata_person_images(
    session: HttpSession | None, qid: str, name: str = ""
) -> list[SourceHit]:
    """P18 image file → Commons imageinfo → direct upload URL."""
    qid = (qid or "").strip()
    if not qid.startswith("Q"):
        return []
    sess = _ensure_session(session)
    try:
        data = _session_get_json(
            sess,
            _WIKIDATA_API,
            {
                "action": "wbgetentities",
                "ids": qid,
                "props": "claims|labels",
                "languages": "en",
                "format": "json",
            },
        )
    except Exception:
        return []
    entity = ((data.get("entities") or {}).get(qid)) or {}
    claims = entity.get("claims") or {}
    p18 = claims.get("P18") or []
    file_titles: list[str] = []
    for claim in p18:
        mainsnak = claim.get("mainsnak") or {}
        datavalue = mainsnak.get("datavalue") or {}
        val = datavalue.get("value")
        if isinstance(val, str) and val.strip():
            title = val.strip()
            if not title.lower().startswith("file:"):
                title = "File:" + title.replace(" ", "_")
            else:
                title = title.replace(" ", "_")
            file_titles.append(title)
    if not name:
        labels = entity.get("labels") or {}
        name = ((labels.get("en") or {}).get("value")) or ""
    return _commons_titles_from_imageinfo(
        sess,
        file_titles,
        person_name=name,
        qid=qid,
        source="wikidata_p18",
        seed=name,
    )


def commons_depicts(
    session: HttpSession | None, qid: str, name: str = "", limit: int = 50
) -> list[SourceHit]:
    """Commons SDC search: haswbstatement:P180=QID → imageinfo → direct URLs."""
    qid = (qid or "").strip()
    if not qid.startswith("Q"):
        return []
    limit = max(1, min(int(limit), 200))
    sess = _ensure_session(session)
    titles: list[str] = []
    offset = 0
    while len(titles) < limit:
        page_size = min(50, limit - len(titles))
        try:
            data = _session_get_json(
                sess,
                _COMMONS_API,
                {
                    "action": "query",
                    "list": "search",
                    "srnamespace": 6,
                    "srsearch": f"haswbstatement:P180={qid}",
                    "srlimit": page_size,
                    "sroffset": offset,
                    "format": "json",
                },
            )
        except Exception:
            break
        results = (data.get("query") or {}).get("search") or []
        if not results:
            break
        for r in results:
            t = (r.get("title") or "").strip()
            if t and discovery.is_plausible_image_file(t):
                titles.append(t)
        cont = data.get("continue") or {}
        if "sroffset" not in cont:
            break
        offset = int(cont["sroffset"])
    return _commons_titles_from_imageinfo(
        sess,
        titles[:limit],
        person_name=name,
        qid=qid,
        source="commons_depicts",
        seed=name,
    )


def commons_name_search(
    session: HttpSession | None, name: str, limit: int = 40
) -> list[SourceHit]:
    """Commons File-namespace full-text search for the person's name."""
    name = (name or "").strip()
    if not name:
        return []
    limit = max(1, min(int(limit), 100))
    sess = _ensure_session(session)
    try:
        data = _session_get_json(
            sess,
            _COMMONS_API,
            {
                "action": "query",
                "list": "search",
                "srnamespace": 6,
                "srsearch": name,
                "srlimit": limit,
                "format": "json",
            },
        )
    except Exception:
        return []
    titles = []
    for r in (data.get("query") or {}).get("search") or []:
        t = (r.get("title") or "").strip()
        if t and discovery.is_plausible_image_file(t):
            titles.append(t)
    return _commons_titles_from_imageinfo(
        sess,
        titles[:limit],
        person_name=name,
        source="commons_search",
        seed=name,
    )


# ── Openverse ────────────────────────────────────────────────────────


def _openverse_token(session: HttpSession | None) -> str | None:
    """Optional client_credentials token; cached in-process, refreshed on 401."""
    cached = _OPENVERSE_TOKEN_CACHE.get("access_token")
    if cached:
        return str(cached)
    client_id = (os.environ.get("IMAGE_HARVEST_OPENVERSE_CLIENT_ID") or "").strip()
    client_secret = (
        os.environ.get("IMAGE_HARVEST_OPENVERSE_CLIENT_SECRET") or ""
    ).strip()
    if not client_id or not client_secret:
        return None
    sess = _ensure_session(session)
    try:
        if hasattr(sess, "post"):
            resp = sess.post(
                _OPENVERSE_TOKEN,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "client_credentials",
                },
                timeout=source_timeout(),
            )
            data = resp.json() if hasattr(resp, "json") else resp
        else:
            # Hermetic stubs rarely implement POST — skip auth.
            return None
        token = (data.get("access_token") if isinstance(data, dict) else None) or ""
        if token:
            _OPENVERSE_TOKEN_CACHE["access_token"] = token
            return token
    except Exception:
        return None
    return None


def _parse_openverse_results(
    data: dict, *, name: str, source: str = "openverse"
) -> list[SourceHit]:
    out: list[SourceHit] = []
    for item in data.get("results") or []:
        # Prefer the API's ~1024px thumbnail over the full-resolution original.
        thumb = (item.get("thumbnail") or "").strip()
        full = (item.get("url") or "").strip()
        url = thumb or full
        if not url or not discovery.is_plausible_image_file(url):
            # Openverse URLs are often CDN paths without classic File: titles —
            # accept http(s) image-ish URLs even when extension check is soft.
            if not url or not url.startswith("http"):
                continue
            ext_ok = any(
                url.lower().split("?", 1)[0].endswith(e)
                for e in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".tif", ".tiff")
            )
            # Some providers omit extension; keep if foreign_landing looks real.
            if not ext_ok and not item.get("foreign_landing_url"):
                continue
        license_ = (item.get("license") or "").strip()
        version = (item.get("license_version") or "").strip()
        if license_ and version:
            license_ = f"{license_} {version}".strip()
        creator = (item.get("creator") or "").strip()
        title = (item.get("title") or "").strip()
        landing = (item.get("foreign_landing_url") or "").strip()
        out.append(
            SourceHit(
                url=url,
                source=source,
                seed=name,
                person_name=name,
                kind="file",
                title=title,
                license=license_,
                attribution=landing or creator,
                creator=creator,
                credit=(item.get("source") or "").strip(),
                context=landing,
            )
        )
    return out


def openverse_search(
    session: HttpSession | None,
    name: str,
    limit: int = 40,
    page: int = 1,
    session_token: str | None = None,
) -> list[SourceHit]:
    """Search Openverse images API (optional authenticated token)."""
    name = (name or "").strip()
    if not name:
        return []
    limit = max(1, min(int(limit), 100))
    page = max(1, int(page))
    sess = _ensure_session(session)
    token = session_token or _openverse_token(sess)
    headers = {"User-Agent": fetch.user_agent(), "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    params = {
        "q": name,
        "page": page,
        "page_size": limit,
        "mature": "false",
        "fields": (
            "id,title,creator,source,url,thumbnail,license,"
            "license_version,foreign_landing_url"
        ),
    }
    try:
        if hasattr(sess, "get") and callable(sess.get):
            try:
                resp = sess.get(
                    _OPENVERSE_API,
                    params=params,
                    headers=headers,
                    timeout=fetch.bonus_source_timeout(),
                )
            except TypeError:
                resp = sess.get(_OPENVERSE_API, params)
        else:
            # Openverse is a bonus source, not the primary Wikimedia-based
            # discovery path — one fast attempt, never a retry storm against
            # a downed/unreachable host (verified dead 2026-09-13).
            data = _session_get_json_once(
                sess, _OPENVERSE_API, params, timeout=fetch.bonus_source_timeout()
            )
            return _parse_openverse_results(data, name=name)

        # Handle Response-like objects.
        status = getattr(resp, "status_code", 200)
        hdrs = getattr(resp, "headers", {}) or {}
        if status == 401 and token:
            _OPENVERSE_TOKEN_CACHE.clear()
            token2 = _openverse_token(sess)
            if token2 and token2 != token:
                return openverse_search(
                    sess, name, limit=limit, page=page, session_token=token2
                )
        if status == 429:
            # Back off; return whatever we have (nothing yet).
            retry = hdrs.get("Retry-After") or hdrs.get("X-RateLimit-Reset")
            try:
                wait = float(retry) if retry else 2.0
            except (TypeError, ValueError):
                wait = 2.0
            time.sleep(min(wait, 30.0))
            return []
        if status >= 400:
            return []
        data = resp.json() if hasattr(resp, "json") else resp
        if not isinstance(data, dict):
            return []
        return _parse_openverse_results(data, name=name)
    except Exception:
        return []


# ── Archive.org (off by default) ─────────────────────────────────────


_IMAGE_EXTS = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".gif"}
)


def archive_org_search(
    session: HttpSession | None, name: str, limit: int = 25
) -> list[SourceHit]:
    """Archive.org advanced search for image mediatype (env-gated)."""
    if not archive_org_enabled():
        return []
    name = (name or "").strip()
    if not name:
        return []
    limit = max(1, min(int(limit), 50))
    sess = _ensure_session(session)
    try:
        data = _session_get_json(
            sess,
            _ARCHIVE_SEARCH,
            {
                "q": f"{name} AND mediatype:image",
                "fl[]": "identifier,title,creator,licenseurl",
                "rows": limit,
                "page": 1,
                "output": "json",
            },
        )
    except Exception:
        return []
    docs = ((data.get("response") or {}).get("docs")) or []
    out: list[SourceHit] = []
    for doc in docs:
        ident = (doc.get("identifier") or "").strip()
        if not ident:
            continue
        title = (doc.get("title") or ident).strip()
        if isinstance(title, list):
            title = title[0] if title else ident
        creator = doc.get("creator") or ""
        if isinstance(creator, list):
            creator = ", ".join(str(c) for c in creator[:3])
        license_url = (doc.get("licenseurl") or "").strip()
        # Fetch metadata for file list.
        try:
            meta = _session_get_json(sess, f"{_ARCHIVE_META}{quote(ident)}", {})
        except Exception:
            continue
        files = meta.get("files") or []
        for f in files:
            fname = (f.get("name") or "").strip()
            if not fname:
                continue
            ext = "." + fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
            if ext not in _IMAGE_EXTS:
                continue
            # Skip tiny derived thumbs when a larger original exists — still ok.
            url = f"https://archive.org/download/{quote(ident)}/{quote(fname)}"
            if not discovery.is_plausible_image_file(url):
                continue
            out.append(
                SourceHit(
                    url=url,
                    source="archive_org",
                    seed=name,
                    person_name=name,
                    kind="file",
                    title=str(title),
                    license=license_url,
                    creator=str(creator),
                    credit=ident,
                )
            )
            break  # one image file per identifier is enough
        if len(out) >= limit:
            break
    return out[:limit]


# ── Wikidata aliases / native labels ─────────────────────────────────


def wikidata_aliases(
    session: HttpSession | None, qid: str, *, limit: int = 12
) -> list[str]:
    """Return aliases + non-English labels for a QID (variant name forms).

    Best-effort: empty list on any failure. Never raises.
    """
    qid = (qid or "").strip()
    if not qid.startswith("Q"):
        return []
    limit = max(1, min(int(limit), 40))
    sess = _ensure_session(session)
    try:
        data = _session_get_json(
            sess,
            _WIKIDATA_API,
            {
                "action": "wbgetentities",
                "ids": qid,
                "props": "labels|aliases",
                "languages": "en,hi,ta,te,bn,mr,gu,pa,ml,kn,or,as,ur",
                "format": "json",
            },
        )
    except Exception:
        return []
    entity = ((data.get("entities") or {}).get(qid)) or {}
    out: list[str] = []
    seen: set[str] = set()
    for lang, entry in (entity.get("labels") or {}).items():
        if lang == "en":
            continue  # primary English label is already the seed name
        val = (entry.get("value") or "").strip()
        key = val.casefold()
        if val and key not in seen:
            seen.add(key)
            out.append(val)
            if len(out) >= limit:
                return out
    for _lang, entries in (entity.get("aliases") or {}).items():
        for entry in entries or []:
            val = (entry.get("value") or "").strip()
            key = val.casefold()
            if val and key not in seen:
                seen.add(key)
                out.append(val)
                if len(out) >= limit:
                    return out
    return out


# ── Wikipedia (reuse discovery) ──────────────────────────────────────


def wikipedia_name_images(
    session: HttpSession | None, name: str, limit: int = 20
) -> list[SourceHit]:
    """Wikipedia search → page images → Commons direct upload URLs."""
    name = (name or "").strip()
    if not name:
        return []
    sess = _ensure_session(session)
    out: list[SourceHit] = []
    try:
        titles = discovery._wiki_search(sess, name, limit=3)
    except Exception:
        titles = []
    if not titles:
        # Direct article URL guess — still useful as a page seed.
        url = "https://en.wikipedia.org/wiki/" + quote(name.replace(" ", "_"), safe=":_()/")
        out.append(
            SourceHit(
                url=url,
                source="wikipedia",
                seed=name,
                person_name=name,
                kind="page",
                title=name,
            )
        )
        return out
    for title in titles:
        url = "https://en.wikipedia.org/wiki/" + quote(
            title.replace(" ", "_"), safe=":_()/"
        )
        out.append(
            SourceHit(
                url=url,
                source="wikipedia",
                seed=name,
                person_name=name,
                kind="page",
                title=title,
            )
        )
    try:
        files = discovery._wiki_page_images(sess, titles[:2])
        file_titles = [ft for _p, ft in files[: limit]]
        out.extend(
            _commons_titles_from_imageinfo(
                sess,
                file_titles,
                person_name=name,
                source="wikipedia",
                seed=name,
            )
        )
    except Exception:
        pass
    return out[: max(limit + 3, len(out))]


# ── per-name orchestrator ────────────────────────────────────────────


def discover_name(
    name: str,
    *,
    sources: list[str] | None = None,
    session: HttpSession | None = None,
    per_source_limit: int | None = None,
    qid: str | None = None,
) -> list[SourceHit]:
    """Resolve one personal name across Wikimedia / Openverse / Archive.

    Default source order: commons_depicts (when QID resolves), commons_search,
    wikipedia, openverse. Dedupes by normalized URL, caps total hits, and
    skips hosts disallowed by robots.txt. Each source is independently
    try/except'd so one failure never aborts the others.
    """
    name = (name or "").strip()
    if not name:
        return []
    src_list = sources if sources is not None else namesearch_sources()
    if archive_org_enabled() and "archive_org" not in src_list:
        # Only auto-append when explicitly enabled and not already listed.
        pass
    per = per_source_limit if per_source_limit is not None else 40
    per = max(1, int(per))
    cap = hits_per_name_cap()
    sess = _ensure_session(session)

    # QID resolution failure (exception OR genuine miss) only skips QID-gated
    # sources (commons_depicts / wikidata_p18). Non-QID sources always run.
    resolved_qid = qid
    if resolved_qid is None and any(
        s in ("commons_depicts", "wikidata_p18", "wikidata") for s in src_list
    ):
        try:
            resolved_qid = resolve_qid(sess, name)
        except Exception:
            resolved_qid = None

    hits: list[SourceHit] = []
    seen: set[str] = set()

    def _add_all(batch: list[SourceHit]) -> None:
        for h in batch:
            if len(hits) >= cap:
                return
            nurl = normalize_url(h.url) or h.url
            if not nurl or nurl in seen:
                continue
            if discovery.is_blocked_host(nurl):
                continue
            host = (urlparse(nurl).hostname or "").lower()
            if host and not robots_allows(nurl):
                continue
            seen.add(nurl)
            h.url = nurl
            if not h.person_name:
                h.person_name = name
            if not h.seed:
                h.seed = name
            if resolved_qid and not h.qid:
                h.qid = resolved_qid
            hits.append(h)

    for src in src_list:
        if len(hits) >= cap:
            break
        try:
            if src in ("commons_depicts", "depicts"):
                if resolved_qid:
                    _add_all(
                        commons_depicts(
                            sess, resolved_qid, name=name, limit=per
                        )
                    )
            elif src in ("commons_search", "commons"):
                _add_all(commons_name_search(sess, name, limit=per))
            elif src in ("wikipedia", "wiki"):
                _add_all(wikipedia_name_images(sess, name, limit=per))
            elif src == "openverse":
                _add_all(openverse_search(sess, name, limit=per))
            elif src in ("wikidata_p18", "wikidata"):
                if resolved_qid:
                    _add_all(
                        wikidata_person_images(sess, resolved_qid, name=name)
                    )
            elif src in ("archive_org", "archive"):
                _add_all(archive_org_search(sess, name, limit=min(per, 25)))
        except Exception:
            continue
    return hits[:cap]
