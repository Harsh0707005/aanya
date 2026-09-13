"""Self-expanding, name-seeded image discovery loop.

Continuously: refill Indian name seeds (LLM feedback + Wikidata enum +
variants) → discover image URLs per name → enqueue into a bounded page-scope
harvest run → persist loop state → sleep → repeat.

TEXT-ONLY for any model call (delegates to ``namegen``). Image pixels/bytes
never leave the machine for a vision API. Designed for exactly ONE crawler
process per source IP — does not spawn parallel harvest runs.

The Wikimedia Commons CATEGORY-by-place-and-occupation traversal (the
category/place/occupation leg below, and ``discovery.expand_seeds``) is the
PRIMARY volume driver for general-people images: it's keyless, walks deep
subcategory trees, and is reliable. The free open-image APIs
(``open_sources.py``) and the institution seed list below are a bonus leg on
top of that, not the main source — several of the open APIs need a key we
don't have, and open-web institution sites vary in whether they're
crawlable at all (see ``INSTITUTION_SEEDS`` below, verified live 2026-09-13).

Env knobs (name-loop specific; do not change shared runner defaults):
- ``IMAGE_HARVEST_NAME_LOOP_NAMES_PER_CYCLE`` (default 10)
- ``IMAGE_HARVEST_NAME_HITS_PER_NAME`` (default 25; in sources.py)
- ``IMAGE_HARVEST_NAME_LOOP_MAX_PAGES`` (absolute ceiling for a cycle's
  ``max_pages``; effective budget is at least
  ``names_claimed * hits_per_name * 1.5``, capped by this)
- ``IMAGE_HARVEST_NAME_LOOP_PER_HOST`` (default 150) — at ``run_loop``
  startup, sets ``IMAGE_HARVEST_MAX_PAGES_PER_HOST`` for THIS process only,
  unless the operator already set ``IMAGE_HARVEST_MAX_PAGES_PER_HOST``
  explicitly. Safe because the name loop is a dedicated process.
- ``IMAGE_HARVEST_THUMB_WIDTH`` (default 1280) — see sources/discovery.
"""

from __future__ import annotations

import os
import re
import signal
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from . import discovery, namegen, open_sources, runner, sources, store
from .namegen import NameSeed
from .sources import SourceHit

LOOP_STATE_KEY = "name_loop"

# Round-robin Wikidata occupation QIDs (P106). ``None`` = no occupation filter.
_OCCUPATION_QIDS: tuple[str | None, ...] = (
    None,
    "Q82955",  # politician
    "Q33999",  # actor
    "Q177220",  # singer
    "Q36180",  # writer
    "Q937857",  # association football player
    "Q12299841",  # cricketer
    "Q483501",  # artist
    "Q37226",  # teacher
    "Q212238",  # civil servant
    "Q16533",  # judge
    "Q1930187",  # journalist
    "Q43845",  # businessperson
    "Q901",  # scientist
    "Q639669",  # musician
    "Q2526255",  # film director
)

_QID_RE = re.compile(r"\b(Q\d+)\b")

# Set by signal handlers; checked between cycles.
_stop_requested = False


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


def names_per_cycle_default() -> int:
    # Raised 10 → 40: at 10/cycle the seed generator itself was the rate
    # limiter (measured: 66 names claimed in 3h). Discovery/enqueue is now
    # cheap (batched inserts, host-diverse claiming) so a bigger per-cycle
    # claim keeps the frontier fed.
    return max(1, min(_env_int("IMAGE_HARVEST_NAME_LOOP_NAMES_PER_CYCLE", 40), 500))


def max_pages_per_cycle_default() -> int:
    """Absolute ceiling for one cycle's page budget (env-driven)."""
    return max(1, min(_env_int("IMAGE_HARVEST_NAME_LOOP_MAX_PAGES", 4000), 50000))


def name_loop_per_host_default() -> int:
    # Raised 150 → 2000: measured in production repeatedly hitting this
    # ceiling (785 "skipped: max_pages_per_host") on the dominant Wikimedia
    # hosts long before that host's real content was exhausted.
    return max(1, min(_env_int("IMAGE_HARVEST_NAME_LOOP_PER_HOST", 2000), 50000))


def effective_max_pages(
    *,
    names_claimed: int,
    urls_enqueued: int = 0,
    hits_per_name: int | None = None,
    ceiling: int | None = None,
) -> int:
    """Page budget big enough to consume what this cycle enqueues.

    ``at least names_claimed * hits_per_name * 1.5``, also covering the
    actual enqueue count, then capped by ``IMAGE_HARVEST_NAME_LOOP_MAX_PAGES``.
    """
    hits = (
        int(hits_per_name)
        if hits_per_name is not None
        else sources.hits_per_name_cap()
    )
    hits = max(1, hits)
    claimed = max(0, int(names_claimed))
    needed = max(1, int(claimed * hits * 1.5), int(urls_enqueued or 0))
    cap = int(ceiling) if ceiling is not None else max_pages_per_cycle_default()
    cap = max(1, cap)
    return min(cap, needed)


def apply_name_loop_host_budget() -> bool:
    """Set ``IMAGE_HARVEST_MAX_PAGES_PER_HOST`` for this process if unset.

    Returns True when this function wrote the env var. Respects an explicit
    operator setting of ``IMAGE_HARVEST_MAX_PAGES_PER_HOST`` (shared runner
    knobs stay untouched for other crawl modes).
    """
    existing = os.environ.get("IMAGE_HARVEST_MAX_PAGES_PER_HOST")
    if existing is not None and str(existing).strip() != "":
        return False
    os.environ["IMAGE_HARVEST_MAX_PAGES_PER_HOST"] = str(name_loop_per_host_default())
    return True


def sleep_seconds_default() -> float:
    return max(0.0, _env_float("IMAGE_HARVEST_NAME_LOOP_SLEEP", 15.0))


def cycles_default() -> int:
    """0 / unset → run forever."""
    return max(0, _env_int("IMAGE_HARVEST_NAME_LOOP_CYCLES", 0))


def loop_sources_default() -> list[str]:
    raw = (os.environ.get("IMAGE_HARVEST_NAME_LOOP_SOURCES") or "").strip()
    if raw:
        return [p.strip() for p in raw.split(",") if p.strip()]
    return sources.namesearch_sources()


def feedback_default() -> bool:
    return _env_bool("IMAGE_HARVEST_NAME_LOOP_FEEDBACK", True)


def stop_file_default() -> str:
    return (
        os.environ.get("IMAGE_HARVEST_NAME_LOOP_STOP_FILE")
        or "/opt/aanya/harvest_logs/name_loop.stop"
    ).strip()


def wikidata_enum_enabled() -> bool:
    return _env_bool("IMAGE_HARVEST_WIKIDATA_ENUM_ENABLED", True)


def wikidata_enum_per_cycle() -> int:
    # Raised 60 → 400: measured as the loop's own rate limiter (3h → only
    # wikidata_offset=540, i.e. ~180/hour against a 500/page SPARQL cap).
    return max(1, min(_env_int("IMAGE_HARVEST_WIKIDATA_ENUM_PER_CYCLE", 400), 500))


def categories_per_cycle_default() -> int:
    """How many category/place/occupation seeds to claim + expand per cycle."""
    return max(0, min(_env_int("IMAGE_HARVEST_NAME_LOOP_CATEGORIES_PER_CYCLE", 8), 200))


def category_loop_enabled() -> bool:
    return _env_bool("IMAGE_HARVEST_CATEGORY_LOOP_ENABLED", True)


def category_max_depth_default() -> int:
    return max(0, min(_env_int("IMAGE_HARVEST_CATEGORY_MAX_DEPTH", 2), 3))


def category_max_pages_per_seed_default() -> int:
    return max(1, min(_env_int("IMAGE_HARVEST_CATEGORY_MAX_PAGES_PER_SEED", 60), 2000))


def open_sources_per_category_default() -> int:
    """Hits pulled from the open-institution APIs (Met/Europeana/…) per
    claimed category/place query, on top of Commons category traversal."""
    return max(0, min(_env_int("IMAGE_HARVEST_OPEN_SOURCES_PER_CATEGORY", 20), 200))


# ── Indian public-institution open-web seeds (item: broad institutional
# sources; a small curated, robots.txt-respecting seed list rather than a
# bespoke per-site scraper — reuses the existing scope="open" crawler). ────
#
# Verified LIVE with curl (this project's UA, see fetch.user_agent()) on
# 2026-09-13 — every URL below returned HTTP 200 and is actually crawlable.
# Ordered so the sources most likely to yield photos of ORDINARY Indian
# people (news/press photography, university life) come first, ahead of
# archives/ministries that skew toward documents and officials.
# Removed (confirmed dead, do not re-add without re-verifying live):
#   - https://pib.gov.in/AllReleasem.aspx   -> 403 (blocks this UA)
#   - https://pib.gov.in/PhotoGallery.aspx  -> 403 (blocks this UA)
#   - https://www.india.gov.in/gallery      -> 404 (bad path)
#   - https://www.mygov.in/photo-gallery/   -> 404 (bad path)
INSTITUTION_SEEDS: tuple[str, ...] = (
    "https://www.ddnews.gov.in/",
    "https://photodivision.gov.in/",
    "https://www.thehindu.com/",
    "https://www.iitb.ac.in/",
    "https://www.du.ac.in/",
    "https://www.jnu.ac.in/",
    "https://www.iiit.ac.in/",
    "https://www.nid.edu/",
    "https://www.daiict.ac.in/",
    "https://www.ignca.gov.in/",
    "https://sahitya-akademi.gov.in/",
    "https://www.nationalmuseumindia.gov.in/",
    "https://www.mea.gov.in/",
    "https://www.prsindia.org/",
)


def institution_loop_enabled() -> bool:
    return _env_bool("IMAGE_HARVEST_INSTITUTION_LOOP_ENABLED", True)


def institution_every_n_cycles() -> int:
    """Run the institution open-web crawl leg every Nth cycle (it's a
    heavier, cross-host open-scope crawl — not worth doing every cycle)."""
    return max(1, min(_env_int("IMAGE_HARVEST_INSTITUTION_EVERY_N_CYCLES", 10), 1000))


def institution_max_pages_default() -> int:
    return max(1, min(_env_int("IMAGE_HARVEST_INSTITUTION_MAX_PAGES", 150), 5000))


def _log(msg: str) -> None:
    try:
        sys.stderr.write(msg if msg.endswith("\n") else msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _extract_qid(seed: NameSeed | dict, explicit: str | None = None) -> str:
    if explicit:
        q = str(explicit).strip()
        if q.startswith("Q"):
            return q
    if isinstance(seed, dict):
        q = str(seed.get("qid") or "").strip()
        if q.startswith("Q"):
            return q
        rationale = str(seed.get("notes") or seed.get("rationale") or "")
    else:
        q = str(getattr(seed, "qid", "") or "").strip()
        if q.startswith("Q"):
            return q
        rationale = seed.rationale or ""
    m = _QID_RE.search(rationale)
    return m.group(1) if m else ""


def _seed_to_row(seed: NameSeed, *, source: str | None = None, qid: str = "") -> dict:
    q = qid or _extract_qid(seed)
    return {
        "name": seed.name,
        "gender": seed.gender or None,
        "region": seed.region or None,
        "occupation": seed.occupation or None,
        "source": source or seed.source or "llm",
        "qid": q or None,
        "notes": (seed.rationale or None),
        "priority": 0,
    }


def _resume_inflight(
    state: dict,
    *,
    storage=None,
    fetcher=None,
) -> dict | None:
    """If previous cycle left a running/paused run, finish it first.

    Returns a small resume-result dict, or None when nothing to resume.
    """
    run_id = state.get("last_run_id")
    if not run_id:
        return None
    try:
        run_id = int(run_id)
    except (TypeError, ValueError):
        return None
    run = store.get_run(run_id)
    if not run:
        return None
    status = (run.get("status") or "").lower()
    if status not in ("running", "paused"):
        return None
    _log(f"[name-loop] resuming in-flight run #{run_id} (status={status})")
    try:
        summary = runner.resume(run_id, storage=storage)
    except Exception as exc:
        _log(f"[name-loop] resume of run #{run_id} failed: {exc}")
        store.set_run_status(run_id, "paused")
        return {"resumed_run_id": run_id, "error": str(exc), "summary": ""}
    return {"resumed_run_id": run_id, "summary": summary or "", "error": ""}


def _refill_feedback(
    *,
    batch_size: int,
    previous_run_id: int | None,
    provider,
    offline_names: bool,
    feedback: bool,
) -> dict:
    """LLM/offline leg: found names from last cycle → next batch of seeds."""
    found: list[str] = []
    if feedback and previous_run_id:
        try:
            found = store.person_names_for_run(int(previous_run_id), limit=40)
        except Exception:
            found = []
    exclude = store.name_seed_keys()
    try:
        seeds = namegen.build_next_batch(
            batch_size=batch_size,
            provider=provider,
            exclude=exclude,
            found=found if feedback else None,
            force_offline=bool(offline_names),
        )
    except Exception as exc:
        _log(f"[name-loop] feedback namegen failed: {exc}")
        seeds = []
    rows = [_seed_to_row(s) for s in seeds]
    # Prefer source tag from the seed itself (llm vs offline).
    result = store.add_name_seeds(rows) if rows else {"inserted": 0, "dup": 0, "skipped": 0}
    return {
        "found_sample": found[:10],
        "generated": len(seeds),
        "inserted": int(result.get("inserted") or 0),
        "dup": int(result.get("dup") or 0),
    }


def _refill_wikidata(
    *,
    offset: int,
    occupation_index: int,
    session,
) -> dict:
    """Structured leg: page through real Indian humans via WDQS."""
    if not wikidata_enum_enabled():
        return {
            "inserted": 0,
            "offset": offset,
            "occupation_index": occupation_index,
            "fetched": 0,
        }
    limit = wikidata_enum_per_cycle()
    idx = occupation_index % len(_OCCUPATION_QIDS)
    occ_qid = _OCCUPATION_QIDS[idx]
    try:
        seeds = sources.wikidata_humans(
            offset=offset,
            limit=limit,
            occupation_qid=occ_qid,
            session=session,
        )
    except Exception as exc:
        _log(f"[name-loop] wikidata_humans failed: {exc}")
        seeds = []
    rows = []
    for s in seeds:
        qid = _extract_qid(s)
        rows.append(_seed_to_row(s, source="wikidata", qid=qid))
    result = store.add_name_seeds(rows) if rows else {"inserted": 0, "dup": 0, "skipped": 0}
    # Advance by the SPARQL page size (``limit``). The query pages DISTINCT
    # people in a subquery, so each returned seed ≈ one person and
    # offset+limit walks the next window. A near-empty page means that
    # occupation's window is exhausted → rotate.
    if len(seeds) < max(1, limit // 10):
        next_offset = 0
        next_idx = (idx + 1) % len(_OCCUPATION_QIDS)
    else:
        next_offset = offset + limit
        next_idx = idx
    return {
        "inserted": int(result.get("inserted") or 0),
        "dup": int(result.get("dup") or 0),
        "fetched": len(seeds),
        "offset": next_offset,
        "occupation_index": next_idx,
        "occupation_qid": occ_qid,
    }


def _refill_variants(
    *,
    hit_seeds: list[dict],
    session,
    cap: int = 30,
) -> dict:
    """Cheap variant leg: aliases for names that produced hits (capped)."""
    inserted = 0
    tried = 0
    for seed in hit_seeds:
        if inserted >= cap:
            break
        qid = (seed.get("qid") or "").strip()
        if not qid.startswith("Q"):
            continue
        tried += 1
        try:
            aliases = sources.wikidata_aliases(session, qid, limit=6)
        except Exception:
            continue
        rows = []
        for alias in aliases:
            if not namegen.is_plausible_person_name(alias):
                continue
            rows.append(
                {
                    "name": alias,
                    "source": "variant",
                    "qid": qid,
                    "region": seed.get("region"),
                    "occupation": seed.get("occupation"),
                    "gender": seed.get("gender"),
                    "notes": f"variant of {seed.get('name') or qid}",
                    "priority": -1,  # slightly lower than fresh seeds
                }
            )
        if rows:
            r = store.add_name_seeds(rows)
            inserted += int(r.get("inserted") or 0)
    return {"inserted": inserted, "tried": tried}


# ── category/place/occupation discovery leg (the broad, no-name driver) ──


def _ensure_category_seed_pool() -> int:
    """Seed ``category_seeds`` from the built-in broad pool once (no-op once
    the queue has ANY rows — an operator may have curated their own)."""
    if store.category_seed_count() > 0:
        return 0
    rows = [
        {"category": c, "kind": "commons_category", "source": "builtin", "priority": 0}
        for c in discovery.default_broad_categories()
    ]
    if not rows:
        return 0
    result = store.add_category_seeds(rows)
    return int(result.get("inserted") or 0)


def _http_get_from_session(session):
    """Adapt a ``get_json(url, params)``-style session into the ``http_get``
    callable ``discovery.expand_seeds`` accepts.

    Without this, ``expand_seeds`` falls back to building its OWN real
    ``_RateLimitedSession`` internally, silently bypassing whatever session
    the caller wired up (a real shared session in production — doubling
    concurrent request pressure on Wikimedia — or a test stub, which made an
    early version of this leg issue genuine network calls from hermetic
    tests that pass a mocked session). Reusing the caller's session keeps
    ONE rate limiter per cycle and makes this leg follow the same
    session-injection convention every other discovery leg already uses.
    """
    get_json = getattr(session, "get_json", None)
    if callable(get_json):
        return lambda url, params: get_json(url, params)
    return None


def _discover_categories(
    claimed: list[dict],
    *,
    session,
) -> tuple[list[SourceHit], dict[int, int]]:
    """Expand claimed category/place/occupation seeds into SourceHits.

    Two legs per seed: (1) Commons category traversal — reuses
    ``discovery.expand_seeds``, which already walks subcategories up to
    ``max_depth``; (2) the open-institution APIs (Met/Europeana/PICRYL/
    Smithsonian/NYPL/Flickr Commons) searched on the SAME bare term, so a
    "Category:Farmers of India" seed also queries "Farmers of India" across
    every enabled open source — this is what makes category seeds a genuine
    NEW discovery family, not just a Commons-only leg.
    """
    hits: list[SourceHit] = []
    per_seed: dict[int, int] = {}
    for seed in claimed:
        sid = int(seed.get("id") or 0)
        category = (seed.get("category") or "").strip()
        if not category:
            per_seed[sid] = 0
            continue
        n_before = len(hits)
        try:
            result = discovery.expand_seeds(
                categories=[category],
                max_pages=category_max_pages_per_seed_default(),
                max_depth=category_max_depth_default(),
                http_get=_http_get_from_session(session),
            )
            for h in result.hits:
                if discovery.is_blocked_host(h.url):
                    continue
                hits.append(
                    SourceHit(
                        url=h.url,
                        source=h.source or "commons_category",
                        seed=category,
                        kind=h.kind,
                        title=h.title,
                        license=h.license,
                        attribution=h.attribution,
                        creator=h.creator,
                        credit=h.credit,
                    )
                )
        except Exception as exc:
            _log(f"[name-loop] category expand {category!r}: {exc}")

        query = category.split(":", 1)[-1].replace("_", " ").strip()
        query_cap = open_sources_per_category_default()
        if query and query_cap:
            try:
                hits.extend(
                    open_sources.discover_query(query, session=session, cap=query_cap)
                )
            except Exception as exc:
                _log(f"[name-loop] open-sources {query!r}: {exc}")
        per_seed[sid] = len(hits) - n_before
    return hits, per_seed


def _group_hits(hits: list[SourceHit]) -> dict[tuple, list[tuple[str, int]]]:
    """Group SourceHits like discovery.harvest_discover for enqueue_urls."""
    batch: dict[tuple, list[tuple[str, int]]] = {}
    for hit in hits:
        key = (
            hit.seed or hit.person_name or "",
            "",  # seed_category unused for name loop
            hit.source or "discover",
            hit.license or "",
            hit.attribution or "",
            hit.creator or "",
            hit.credit or "",
        )
        batch.setdefault(key, []).append((hit.url, 0))
    return batch


def run_cycle(
    *,
    names_per_cycle: int | None = None,
    max_pages_per_cycle: int | None = None,
    sources_list: list[str] | None = None,
    provider=None,
    storage=None,
    fetcher=None,
    session=None,
    label: str = "name-loop",
    offline_names: bool = False,
    feedback: bool = True,
    wikidata_offset: int | None = None,
    cycle_number: int | None = None,
    skip_resume: bool = False,
) -> dict:
    """One discovery cycle. Persists loop_state. Never raises for source errors."""
    n_names = names_per_cycle if names_per_cycle is not None else names_per_cycle_default()
    n_names = max(1, int(n_names))
    page_cap = (
        max_pages_per_cycle
        if max_pages_per_cycle is not None
        else max_pages_per_cycle_default()
    )
    page_cap = max(1, int(page_cap))
    src_list = sources_list if sources_list is not None else loop_sources_default()

    state = store.loop_state_get(LOOP_STATE_KEY) or {}
    cycle = int(cycle_number if cycle_number is not None else (state.get("cycle") or 0)) + 1
    prev_run_id = state.get("last_run_id")
    offset = (
        int(wikidata_offset)
        if wikidata_offset is not None
        else int(state.get("wikidata_offset") or 0)
    )
    occ_idx = int(state.get("wikidata_occupation_index") or 0)

    result: dict[str, Any] = {
        "cycle": cycle,
        "names_claimed": 0,
        "categories_claimed": 0,
        "urls_enqueued": 0,
        "hits_by_source": {},
        "run_id": None,
        "resumed": None,
        "refill": {},
        "errors": [],
        "images_delta": 0,
        "human_delta": 0,
        "pending_leftover": 0,
        "max_pages_used": 0,
    }

    # Snapshot corpus before the run for deltas.
    before = store.corpus_window_stats()
    before_images = int(before.get("images") or 0)
    before_human = int(before.get("is_human") or 0)

    if not skip_resume:
        resumed = _resume_inflight(state, storage=storage, fetcher=fetcher)
        if resumed:
            result["resumed"] = resumed

    sess = session or sources._default_session()

    # ── REFILL ───────────────────────────────────────────────────────
    try:
        fb = _refill_feedback(
            batch_size=n_names,
            previous_run_id=int(prev_run_id) if prev_run_id else None,
            provider=provider,
            offline_names=offline_names,
            feedback=feedback,
        )
    except Exception as exc:
        fb = {"error": str(exc), "inserted": 0}
        result["errors"].append(f"feedback: {exc}")
    try:
        wd = _refill_wikidata(offset=offset, occupation_index=occ_idx, session=sess)
        offset = int(wd.get("offset") or offset)
        occ_idx = int(wd.get("occupation_index") or occ_idx)
    except Exception as exc:
        wd = {"error": str(exc), "inserted": 0, "offset": offset, "occupation_index": occ_idx}
        result["errors"].append(f"wikidata: {exc}")
    result["refill"] = {"feedback": fb, "wikidata": wd}
    try:
        cat_seeded = _ensure_category_seed_pool()
        if cat_seeded:
            result["refill"]["categories_seeded"] = cat_seeded
    except Exception as exc:
        result["errors"].append(f"category seed pool: {exc}")

    # ── CLAIM ────────────────────────────────────────────────────────
    claimed = store.claim_name_seeds(n_names) or []
    result["names_claimed"] = len(claimed)

    claimed_categories: list[dict] = []
    if category_loop_enabled():
        try:
            claimed_categories = store.claim_category_seeds(categories_per_cycle_default()) or []
        except Exception as exc:
            result["errors"].append(f"claim categories: {exc}")
    result["categories_claimed"] = len(claimed_categories)

    if not claimed and not claimed_categories:
        store.loop_state_set(
            LOOP_STATE_KEY,
            {
                "cycle": cycle,
                "wikidata_offset": offset,
                "wikidata_occupation_index": occ_idx,
                "updated_at": _now_iso(),
                "last_empty_claim": True,
                "totals": {
                    **(state.get("totals") or {}),
                },
            },
        )
        result["note"] = "no name or category seeds claimed (queues empty)"
        return result

    # ── DISCOVER ─────────────────────────────────────────────────────
    all_hits: list[SourceHit] = []
    hits_by_source: dict[str, int] = {}
    per_name_hits: dict[int, int] = {}
    hit_seeds_for_variants: list[dict] = []

    for seed in claimed:
        name = (seed.get("name") or "").strip()
        sid = int(seed.get("id") or 0)
        qid = (seed.get("qid") or "").strip() or None
        try:
            hits = sources.discover_name(
                name,
                sources=src_list,
                session=sess,
                qid=qid,
            )
        except Exception as exc:
            result["errors"].append(f"discover {name!r}: {exc}")
            hits = []
        per_name_hits[sid] = len(hits)
        if hits:
            hit_seeds_for_variants.append(seed)
        for h in hits:
            all_hits.append(h)
            hits_by_source[h.source] = hits_by_source.get(h.source, 0) + 1

    # Category/place/occupation leg — the broad, no-name discovery driver.
    per_category_hits: dict[int, int] = {}
    if claimed_categories:
        try:
            cat_hits, per_category_hits = _discover_categories(claimed_categories, session=sess)
        except Exception as exc:
            result["errors"].append(f"discover categories: {exc}")
            cat_hits = []
        for h in cat_hits:
            all_hits.append(h)
            hits_by_source[h.source] = hits_by_source.get(h.source, 0) + 1

    result["hits_by_source"] = hits_by_source

    # Variant refill (cheap, capped) — after we know which names hit.
    try:
        variants = _refill_variants(hit_seeds=hit_seeds_for_variants, session=sess)
    except Exception as exc:
        variants = {"error": str(exc), "inserted": 0}
        result["errors"].append(f"variants: {exc}")
    result["refill"]["variants"] = variants

    # ── CREATE RUN + ENQUEUE + RUN ───────────────────────────────────
    run_id: int | None = None
    enqueued = 0
    if all_hits:
        first_url = all_hits[0].url
        # Budget must cover names × hits (with headroom), not a tiny fixed cap.
        # Ceiling stays IMAGE_HARVEST_NAME_LOOP_MAX_PAGES (page_cap).
        pages_override = effective_max_pages(
            names_claimed=len(claimed) + len(claimed_categories),
            urls_enqueued=len(all_hits),
            ceiling=page_cap,
        )
        # If the caller passed an explicit max_pages_per_cycle smaller than
        # the derived need, still honour that as the ceiling (already in page_cap).
        result["max_pages_used"] = pages_override
        hr = runner.HarvestRunner(storage=storage, fetcher=fetcher)
        try:
            run_id, err = hr.start_run(
                [first_url],
                scope="page",
                label=f"{label}-c{cycle}",
                max_pages_override=pages_override,
                max_depth_override=0,
            )
        except Exception as exc:
            err = f"error: start_run raised: {exc}"
            run_id = None
        if err or run_id is None:
            result["errors"].append(err or "start_run failed")
            for seed in claimed:
                store.finish_name_seed(
                    int(seed["id"]),
                    status="used",
                    hits=per_name_hits.get(int(seed["id"]), 0),
                    notes="run_start_failed",
                )
            for seed in claimed_categories:
                store.finish_category_seed(
                    int(seed["id"]),
                    hits=per_category_hits.get(int(seed["id"]), 0),
                    notes="run_start_failed",
                )
        else:
            result["run_id"] = run_id
            # Persist run_id BEFORE the long crawl so a kill can resume.
            store.loop_state_set(
                LOOP_STATE_KEY,
                {
                    "cycle": cycle,
                    "last_run_id": run_id,
                    "run_status": "running",
                    "wikidata_offset": offset,
                    "wikidata_occupation_index": occ_idx,
                    "updated_at": _now_iso(),
                    "started_at": state.get("started_at") or _now_iso(),
                },
            )
            for key, urls in _group_hits(all_hits).items():
                seed_name, _sc, source, license_, attribution, creator, credit = key
                try:
                    enqueued += store.enqueue_urls(
                        int(run_id),
                        urls,
                        seed=seed_name or None,
                        seed_category=None,
                        discovery_source=source,
                        license=license_ or None,
                        attribution=attribution or None,
                        creator=creator or None,
                        credit=credit or None,
                    )
                except Exception as exc:
                    result["errors"].append(f"enqueue: {exc}")
            result["urls_enqueued"] = enqueued
            try:
                hr.run_until_done(int(run_id))
            except Exception as exc:
                result["errors"].append(f"run_until_done: {exc}")
                store.set_run_status(int(run_id), "paused")
            # Honest leftover report: runner marks the run completed when
            # page_cap / per-host budget stops claiming, leaving unprocessed
            # rows as pending (same as other modes — we do NOT rewrite
            # runner frontier behaviour). Log the count so a completed cycle
            # with hundreds still pending is visible.
            try:
                counts = store.frontier_counts(int(run_id)) or {}
                leftover = int(counts.get("pending") or 0)
                result["pending_leftover"] = leftover
                # The frontier is a single shared pool now (store.claim_url) —
                # this cycle's own leftover rows are just as claimable by the
                # NEXT cycle's run as anything else, so also surface the
                # global backlog for visibility (it used to silently grow
                # forever, invisible to any single run's own count).
                global_counts = store.frontier_counts(None) or {}
                global_pending = int(global_counts.get("pending") or 0)
                result["global_pending_leftover"] = global_pending
                if leftover:
                    _log(
                        f"[name-loop] cycle {cycle} run #{run_id}: "
                        f"{leftover} URL(s) still pending after run "
                        f"(max_pages={pages_override}, enqueued={enqueued}) "
                        f"— left pending for resume; raise "
                        f"IMAGE_HARVEST_NAME_LOOP_MAX_PAGES / "
                        f"IMAGE_HARVEST_NAME_LOOP_PER_HOST if this is routine "
                        f"(global backlog across all runs: {global_pending})"
                    )
            except Exception as exc:
                result["errors"].append(f"frontier_counts: {exc}")
            for seed in claimed:
                store.finish_name_seed(
                    int(seed["id"]),
                    status="used",
                    hits=per_name_hits.get(int(seed["id"]), 0),
                )
            for seed in claimed_categories:
                store.finish_category_seed(
                    int(seed["id"]),
                    hits=per_category_hits.get(int(seed["id"]), 0),
                )
    else:
        for seed in claimed:
            store.finish_name_seed(
                int(seed["id"]),
                status="used",
                hits=0,
                notes="no_hits",
            )
        for seed in claimed_categories:
            store.finish_category_seed(int(seed["id"]), hits=0, notes="no_hits")

    # ── Periodic institution open-web leg ────────────────────────────
    # A small curated set of legitimate Indian public-institution URLs,
    # crawled cross-host (scope="open", robots.txt still enforced by the
    # fetch layer) every Nth cycle — reuses the existing open-scope crawler
    # rather than a bespoke per-site scraper. Heavier than a page-scope
    # cycle, so it does not run every time.
    if (
        institution_loop_enabled()
        and INSTITUTION_SEEDS
        and cycle % institution_every_n_cycles() == 0
    ):
        try:
            inst_seeds = [s for s in INSTITUTION_SEEDS if not discovery.is_blocked_host(s)]
            if inst_seeds:
                inst_runner = runner.HarvestRunner(storage=storage, fetcher=fetcher)
                inst_run_id, inst_err = inst_runner.start_run(
                    inst_seeds,
                    scope="open",
                    label=f"{label}-inst-c{cycle}",
                    max_pages_override=institution_max_pages_default(),
                )
                if inst_err:
                    result["errors"].append(f"institution: {inst_err}")
                elif inst_run_id is not None:
                    inst_stats = inst_runner.run_until_done(int(inst_run_id))
                    result["institution"] = {
                        "run_id": inst_run_id,
                        "pages_ok": inst_stats.get("pages_ok"),
                        "images_stored": inst_stats.get("images_stored"),
                    }
        except Exception as exc:
            result["errors"].append(f"institution leg: {exc}")

    after = store.corpus_window_stats()
    result["images_delta"] = int(after.get("images") or 0) - before_images
    result["human_delta"] = int(after.get("is_human") or 0) - before_human

    totals = dict(state.get("totals") or {})
    totals["cycles"] = int(totals.get("cycles") or 0) + 1
    totals["names_claimed"] = int(totals.get("names_claimed") or 0) + result["names_claimed"]
    totals["categories_claimed"] = (
        int(totals.get("categories_claimed") or 0) + result["categories_claimed"]
    )
    totals["urls_enqueued"] = int(totals.get("urls_enqueued") or 0) + enqueued
    totals["images_delta"] = int(totals.get("images_delta") or 0) + result["images_delta"]
    totals["human_delta"] = int(totals.get("human_delta") or 0) + result["human_delta"]
    by_src_tot = dict(totals.get("hits_by_source") or {})
    for k, v in hits_by_source.items():
        by_src_tot[k] = int(by_src_tot.get(k) or 0) + int(v)
    totals["hits_by_source"] = by_src_tot

    store.loop_state_set(
        LOOP_STATE_KEY,
        {
            "cycle": cycle,
            "last_run_id": run_id or prev_run_id,
            "run_status": "completed" if run_id else state.get("run_status"),
            "wikidata_offset": offset,
            "wikidata_occupation_index": occ_idx,
            "updated_at": _now_iso(),
            "started_at": state.get("started_at") or _now_iso(),
            "first_cycle_at": state.get("first_cycle_at") or _now_iso(),
            "totals": totals,
            "last_cycle": {
                "names_claimed": result["names_claimed"],
                "categories_claimed": result["categories_claimed"],
                "urls_enqueued": enqueued,
                "hits_by_source": hits_by_source,
                "images_delta": result["images_delta"],
                "human_delta": result["human_delta"],
                "run_id": run_id,
                "pending_leftover": result.get("pending_leftover") or 0,
                "max_pages_used": result.get("max_pages_used") or 0,
            },
        },
    )
    return result


def loop_summary() -> dict:
    """Current loop_state merged with live corpus counts + rate."""
    state = store.loop_state_get(LOOP_STATE_KEY) or {}
    corpus = store.corpus_window_stats()
    started = state.get("first_cycle_at") or state.get("started_at")
    lifetime = store.corpus_window_stats(since=started) if started else corpus
    queue = store.name_seed_stats()
    category_queue = store.category_seed_stats()
    return {
        "loop_state": state,
        "queue": queue,
        "category_queue": category_queue,
        "corpus": {
            "images": corpus.get("images"),
            "is_human": corpus.get("is_human"),
            "human_named": corpus.get("human_named"),
            "human_face_named": corpus.get("human_face_named"),
        },
        "lifetime_since_loop_start": {
            "since": started,
            "images": lifetime.get("images"),
            "is_human": lifetime.get("is_human"),
            "human_named": lifetime.get("human_named"),
            "human_face_named": lifetime.get("human_face_named"),
            "hours": lifetime.get("hours"),
            "human_per_hour": lifetime.get("human_per_hour"),
        },
        "totals": state.get("totals") or {},
    }


def _parse_iso_utc(ts: str) -> datetime:
    s = (ts or "").strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _format_window_duration(hours: float) -> str:
    """Short label for an equal-length comparison window (e.g. '24 min', '2.5h')."""
    h = max(0.0, float(hours or 0))
    minutes = h * 60.0
    if minutes <= 0:
        return "0 min"
    if minutes < 90:
        return f"{max(1, int(round(minutes)))} min"
    if h < 10:
        return f"{h:.1f}h"
    return f"{h:.3f}h"


def _delta_signed(n: int | float | None) -> str:
    """Format a delta with an explicit sign so growth reads as positive."""
    try:
        v = int(n or 0)
    except (TypeError, ValueError):
        v = 0
    return f"+{v}" if v > 0 else str(v)


def before_after_report(*, since: str | None = None) -> dict:
    """BEFORE vs AFTER corpus evidence around the loop's first cycle (or ``since``).

    Count lines keep the full partitions (all images before the pivot vs all
    since). Rates and DELTA use an equal-length window ending at the pivot so
    BEFORE human/h is comparable to AFTER human/h — not diluted over the
    whole pre-pivot corpus history. DELTA is always AFTER − BEFORE on those
    equal windows (positive when the post-pivot window outpaced the matched
    pre-pivot window).
    """
    state = store.loop_state_get(LOOP_STATE_KEY) or {}
    pivot = (since or "").strip() or state.get("first_cycle_at") or state.get("started_at")
    if not pivot:
        pivot = _now_iso()
    before = store.corpus_window_stats(until=pivot)
    after = store.corpus_window_stats(since=pivot)

    after_hours = float(after.get("hours") or 0)
    before_comparable: dict | None = None
    before_rate_note: str | None = None
    before_rate_window_label = ""
    before_human_per_hour: float | None = None

    if after_hours > 0:
        try:
            pivot_dt = _parse_iso_utc(pivot)
            window_start = (pivot_dt - timedelta(hours=after_hours)).isoformat(
                timespec="seconds"
            )
            before_comparable = store.corpus_window_stats(
                since=window_start, until=pivot
            )
            before_rate_window_label = (
                f"last {_format_window_duration(after_hours)} before pivot"
            )
            # Honest rate only when the equal window actually has corpus data.
            if int(before_comparable.get("images") or 0) <= 0 and int(
                before_comparable.get("is_human") or 0
            ) <= 0:
                before_rate_note = (
                    f"no data in equal-length window ({before_rate_window_label})"
                )
                before_human_per_hour = None
            else:
                before_human_per_hour = before_comparable.get("human_per_hour")
        except (TypeError, ValueError) as exc:
            before_rate_note = f"could not build equal-length before window: {exc}"
            before_comparable = None
    else:
        before_rate_note = (
            "no AFTER window duration yet — cannot compare equal-length BEFORE rate"
        )

    # DELTA over equal windows (fallback: AFTER vs empty before → AFTER counts).
    b_delta = before_comparable if before_comparable is not None else {
        "images": 0,
        "is_human": 0,
        "human_named": 0,
        "human_face_named": 0,
        "occurrences": 0,
    }
    deltas = {
        "images": int(after.get("images") or 0) - int(b_delta.get("images") or 0),
        "is_human": int(after.get("is_human") or 0) - int(b_delta.get("is_human") or 0),
        "human_named": int(after.get("human_named") or 0)
        - int(b_delta.get("human_named") or 0),
        "human_face_named": int(after.get("human_face_named") or 0)
        - int(b_delta.get("human_face_named") or 0),
        "occurrences": int(after.get("occurrences") or 0)
        - int(b_delta.get("occurrences") or 0),
    }
    return {
        "pivot": pivot,
        "before": before,
        "after": after,
        "before_comparable": before_comparable,
        "deltas": deltas,
        "after_by_discovery_source": after.get("by_discovery_source") or {},
        "after_top_seeds": after.get("top_seeds") or [],
        "after_top_discovery_sources": after.get("top_discovery_sources") or [],
        "before_human_per_hour": before_human_per_hour,
        "before_rate_note": before_rate_note,
        "before_rate_window_label": before_rate_window_label,
        "after_human_per_hour": after.get("human_per_hour"),
    }


def _format_before_after(report: dict) -> str:
    b = report.get("before") or {}
    a = report.get("after") or {}
    d = report.get("deltas") or {}
    rate_label = report.get("before_rate_window_label") or "equal-length window before pivot"
    before_rate_note = report.get("before_rate_note")
    before_rate = report.get("before_human_per_hour")
    if before_rate_note:
        before_rate_bit = before_rate_note
    else:
        before_rate_bit = f"human/h ({rate_label})={before_rate}"
    lines = [
        f"Before/after report (pivot={report.get('pivot')})",
        (
            # All-time partition counts — rate is NOT the all-time figure.
            f"BEFORE: images={b.get('images')} human={b.get('is_human')} "
            f"named={b.get('human_named')} face+named={b.get('human_face_named')} "
            f"occ={b.get('occurrences')} pages={b.get('pages')} hosts={b.get('hosts')} "
            f"{before_rate_bit}"
        ),
        (
            f"AFTER:  images={a.get('images')} human={a.get('is_human')} "
            f"named={a.get('human_named')} face+named={a.get('human_face_named')} "
            f"occ={a.get('occurrences')} pages={a.get('pages')} hosts={a.get('hosts')} "
            f"human/h={a.get('human_per_hour')}"
        ),
        (
            # Explicit AFTER − BEFORE so growth reads positive.
            f"DELTA (AFTER − BEFORE): "
            f"images={_delta_signed(d.get('images'))} "
            f"human={_delta_signed(d.get('is_human'))} "
            f"named={_delta_signed(d.get('human_named'))} "
            f"face+named={_delta_signed(d.get('human_face_named'))} "
            f"occ={_delta_signed(d.get('occurrences'))}"
        ),
    ]
    by_src = report.get("after_by_discovery_source") or {}
    if by_src:
        bits = ", ".join(f"{k}={v}" for k, v in list(by_src.items())[:12])
        lines.append(f"AFTER human images by discovery_source: {bits}")
    tops = report.get("after_top_seeds") or []
    if tops:
        bits = ", ".join(f"{t.get('seed')}={t.get('count')}" for t in tops[:10])
        lines.append(f"Top seeds (AFTER): {bits}")
    return "\n".join(lines)


def format_loop_status() -> str:
    """Human-readable status for CLI / tool."""
    s = loop_summary()
    state = s.get("loop_state") or {}
    queue = s.get("queue") or {}
    cat_queue = s.get("category_queue") or {}
    corpus = s.get("corpus") or {}
    life = s.get("lifetime_since_loop_start") or {}
    totals = s.get("totals") or {}
    lines = [
        f"Name-loop status — cycle={state.get('cycle', 0)} "
        f"last_run={state.get('last_run_id')} "
        f"updated={state.get('updated_at')}",
        f"wikidata_offset={state.get('wikidata_offset', 0)} "
        f"occupation_index={state.get('wikidata_occupation_index', 0)}",
        (
            f"name queue: total={queue.get('total', 0)} "
            + ", ".join(f"{k}={v}" for k, v in sorted((queue.get('by_status') or {}).items()))
        ),
        (
            f"category queue: total={cat_queue.get('total', 0)} "
            + ", ".join(
                f"{k}={v}" for k, v in sorted((cat_queue.get('by_status') or {}).items())
            )
        ),
        (
            f"corpus: images={corpus.get('images')} human={corpus.get('is_human')} "
            f"named={corpus.get('human_named')} face+named={corpus.get('human_face_named')}"
        ),
        (
            f"since loop start ({life.get('since')}): "
            f"human={life.get('is_human')} "
            f"human/h={life.get('human_per_hour')} "
            f"hours={life.get('hours')}"
        ),
        (
            f"totals: cycles={totals.get('cycles', 0)} "
            f"names={totals.get('names_claimed', 0)} "
            f"categories={totals.get('categories_claimed', 0)} "
            f"urls={totals.get('urls_enqueued', 0)} "
            f"Δimages={totals.get('images_delta', 0)} "
            f"Δhuman={totals.get('human_delta', 0)}"
        ),
    ]
    return "\n".join(lines)


def run_loop(
    *,
    cycles: int | None = None,
    names_per_cycle: int | None = None,
    max_pages_per_cycle: int | None = None,
    sleep_seconds: float | None = None,
    sources: list[str] | None = None,
    provider=None,
    storage=None,
    fetcher=None,
    label: str = "name-loop",
    offline_names: bool = False,
    feedback: bool = True,
    stop_file: str | None = None,
    wikidata_offset: int | None = None,
) -> str:
    """Run the continuous name-seeded harvest loop. Returns a short summary."""
    global _stop_requested
    _stop_requested = False

    # Log once, at startup, which open-source (bonus) legs are actually
    # active vs skipped — otherwise this wouldn't be visible until whichever
    # cycle first claims a category seed (institution_every_n_cycles apart).
    try:
        open_sources.log_enablement_once()
    except Exception:
        pass

    # Name-loop process: raise per-host budget so upload.wikimedia.org is not
    # silently capped at the shared 40/500 default. Skip if the operator
    # already set IMAGE_HARVEST_MAX_PAGES_PER_HOST.
    if apply_name_loop_host_budget():
        _log(
            f"[name-loop] IMAGE_HARVEST_MAX_PAGES_PER_HOST="
            f"{os.environ.get('IMAGE_HARVEST_MAX_PAGES_PER_HOST')} "
            f"(from IMAGE_HARVEST_NAME_LOOP_PER_HOST; "
            f"operator override not set)"
        )

    max_cycles = cycles if cycles is not None else cycles_default()
    sleep_s = sleep_seconds if sleep_seconds is not None else sleep_seconds_default()
    stop_path = stop_file if stop_file is not None else stop_file_default()
    src_list = sources if sources is not None else loop_sources_default()
    do_feedback = feedback if feedback is not None else feedback_default()

    # Ensure started_at / first_cycle_at exist even before cycle 1.
    existing = store.loop_state_get(LOOP_STATE_KEY) or {}
    if not existing.get("started_at"):
        store.loop_state_set(
            LOOP_STATE_KEY,
            {"started_at": _now_iso(), "first_cycle_at": existing.get("first_cycle_at")},
        )

    in_flight_run: list[int | None] = [None]

    def _on_signal(signum, _frame):
        global _stop_requested
        _stop_requested = True
        _log(f"[name-loop] signal {signum} — will pause after current step")
        rid = in_flight_run[0]
        if rid:
            try:
                store.set_run_status(int(rid), "paused")
            except Exception:
                pass

    prev_int = signal.signal(signal.SIGINT, _on_signal)
    prev_term = signal.signal(signal.SIGTERM, _on_signal)

    totals = {
        "cycles": 0,
        "names_claimed": 0,
        "urls_enqueued": 0,
        "images_delta": 0,
        "human_delta": 0,
    }
    stop_reason = "completed"

    try:
        # Resume any orphaned run once up front (also done inside run_cycle).
        state0 = store.loop_state_get(LOOP_STATE_KEY) or {}
        resumed = _resume_inflight(state0, storage=storage, fetcher=fetcher)
        if resumed and resumed.get("resumed_run_id"):
            _log(f"[name-loop] finished resumed run #{resumed['resumed_run_id']}")

        cycle_i = 0
        while True:
            if _stop_requested:
                stop_reason = "signal"
                break
            if stop_path and os.path.exists(stop_path):
                stop_reason = f"stop_file:{stop_path}"
                _log(f"[name-loop] stop file present ({stop_path}) — exiting")
                break
            if max_cycles and cycle_i >= max_cycles:
                stop_reason = f"cycles={max_cycles}"
                break

            cycle_i += 1
            _log(f"[name-loop] starting cycle {cycle_i}"
                 + (f"/{max_cycles}" if max_cycles else ""))
            try:
                # Pass wikidata_offset only on the first cycle if caller set it.
                wo = wikidata_offset if cycle_i == 1 else None
                out = run_cycle(
                    names_per_cycle=names_per_cycle,
                    max_pages_per_cycle=max_pages_per_cycle,
                    sources_list=src_list,
                    provider=provider,
                    storage=storage,
                    fetcher=fetcher,
                    label=label,
                    offline_names=offline_names,
                    feedback=do_feedback,
                    wikidata_offset=wo,
                    skip_resume=(cycle_i == 1 and resumed is not None),
                )
                in_flight_run[0] = out.get("run_id")
                totals["cycles"] += 1
                totals["names_claimed"] += int(out.get("names_claimed") or 0)
                totals["urls_enqueued"] += int(out.get("urls_enqueued") or 0)
                totals["images_delta"] += int(out.get("images_delta") or 0)
                totals["human_delta"] += int(out.get("human_delta") or 0)
                _log(
                    f"[name-loop] cycle {cycle_i} done: "
                    f"names={out.get('names_claimed')} urls={out.get('urls_enqueued')} "
                    f"run={out.get('run_id')} Δhuman={out.get('human_delta')}"
                )
            except Exception as exc:
                _log(f"[name-loop] cycle {cycle_i} error (continuing): {exc}")
                traceback.print_exc(file=sys.stderr)
                # One cycle's exception must not kill the loop.
            finally:
                in_flight_run[0] = None

            if _stop_requested:
                stop_reason = "signal"
                break
            if stop_path and os.path.exists(stop_path):
                stop_reason = f"stop_file:{stop_path}"
                break
            if max_cycles and cycle_i >= max_cycles:
                stop_reason = f"cycles={max_cycles}"
                break
            if sleep_s > 0:
                # Interruptible sleep.
                end = time.monotonic() + sleep_s
                while time.monotonic() < end:
                    if _stop_requested or (stop_path and os.path.exists(stop_path)):
                        break
                    time.sleep(min(1.0, end - time.monotonic()))
    finally:
        try:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
        except Exception:
            pass

    summary = (
        f"Name-loop stopped ({stop_reason}): "
        f"{totals['cycles']} cycle(s), "
        f"{totals['names_claimed']} names claimed, "
        f"{totals['urls_enqueued']} urls enqueued, "
        f"Δimages={totals['images_delta']}, Δhuman={totals['human_delta']}."
    )
    return summary


def write_stop_file(path: str | None = None) -> str:
    """Create the stop file so a running loop exits cleanly between cycles."""
    p = path or stop_file_default()
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(f"stop requested at {_now_iso()}\n")
        return (
            f"Wrote stop file {p}. The name-loop will exit between cycles. "
            f"To force-stop sooner: kill the process (SIGTERM); the in-flight "
            f"run stays resumable via name-loop-resume / resume_run."
        )
    except OSError as exc:
        return f"error: could not write stop file {p}: {exc}"


def seed_names(
    *,
    names: list[str] | None = None,
    count: int | None = None,
    offline: bool = False,
    provider=None,
    gender: str = "",
    region: str = "",
) -> str:
    """Inject names into the queue without running a cycle."""
    rows: list[dict] = []
    if names:
        for n in names:
            n = " ".join(str(n).split()).strip()
            if not n:
                continue
            if not namegen.is_plausible_person_name(n) and len(n.split()) < 2:
                # Still allow explicit operator injection of short names.
                pass
            rows.append(
                {
                    "name": n,
                    "source": "manual",
                    "gender": gender or None,
                    "region": region or None,
                    "priority": 10,
                }
            )
    if count and int(count) > 0:
        seeds = namegen.build_next_batch(
            batch_size=int(count),
            provider=provider,
            exclude=store.name_seed_keys(),
            force_offline=bool(offline),
        )
        for s in seeds:
            row = _seed_to_row(s)
            if gender:
                row["gender"] = gender
            if region:
                row["region"] = region
            rows.append(row)
    if not rows:
        return "error: name_seed_add requires names or count"
    result = store.add_name_seeds(rows)
    return (
        f"Added name seeds: inserted={result.get('inserted', 0)} "
        f"dup={result.get('dup', 0)} skipped={result.get('skipped', 0)} "
        f"(submitted {len(rows)})."
    )
