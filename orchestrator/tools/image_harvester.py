"""image_harvester — harvest images from the web over HTTP.

Discovers every image a page references (img/srcset/picture/lazy data-*/
og:image/favicons/CSS backgrounds/SVG/data-URIs/video posters), downloads
the bytes, dedupes by sha256 (never re-uploads a duplicate — adds an
occurrence row instead), stores bytes content-addressed in S3 (or a local
backend), and writes rich textual metadata to the dedicated Postgres schema
``image_harvest``.

No vision model ever sees the pixels. An optional text-only LLM pass
(``IMAGE_HARVEST_SUMMARY_ENABLED``) may compress alt/title/caption/nearby
text into a short summary — still never the image itself.

Copyright/provenance: every occurrence keeps page_url, image_url, and
captured_at so attribution and takedown remain answerable.
"""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
from typing import Any

from .base import Tool
from .registry import register

_ACTIONS = (
    "harvest_urls",
    "harvest_site",
    "run_status",
    "list_runs",
    "resume_run",
    "cancel_run",
    "list_images",
    "get_image",
    "search_metadata",
    "stats",
    "dedupe_report",
    "export_manifest",
)


def _parse_urls(urls: Any) -> list[str]:
    if urls is None or urls == "":
        return []
    if isinstance(urls, list):
        out = []
        for u in urls:
            out.extend(_parse_urls(u))
        return out
    text = str(urls).replace(",", "\n")
    return [line.strip() for line in text.splitlines() if line.strip()]


def _image_harvester(
    action: str,
    urls: Any = None,
    site: str = "",
    run_id: int | None = None,
    scope: str = "page",
    include_pattern: str = "",
    exclude_pattern: str = "",
    max_pages: int | None = None,
    max_depth: int | None = None,
    follow_sitemap: bool = False,
    render: bool = False,
    render_seeds: bool = False,
    force: bool = False,
    label: str = "",
    background: bool = False,
    page_url: str = "",
    host: str = "",
    source_kind: str = "",
    min_width: int | None = None,
    min_bytes: int | None = None,
    limit: int = 50,
    offset: int = 0,
    query: str = "",
    has_alt: bool | None = None,
    min_dimension: int | None = None,
    since: str = "",
    format: str = "jsonl",
    sha256: str = "",
    occurrence_id: int | None = None,
) -> str:
    act = (action or "").strip().lower()
    if act not in _ACTIONS:
        return f"error: unknown action {action!r}. Valid: {', '.join(_ACTIONS)}."

    # Lazy imports keep tool discovery cheap if deps are mid-install.
    from orchestrator.image_harvest import report, runner, store
    from orchestrator.image_harvest import sink as sink_mod

    if act == "harvest_urls":
        seed_list = _parse_urls(urls)
        if not seed_list and site:
            seed_list = _parse_urls(site)
        if not seed_list:
            return "error: harvest_urls requires urls (or site as a single URL)"
        if background:
            # Phase 1: run inline; background dispatch is a thin future hook.
            pass
        return runner.harvest(
            seed_list,
            scope="page",
            label=label or None,
            force=force,
            render=bool(render or render_seeds),
        )

    if act == "harvest_site":
        seed_list = _parse_urls(urls)
        seed = (site or "").strip()
        if not seed:
            seed = seed_list[0] if seed_list else ""
        if not seed:
            return "error: harvest_site requires site (a URL to crawl)"
        sc = (scope or "host").lower()
        if sc in ("web", "openweb", "any"):
            sc = "open"
        if sc == "page":
            sc = "host"
        if sc == "open":
            # Multi-seed open-web crawl when urls were provided.
            seeds = seed_list if seed_list else [seed]
        else:
            seeds = [seed]
        return runner.harvest(
            seeds,
            scope=sc,
            label=label or None,
            include_pattern=include_pattern or None,
            exclude_pattern=exclude_pattern or None,
            max_pages_override=max_pages,
            max_depth_override=max_depth,
            follow_sitemap=bool(follow_sitemap),
            force=force,
            render=bool(render or render_seeds),
        )

    if act == "resume_run":
        if run_id is None:
            return "error: resume_run requires run_id"
        return runner.resume(int(run_id))

    if act == "cancel_run":
        if run_id is None:
            return "error: cancel_run requires run_id"
        ok = store.set_run_status(int(run_id), "cancelled")
        if not ok:
            return "error: could not cancel run (database unavailable?)"
        return f"Run #{run_id} marked cancelled. In-flight page fetches finish their current URL, then stop."

    if act == "run_status":
        if run_id is None:
            return "error: run_status requires run_id"
        run = store.get_run(int(run_id))
        if run is None:
            return f"error: run #{run_id} not found (or database unavailable)"
        counts = store.frontier_counts(int(run_id))
        stats = run.get("stats") or {}
        parts = [
            f"Run #{run_id} — status={run.get('status')}",
            f"frontier: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            if counts
            else "frontier: (empty)",
            f"pages_ok={stats.get('pages_ok', 0)} stored={stats.get('images_stored', 0)} "
            f"deduped={stats.get('images_deduped', 0)} bytes={stats.get('bytes_in', 0)}",
        ]
        errs = stats.get("errors") or []
        if errs:
            parts.append(f"last error: {errs[-1]}")
        return "\n".join(parts)

    if act == "list_runs":
        rows = store.list_runs(limit=int(limit or 20), status=None)
        if not rows:
            return "No harvest runs recorded (or database unavailable)."
        lines = []
        for r in rows:
            st = r.get("stats") or {}
            lines.append(
                f"#{r['id']} [{r.get('status')}] scope={r.get('scope')} "
                f"seeds={len(r.get('seeds') or [])} "
                f"stored={st.get('images_stored', '?')} "
                f"started={r.get('started_at')}"
            )
        return "Recent harvest runs:\n" + "\n".join(lines)

    if act == "list_images":
        rows = store.list_images(
            run_id=int(run_id) if run_id is not None else None,
            page_url=page_url or None,
            host=host or None,
            source_kind=source_kind or None,
            min_width=min_width,
            min_bytes=min_bytes,
            limit=int(limit or 50),
            offset=int(offset or 0),
        )
        if not rows:
            return "No images matched."
        lines = []
        for r in rows:
            sha = (r.get("sha256") or "")[:12]
            lines.append(
                f"{sha}… {r.get('width')}x{r.get('height')} "
                f"{r.get('mime')} {report.format_bytes(int(r.get('bytes') or 0))} "
                f"alt={((r.get('alt_snippet') or '')[:40])!r} page={r.get('first_page')}"
            )
        return f"{len(rows)} image(s):\n" + "\n".join(lines)

    if act == "get_image":
        sha = (sha256 or "").strip().lower()
        if not sha:
            return "error: get_image requires sha256"
        img = store.get_image(sha)
        if not img:
            return f"error: no image with sha256 {sha[:16]}…"
        # Presigned URL via the same storage backend.
        try:
            storage = sink_mod.resolve_backend()
            url = storage.presign(img["s3_key"], expires_seconds=900)
        except Exception as exc:
            url = f"(presign failed: {exc})"
        lines = [
            f"sha256: {img['sha256']}",
            f"mime: {img['mime']}  {img.get('width')}x{img.get('height')}  "
            f"{report.format_bytes(int(img.get('bytes') or 0))}",
            f"dhash: {img.get('dhash')}  (stored; Phase 1 does not merge on dHash)",
            f"s3_key: {img.get('s3_key')}",
            f"open (15 min): {url}",
            f"occurrences ({len(img.get('occurrences') or [])}):",
        ]
        for o in img.get("occurrences") or []:
            lines.append(
                f"  - run={o.get('run_id')} kind={o.get('source_kind')} "
                f"page={o.get('page_url')} alt={((o.get('alt') or '')[:60])!r}"
            )
        return "\n".join(lines)

    if act == "search_metadata":
        q = (query or "").strip()
        if not q:
            return "error: search_metadata requires query"
        rows = store.search_metadata(
            q,
            host=host or None,
            source_kind=source_kind or None,
            has_alt=has_alt,
            min_dimension=min_dimension,
            limit=int(limit or 30),
        )
        if not rows:
            return f"No metadata matches for {q!r}."
        lines = []
        for r in rows:
            lines.append(
                f"{(r.get('image_sha256') or '')[:12]}… kind={r.get('source_kind')} "
                f"alt={((r.get('alt') or '')[:50])!r} page={r.get('page_url')}"
            )
        return f"{len(rows)} match(es):\n" + "\n".join(lines)

    if act == "stats":
        st = store.stats(
            run_id=int(run_id) if run_id is not None else None,
            host=host or None,
        )
        if not st:
            return "No stats available (database unavailable or empty corpus)."
        lines = [
            f"images={st.get('images')} occurrences={st.get('occurrences')} "
            f"bytes={report.format_bytes(int(st.get('bytes') or 0))} "
            f"dedupe_ratio={st.get('dedupe_ratio')}",
            "by mime: " + ", ".join(f"{k}={v}" for k, v in (st.get("by_mime") or {}).items()),
            "by source_kind: "
            + ", ".join(f"{k}={v}" for k, v in (st.get("by_source_kind") or {}).items()),
        ]
        return "\n".join(lines)

    if act == "dedupe_report":
        st = store.stats(
            run_id=int(run_id) if run_id is not None else None,
            host=host or None,
        )
        if not st:
            return "No data for dedupe report."
        images = int(st.get("images") or 0)
        occ = int(st.get("occurrences") or 0)
        exact = max(0, occ - images)
        return (
            f"Exact-duplicate rate: {exact} of {occ} occurrences reuse an existing sha256 "
            f"({st.get('dedupe_ratio')} dedupe ratio). "
            f"Near-duplicate clustering is Phase 3 — dHash is stored but not linked yet."
        )

    if act == "export_manifest":
        if run_id is None:
            return "error: export_manifest requires run_id"
        rows = store.export_occurrences(int(run_id))
        # Empty can mean "no rows" or "DB down"; distinguish via get_run.
        if not rows and store.get_run(int(run_id)) is None:
            return "error: database unavailable or run not found"
        out_dir = report.out_dir()
        fmt = (format or "jsonl").lower()
        if fmt not in ("jsonl", "csv"):
            return "error: format must be jsonl or csv"
        path = out_dir / f"run-{run_id}-manifest.{fmt}"
        if fmt == "jsonl":
            with path.open("w", encoding="utf-8") as f:
                for row in rows:
                    # datetime → str
                    safe = {k: (str(v) if hasattr(v, "isoformat") else v) for k, v in row.items()}
                    f.write(json.dumps(safe, ensure_ascii=False) + "\n")
        else:
            if not rows:
                path.write_text("", encoding="utf-8")
            else:
                with path.open("w", encoding="utf-8", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                    w.writeheader()
                    for row in rows:
                        w.writerow(
                            {k: (str(v) if v is not None else "") for k, v in row.items()}
                        )
        return f"Wrote {len(rows)} occurrence(s) to {path}"

    return f"error: unhandled action {act}"


register(
    Tool(
        name="image_harvester",
        description=(
            "Harvest images from the web over HTTP. Discovers image URLs from markup "
            "(img, srcset, picture, lazy data-* attrs, og/twitter image, favicons, CSS "
            "backgrounds, inline SVG, data-URIs, video posters), downloads bytes, "
            "dedupes by sha256 (duplicate bytes → new occurrence row, no re-upload), "
            "stores content-addressed in S3, writes text metadata to the image_harvest "
            "Postgres schema. Actions: harvest_urls, harvest_site, run_status, list_runs, "
            "resume_run, cancel_run, list_images, get_image, search_metadata, stats, "
            "dedupe_report, export_manifest. "
            "IMPORTANT: no vision model is ever sent the image pixels — an optional "
            "text-only summary pass may compress alt/caption/nearby text when "
            "IMAGE_HARVEST_SUMMARY_ENABLED=true. "
            "Be a good web citizen (robots.txt, rate limits, contactable UA). "
            "Keep provenance (page_url, image_url, captured_at) for attribution."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_ACTIONS),
                    "description": "Which operation to perform.",
                },
                "urls": {
                    "description": "One or more page URLs (list or comma/newline-separated string). For harvest_urls.",
                },
                "site": {
                    "type": "string",
                    "description": "Seed URL for harvest_site (or a single URL for harvest_urls).",
                },
                "run_id": {
                    "type": "integer",
                    "description": "Existing run id for status/resume/cancel/list/export.",
                },
                "scope": {
                    "type": "string",
                    "enum": ["page", "host", "subdomains", "path", "list", "open"],
                    "description": (
                        "Crawl scope. Default page for harvest_urls; host for harvest_site. "
                        "Use open for cross-host open-web crawling (follows links to other "
                        "hosts, bounded by per-host / per-page link caps)."
                    ),
                },
                "include_pattern": {
                    "type": "string",
                    "description": "Regex for scope=list.",
                },
                "exclude_pattern": {
                    "type": "string",
                    "description": (
                        "Optional regex of URLs to skip when enqueuing outlinks. "
                        "For scope=open, defaults to IMAGE_HARVEST_OPEN_EXCLUDE_PATTERN "
                        "(or a built-in asset/auth/cart exclude) when empty."
                    ),
                },
                "max_pages": {"type": "integer"},
                "max_depth": {"type": "integer"},
                "follow_sitemap": {"type": "boolean"},
                "render": {
                    "type": "boolean",
                    "description": "Opt-in browser render (Phase 2 — not yet available; returns an informative error).",
                },
                "render_seeds": {"type": "boolean"},
                "force": {
                    "type": "boolean",
                    "description": "Re-extract even if HTML hash unchanged.",
                },
                "label": {"type": "string"},
                "background": {
                    "type": "boolean",
                    "description": "Reserved; Phase 1 runs inline.",
                },
                "page_url": {"type": "string"},
                "host": {"type": "string"},
                "source_kind": {"type": "string"},
                "min_width": {"type": "integer"},
                "min_bytes": {"type": "integer"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
                "query": {
                    "type": "string",
                    "description": "Full-text search query for search_metadata (Postgres FTS, no embeddings).",
                },
                "has_alt": {"type": "boolean"},
                "min_dimension": {"type": "integer"},
                "since": {"type": "string"},
                "format": {
                    "type": "string",
                    "enum": ["jsonl", "csv"],
                    "description": "export_manifest format.",
                },
                "sha256": {"type": "string"},
                "occurrence_id": {"type": "integer"},
            },
            "required": ["action"],
        },
        handler=_image_harvester,
        parallel_safe=False,
    )
)
