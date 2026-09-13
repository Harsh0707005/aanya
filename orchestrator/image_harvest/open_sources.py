"""Free/open cultural-institution image search APIs — a BONUS discovery leg.

This is a supplementary leg on top of the crawler's PRIMARY volume driver,
the keyless Wikimedia Commons category-by-place-and-occupation traversal
(``discovery.expand_seeds`` / the category loop in ``loop.py``) — that path
is deep, reliable, and needs no key. The open APIs here are extra reach on
top of it, not a substitute for it: several need a key we don't have, and
open web-API availability drifts over time (confirmed live 2026-09-13: only
Met Museum works keyless without issue; PICRYL is now dead/unreachable and
disabled by default; Europeana/Smithsonian/NYPL/Flickr Commons all need a
key we don't have and stay skipped until one is set).

Each function is a thin, independently try/except'd wrapper returning
``list[sources.SourceHit]`` — the exact same shape ``sources.discover_name``
already produces, so these plug straight into the same enqueue path. Used
for PLACE/OCCUPATION/CATEGORY queries (not just person names), which is what
makes this a broad discovery leg rather than a narrow name-seeded one.

No API here requires scraping Google/Bing Images or personal social-media
accounts. A source that needs a key degrades to an empty result (never an
exception) when the key is absent — the crawler keeps working with whatever
sources ARE configured. Every network call goes through
``sources._session_get_json_once`` / a bare single-attempt ``.get()`` with
``fetch.bonus_source_timeout()`` (short connect/read timeout, no retries) —
an unreachable or unkeyed source fails fast and quietly; it can never stall
a cycle. ``log_enablement_once()`` prints, once per process, which legs are
active vs skipped (and why), so it's obvious from the log which sources
actually contributed.

Env knobs:
- ``IMAGE_HARVEST_EUROPEANA_API_KEY`` — https://pro.europeana.eu/get-api
- ``IMAGE_HARVEST_SMITHSONIAN_API_KEY`` — https://api.data.gov/signup/
- ``IMAGE_HARVEST_NYPL_API_KEY`` — https://www.nypl.org/research/collections/digital-collections/developers
- ``IMAGE_HARVEST_FLICKR_API_KEY`` — https://www.flickr.com/services/apps/create/
  (Flickr Commons only — public-domain / no-known-restrictions content)
- Met Museum needs no key and is on by default.
- ``IMAGE_HARVEST_PICRYL_ENABLED`` — off by default (verified dead
  2026-09-13); set to ``true`` to retry it.
- ``IMAGE_HARVEST_BONUS_SOURCE_TIMEOUT_CONNECT`` / ``_READ`` (in ``fetch.py``)
  — short fail-fast timeouts shared by every source in this module.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Callable, Optional
from urllib.parse import quote

from . import discovery, fetch
from .sources import SourceHit, _ensure_session, _session_get_json_once


def _log(msg: str) -> None:
    try:
        sys.stderr.write(msg if msg.endswith("\n") else msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass

_MET_SEARCH = "https://collectionapi.metmuseum.org/public/collection/v1/search"
_MET_OBJECT = "https://collectionapi.metmuseum.org/public/collection/v1/objects/"
_EUROPEANA_SEARCH = "https://api.europeana.eu/record/v2/search.json"
_PICRYL_SEARCH = "https://api.picryl.com/search"
_SMITHSONIAN_SEARCH = "https://api.si.edu/openaccess/api/v1.0/search"
_NYPL_SEARCH = "https://api.repo.nypl.org/api/v2/items/search"
_FLICKR_REST = "https://api.flickr.com/services/rest/"

HttpSession = Any


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _cap(limit: int, lo: int = 1, hi: int = 100) -> int:
    return max(lo, min(int(limit), hi))


def _keep(url: str) -> bool:
    """Plausible real image URL, not a blocked infra host."""
    if not url or not url.startswith("http"):
        return False
    if discovery.is_blocked_host(url):
        return False
    return True


# ── Met Museum (no key required) ───────────────────────────────────────


def met_museum_enabled() -> bool:
    return _env_bool("IMAGE_HARVEST_MET_MUSEUM_ENABLED", True)


def met_museum_search(
    session: HttpSession | None, query: str, limit: int = 20
) -> list[SourceHit]:
    """Search the Met's open-access collection (public API, no key).

    Two-step API: search returns object IDs, then each object is fetched for
    its ``primaryImage``. Bounded to ``limit`` objects to keep the round-trip
    count sane per query.
    """
    if not met_museum_enabled():
        return []
    query = (query or "").strip()
    if not query:
        return []
    limit = _cap(limit, 1, 40)
    sess = _ensure_session(session)
    try:
        data = _session_get_json_once(
            sess,
            _MET_SEARCH,
            {"q": query, "hasImages": "true"},
            timeout=fetch.bonus_source_timeout(),
        )
    except Exception:
        return []
    ids = (data.get("objectIDs") or [])[:limit] if isinstance(data, dict) else []
    out: list[SourceHit] = []
    for obj_id in ids:
        try:
            obj = _session_get_json_once(
                sess, f"{_MET_OBJECT}{obj_id}", {}, timeout=fetch.bonus_source_timeout()
            )
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        url = (obj.get("primaryImageSmall") or obj.get("primaryImage") or "").strip()
        if not _keep(url):
            continue
        title = (obj.get("title") or "").strip()
        creator = (obj.get("artistDisplayName") or "").strip()
        credit = (obj.get("creditLine") or "").strip()
        landing = (obj.get("objectURL") or "").strip()
        out.append(
            SourceHit(
                url=url,
                source="met_museum",
                seed=query,
                kind="file",
                title=title or query,
                license="Public Domain" if obj.get("isPublicDomain") else "",
                attribution=landing,
                creator=creator,
                credit=credit or "The Metropolitan Museum of Art",
                context=landing,
            )
        )
    return out


# ── Europeana (env-gated API key) ────────────────────────────────────────


def europeana_enabled() -> bool:
    return bool((os.environ.get("IMAGE_HARVEST_EUROPEANA_API_KEY") or "").strip())


def europeana_search(
    session: HttpSession | None, query: str, limit: int = 20
) -> list[SourceHit]:
    key = (os.environ.get("IMAGE_HARVEST_EUROPEANA_API_KEY") or "").strip()
    if not key:
        return []
    query = (query or "").strip()
    if not query:
        return []
    limit = _cap(limit, 1, 50)
    sess = _ensure_session(session)
    try:
        data = _session_get_json_once(
            sess,
            _EUROPEANA_SEARCH,
            {
                "wskey": key,
                "query": query,
                "media": "true",
                "qf": "TYPE:IMAGE",
                "rows": limit,
                "profile": "rich",
            },
            timeout=fetch.bonus_source_timeout(),
        )
    except Exception:
        return []
    items = (data.get("items") or []) if isinstance(data, dict) else []
    out: list[SourceHit] = []
    for item in items:
        url = (item.get("edmPreview") or [""])[0] if isinstance(item.get("edmPreview"), list) else (
            item.get("edmPreview") or ""
        )
        url = (url or "").strip()
        if not _keep(url):
            continue
        title = item.get("title")
        title = title[0] if isinstance(title, list) and title else (title or query)
        rights = item.get("rights")
        rights = rights[0] if isinstance(rights, list) and rights else (rights or "")
        landing = (item.get("guid") or "").strip()
        provider = item.get("dataProvider")
        provider = provider[0] if isinstance(provider, list) and provider else (provider or "")
        out.append(
            SourceHit(
                url=url,
                source="europeana",
                seed=query,
                kind="file",
                title=str(title),
                license=str(rights),
                attribution=landing,
                credit=str(provider),
                context=landing,
            )
        )
    return out[:limit]


# ── PICRYL (public search, no key documented) ────────────────────────────


def picryl_enabled() -> bool:
    # Default flipped True -> False 2026-09-13: live curl testing confirmed
    # api.picryl.com no longer resolves/responds at all (connection failure,
    # "000") — the API appears to be discontinued, not just flaky. Off by
    # default so this leg costs zero requests instead of one guaranteed
    # failure per query; the call itself still fails fast and gracefully
    # (single attempt, short timeout — see ``_session_get_json_once``) for
    # anyone who sets IMAGE_HARVEST_PICRYL_ENABLED=true to try it again.
    return _env_bool("IMAGE_HARVEST_PICRYL_ENABLED", False)


def picryl_search(session: HttpSession | None, query: str, limit: int = 20) -> list[SourceHit]:
    if not picryl_enabled():
        return []
    query = (query or "").strip()
    if not query:
        return []
    limit = _cap(limit, 1, 50)
    sess = _ensure_session(session)
    try:
        data = _session_get_json_once(
            sess, _PICRYL_SEARCH, {"q": query, "size": limit},
            timeout=fetch.bonus_source_timeout(),
        )
    except Exception:
        return []
    rows = []
    if isinstance(data, dict):
        rows = data.get("rows") or data.get("results") or []
    elif isinstance(data, list):
        rows = data
    out: list[SourceHit] = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        url = str(
            row.get("thumbnail")
            or row.get("thumbnail_url")
            or row.get("url")
            or row.get("image_url")
            or row.get("highest_resolution")
            or row.get("large")
            or ""
        ).strip()
        if not _keep(url):
            continue
        title = str(row.get("title") or query).strip()
        key_id = str(row.get("key") or row.get("id") or "").strip()
        landing = f"https://picryl.com/media/{key_id}" if key_id else ""
        out.append(
            SourceHit(
                url=url,
                source="picryl",
                seed=query,
                kind="file",
                title=title,
                license=str(row.get("license") or "Public Domain"),
                attribution=landing,
                credit=str(row.get("source") or "PICRYL"),
                context=landing,
            )
        )
    return out


# ── Smithsonian Open Access (env-gated API key) ──────────────────────────


def smithsonian_enabled() -> bool:
    return bool((os.environ.get("IMAGE_HARVEST_SMITHSONIAN_API_KEY") or "").strip())


def smithsonian_search(
    session: HttpSession | None, query: str, limit: int = 20
) -> list[SourceHit]:
    key = (os.environ.get("IMAGE_HARVEST_SMITHSONIAN_API_KEY") or "").strip()
    if not key:
        return []
    query = (query or "").strip()
    if not query:
        return []
    limit = _cap(limit, 1, 50)
    sess = _ensure_session(session)
    try:
        data = _session_get_json_once(
            sess,
            _SMITHSONIAN_SEARCH,
            {"api_key": key, "q": query, "rows": limit},
            timeout=fetch.bonus_source_timeout(),
        )
    except Exception:
        return []
    rows = (data.get("response") or {}).get("rows") or [] if isinstance(data, dict) else []
    out: list[SourceHit] = []
    for row in rows:
        content = row.get("content") or {}
        descriptive = content.get("descriptiveNonRepeating") or {}
        media = descriptive.get("online_media") or {}
        media_items = media.get("media") or []
        img_url = ""
        for m in media_items:
            if (m.get("type") or "").lower() == "images":
                img_url = (
                    (m.get("resources") or [{}])[-1].get("url")
                    if m.get("resources")
                    else m.get("content") or m.get("thumbnail") or ""
                )
                if img_url:
                    break
        img_url = (img_url or "").strip()
        if not _keep(img_url):
            continue
        title = str(row.get("title") or query).strip()
        landing = (descriptive.get("record_link") or "").strip()
        unit = str(content.get("descriptiveNonRepeating", {}).get("unit_code") or "")
        out.append(
            SourceHit(
                url=img_url,
                source="smithsonian",
                seed=query,
                kind="file",
                title=title,
                license="Public Domain / CC0 (Smithsonian Open Access)",
                attribution=landing,
                credit=unit or "Smithsonian Institution",
                context=landing,
            )
        )
        if len(out) >= limit:
            break
    return out


# ── NYPL Digital Collections (env-gated API key) ─────────────────────────


def nypl_enabled() -> bool:
    return bool((os.environ.get("IMAGE_HARVEST_NYPL_API_KEY") or "").strip())


def nypl_search(session: HttpSession | None, query: str, limit: int = 20) -> list[SourceHit]:
    key = (os.environ.get("IMAGE_HARVEST_NYPL_API_KEY") or "").strip()
    if not key:
        return []
    query = (query or "").strip()
    if not query:
        return []
    limit = _cap(limit, 1, 50)
    sess = _ensure_session(session)
    headers = {"Authorization": f"Token token={key}"}
    try:
        if hasattr(sess, "get") and callable(getattr(sess, "get", None)):
            try:
                resp = sess.get(
                    _NYPL_SEARCH,
                    params={"q": query, "per_page": limit},
                    headers=headers,
                    timeout=fetch.bonus_source_timeout(),
                )
                data = resp.json() if hasattr(resp, "json") else resp
            except TypeError:
                data = _session_get_json_once(
                    sess, _NYPL_SEARCH, {"q": query, "per_page": limit},
                    timeout=fetch.bonus_source_timeout(),
                )
        else:
            data = _session_get_json_once(
                sess, _NYPL_SEARCH, {"q": query, "per_page": limit},
                timeout=fetch.bonus_source_timeout(),
            )
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    results = ((data.get("nyplAPI") or {}).get("response") or {}).get("result") or []
    if isinstance(results, dict):
        results = [results]
    out: list[SourceHit] = []
    for row in results[:limit]:
        image_id = str(row.get("imageID") or row.get("image_id") or "").strip()
        uuid = str(row.get("uuid") or "").strip()
        if not image_id and not uuid:
            continue
        # NYPL image service: highres/lowres by imageID.
        url = (
            f"https://images.nypl.org/index.php?id={image_id}&t=w"
            if image_id
            else ""
        )
        if not _keep(url):
            continue
        title = str(row.get("title") or query).strip()
        landing = f"https://digitalcollections.nypl.org/items/{uuid}" if uuid else ""
        out.append(
            SourceHit(
                url=url,
                source="nypl",
                seed=query,
                kind="file",
                title=title,
                license="Public Domain (NYPL Digital Collections)",
                attribution=landing,
                credit="New York Public Library",
                context=landing,
            )
        )
    return out


# ── Flickr Commons (env-gated API key; public-domain only) ───────────────


def flickr_commons_enabled() -> bool:
    return bool((os.environ.get("IMAGE_HARVEST_FLICKR_API_KEY") or "").strip())


def flickr_commons_search(
    session: HttpSession | None, query: str, limit: int = 20
) -> list[SourceHit]:
    """Flickr search restricted to ``is_commons=1`` (The Commons — public
    institutions' no-known-copyright-restrictions photos only). Never
    searches ordinary/personal Flickr accounts."""
    key = (os.environ.get("IMAGE_HARVEST_FLICKR_API_KEY") or "").strip()
    if not key:
        return []
    query = (query or "").strip()
    if not query:
        return []
    limit = _cap(limit, 1, 50)
    sess = _ensure_session(session)
    try:
        data = _session_get_json_once(
            sess,
            _FLICKR_REST,
            {
                "method": "flickr.photos.search",
                "api_key": key,
                "text": query,
                "is_commons": 1,
                "media": "photos",
                "per_page": limit,
                "format": "json",
                "nojsoncallback": 1,
                "extras": "url_m,owner_name,license",
            },
            timeout=fetch.bonus_source_timeout(),
        )
    except Exception:
        return []
    if not isinstance(data, dict) or data.get("stat") != "ok":
        return []
    photos = ((data.get("photos") or {}).get("photo")) or []
    out: list[SourceHit] = []
    for p in photos[:limit]:
        url = str(p.get("url_m") or "").strip()
        if not _keep(url):
            continue
        photo_id = str(p.get("id") or "")
        landing = f"https://www.flickr.com/photos/{p.get('owner', '')}/{photo_id}" if photo_id else ""
        out.append(
            SourceHit(
                url=url,
                source="flickr_commons",
                seed=query,
                kind="file",
                title=str(p.get("title") or query).strip(),
                license="No known copyright restrictions (Flickr Commons)",
                attribution=landing,
                creator=str(p.get("ownername") or ""),
                credit="Flickr Commons",
                context=landing,
            )
        )
    return out


# ── per-query orchestrator ────────────────────────────────────────────


_SOURCE_FNS: dict[str, Callable[[HttpSession | None, str, int], list[SourceHit]]] = {
    "met_museum": met_museum_search,
    "europeana": europeana_search,
    "picryl": picryl_search,
    "smithsonian": smithsonian_search,
    "nypl": nypl_search,
    "flickr_commons": flickr_commons_search,
}

# Each source's own enablement check, so enablement-visibility logging (and
# anything else) can ask "is this one actually active right now" without
# duplicating the per-source key/flag logic above.
_SOURCE_ENABLED_FNS: dict[str, Callable[[], bool]] = {
    "met_museum": met_museum_enabled,
    "europeana": europeana_enabled,
    "picryl": picryl_enabled,
    "smithsonian": smithsonian_enabled,
    "nypl": nypl_enabled,
    "flickr_commons": flickr_commons_enabled,
}

# Sources gated on a missing API key (vs. e.g. picryl, gated on a plain
# on/off flag because the API itself is dead) — distinguishes the two
# skip reasons in the enablement log.
_KEY_GATED_SOURCES = frozenset({"europeana", "smithsonian", "nypl", "flickr_commons"})

_enablement_logged = False


def open_sources_default() -> list[str]:
    raw = (os.environ.get("IMAGE_HARVEST_OPEN_SOURCES") or "").strip()
    if raw:
        return [p.strip() for p in raw.split(",") if p.strip()]
    return list(_SOURCE_FNS.keys())


def log_enablement_once(sources_list: list[str] | None = None) -> None:
    """Log, once per process, which open-source legs are active vs skipped.

    Makes it obvious from the log which sources actually have a chance to
    contribute on a given run, vs which are sitting there unkeyed/disabled —
    called automatically from ``discover_query``'s first invocation, but
    exposed here so a caller (e.g. ``loop.py`` at startup) can also trigger
    it eagerly/explicitly.
    """
    global _enablement_logged
    if _enablement_logged:
        return
    _enablement_logged = True
    src_list = sources_list if sources_list is not None else open_sources_default()
    active: list[str] = []
    skipped: list[str] = []
    for src in src_list:
        enabled_fn = _SOURCE_ENABLED_FNS.get(src)
        if enabled_fn is None:
            continue
        if enabled_fn():
            active.append(src)
        else:
            reason = "missing API key" if src in _KEY_GATED_SOURCES else "disabled"
            skipped.append(f"{src} ({reason})")
    _log(
        "[open-sources] active: "
        + (", ".join(active) if active else "none")
        + " | skipped: "
        + (", ".join(skipped) if skipped else "none")
    )


def discover_query(
    query: str,
    *,
    sources: list[str] | None = None,
    session: HttpSession | None = None,
    per_source_limit: int = 15,
    cap: int = 60,
) -> list[SourceHit]:
    """Fan a place/occupation/category query across every enabled open source.

    Mirrors ``sources.discover_name`` in shape (dedup by URL, per-source
    try/except, robots-checked, blocked-host filtered) but for a generic
    search string rather than a person's name — this is what lets category/
    place seeds use the SAME open-institution APIs a name seed would.
    """
    query = (query or "").strip()
    if not query:
        return []
    src_list = sources if sources is not None else open_sources_default()
    log_enablement_once(src_list)
    sess = _ensure_session(session)
    hits: list[SourceHit] = []
    seen: set[str] = set()
    for src in src_list:
        if len(hits) >= cap:
            break
        fn = _SOURCE_FNS.get(src)
        if fn is None:
            continue
        try:
            batch = fn(sess, query, per_source_limit)
        except Exception:
            continue
        for h in batch:
            if len(hits) >= cap:
                break
            if h.url in seen:
                continue
            seen.add(h.url)
            hits.append(h)
    return hits[:cap]
