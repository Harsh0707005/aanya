"""Frontier worker loop: claim URL → fetch → extract → download → store → occurrence.

Resumable via Postgres leases. Politeness enforced by ``fetch.HostGate``.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from typing import Any, Optional
from urllib.parse import urlparse

from . import extract, fetch, filters, focus, hashing, names, render, report, sink, store, summary
from .extract import ImageCandidate, in_scope, normalize_url


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def max_pages() -> int:
    return _env_int("IMAGE_HARVEST_MAX_PAGES", 200)


def max_depth() -> int:
    return _env_int("IMAGE_HARVEST_MAX_DEPTH", 2)


def max_pages_per_host() -> int:
    return _env_int("IMAGE_HARVEST_MAX_PAGES_PER_HOST", 500)


def per_host_budget(scope: str) -> int:
    """Per-host page budget; open scope uses a smaller default unless overridden."""
    scope_n = (scope or "").lower()
    if scope_n in ("open", "web", "openweb", "any"):
        if "IMAGE_HARVEST_MAX_PAGES_PER_HOST" not in os.environ or (
            os.environ.get("IMAGE_HARVEST_MAX_PAGES_PER_HOST", "").strip() == ""
        ):
            return _env_int("IMAGE_HARVEST_OPEN_MAX_PAGES_PER_HOST", 25)
    return max_pages_per_host()


def max_links_per_page() -> int:
    return _env_int("IMAGE_HARVEST_MAX_LINKS_PER_PAGE", 300)


def max_links_per_host_per_page() -> int:
    return _env_int("IMAGE_HARVEST_MAX_LINKS_PER_HOST_PER_PAGE", 5)


def max_total_bytes() -> int:
    return _env_int("IMAGE_HARVEST_MAX_TOTAL_BYTES", 0)  # 0 = unlimited


def progress_enabled() -> bool:
    """Periodic ``[harvest]`` progress lines. Default ON; set 0/false/off to silence."""
    raw = (os.environ.get("IMAGE_HARVEST_PROGRESS_LOG") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def fetch_deadline_seconds() -> float:
    """Per-URL wall-clock budget inside ``run_until_done``. Default 180s."""
    raw = os.environ.get("IMAGE_HARVEST_FETCH_DEADLINE_SECONDS")
    if raw is None or raw.strip() == "":
        return 180.0
    try:
        return max(1.0, float(raw))
    except ValueError:
        return 180.0


def stall_warn_seconds() -> float:
    raw = os.environ.get("IMAGE_HARVEST_STALL_WARN_SECONDS")
    if raw is None or raw.strip() == "":
        return 60.0
    try:
        return max(15.0, float(raw))
    except ValueError:
        return 60.0


def _log_harvest(line: str) -> None:
    try:
        import sys

        sys.stdout.write(line if line.endswith("\n") else line + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def select_outlinks(
    links,
    *,
    referer_url: str,
    seed: str,
    scope: str,
    include_pattern: str | None = None,
    exclude_pattern: str | None = None,
    max_links: int = 300,
    max_per_host: int = 5,
    depth_cap: int = 2,
    current_depth: int = 0,
) -> list[tuple[str, int]]:
    """Filter, dedupe, and depth-annotate outlinks for enqueue.

    In open scope: cap links per target host and total; a hop to a different
    host resets depth to 0 (host-diverse depth reset). Same-host links that
    would exceed ``depth_cap`` are dropped. Non-open scopes keep depth+1
    behaviour and reject off-scope links via ``in_scope``.
    """
    scope_n = (scope or "page").lower()
    if scope_n in ("web", "openweb", "any"):
        scope_n = "open"
    referer_host = (urlparse(referer_url).hostname or "").lower()
    seen: set[str] = set()
    per_host: dict[str, int] = {}
    out: list[tuple[str, int]] = []

    for link in links or ():
        if not in_scope(
            link,
            seed=seed,
            scope=scope_n,
            include_pattern=include_pattern,
            exclude_pattern=exclude_pattern,
        ):
            continue
        n = normalize_url(link)
        if not n or n in seen:
            continue
        seen.add(n)
        link_host = (urlparse(n).hostname or "").lower()

        if scope_n == "open":
            if link_host != referer_host:
                depth = 0
            else:
                depth = current_depth + 1
                if depth > depth_cap:
                    continue
            count = per_host.get(link_host, 0)
            if count >= max_per_host:
                continue
            if len(out) >= max_links:
                break
            per_host[link_host] = count + 1
            out.append((n, depth))
        else:
            depth = current_depth + 1
            if depth > depth_cap:
                continue
            out.append((n, depth))

    return out


class HarvestRunner:
    def __init__(
        self,
        *,
        storage: sink.Storage | None = None,
        fetcher: fetch.Fetcher | None = None,
        cancel_check=None,
    ):
        self.storage = storage  # resolved lazily so unset-bucket errors are actionable
        self.fetcher = fetcher or fetch.Fetcher()
        self.cancel_check = cancel_check or (lambda: False)
        self._host_page_counts: dict[str, int] = {}
        self._fetched_hosts: set[str] = set()
        self._discovered_hosts: set[str] = set()
        self._lock = threading.Lock()
        self.stats: dict[str, Any] = {
            "pages_ok": 0,
            "pages_error": 0,
            "pages_disallowed": 0,
            "pages_skipped": 0,
            "candidates": 0,
            "candidates_kept": 0,
            "images_stored": 0,
            "images_deduped": 0,
            "bytes_in": 0,
            "distinct_hosts": 0,
            "hosts_discovered": 0,
            "dropped": {},
            "dropped_total": 0,
            "analyzed": 0,
            "human_hits": 0,
            "errors": [],
            "render_attempts": 0,
            "render_used": 0,
            "render_errors": 0,
            "render_candidates": 0,
            "http_only_pages": 0,
            "rendered_pages": 0,
        }

    def _get_storage(self) -> sink.Storage:
        if self.storage is not None:
            return self.storage
        try:
            self.storage = sink.resolve_backend()
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        return self.storage

    def _bucket_label(self) -> str:
        st = self._get_storage()
        if isinstance(st, sink.S3Storage):
            return st.bucket
        return "local"

    def start_run(
        self,
        seeds: list[str],
        *,
        scope: str = "page",
        label: str | None = None,
        include_pattern: str | None = None,
        exclude_pattern: str | None = None,
        max_pages_override: int | None = None,
        max_depth_override: int | None = None,
        follow_sitemap: bool = False,
        force: bool = False,
        render: bool = False,
    ) -> tuple[Optional[int], str]:
        """Create a run + seed the frontier. Returns (run_id, error_or_empty)."""
        if render:
            # Phase 1: flag is recognised but browser render is deferred.
            return None, (
                "error: render=true is not yet available in Phase 1 "
                "(browser render escalation is Phase 2). Re-run without render, "
                "or wait for Phase 2."
            )
        try:
            self._get_storage()
        except RuntimeError as exc:
            msg = str(exc)
            if "IMAGE_HARVEST_S3_BUCKET" in msg:
                return None, "error: IMAGE_HARVEST_S3_BUCKET is not set"
            return None, f"error: {msg}"

        normalised = []
        for s in seeds:
            n = normalize_url(s) or (s.strip() if s else "")
            if n and n.startswith("http"):
                normalised.append(n)
        if not normalised:
            return None, "error: no valid http(s) seed URLs"

        scope_n = (scope or "page").lower()
        if scope_n in ("web", "openweb", "any"):
            scope_n = "open"
        excl = exclude_pattern
        if scope_n == "open" and not excl:
            excl = extract.default_open_exclude_pattern()

        config = {
            "max_pages": max_pages_override or max_pages(),
            "max_depth": max_depth_override if max_depth_override is not None else max_depth(),
            "follow_sitemap": follow_sitemap,
            "force": force,
            "scope": scope_n,
            "ua": fetch.user_agent(),
            "exclude_pattern": excl,
        }
        run_id = store.create_run(
            seeds=normalised,
            scope=scope_n,
            label=label,
            include_pattern=include_pattern,
            config=config,
        )
        if run_id is None:
            return None, "error: database unavailable (DATABASE_URL / Postgres)"

        for u in normalised:
            h = (urlparse(u).hostname or "").lower()
            if h:
                self._discovered_hosts.add(h)
        store.enqueue_urls(run_id, [(u, 0) for u in normalised])
        if follow_sitemap and scope_n != "page":
            self._seed_sitemaps(run_id, normalised[0], exclude_pattern=excl)
        return run_id, ""

    def _seed_sitemaps(
        self,
        run_id: int,
        seed: str,
        *,
        exclude_pattern: str | None = None,
    ) -> None:
        # Best-effort: fetch /sitemap.xml and enqueue <loc> URLs in scope.
        host = urlparse(seed).hostname or ""
        sm_url = f"{urlparse(seed).scheme}://{host}/sitemap.xml"
        result = self.fetcher.fetch(sm_url, check_robots=True)
        if not result.ok:
            return
        import re

        locs = re.findall(r"<loc>\s*([^<]+)\s*</loc>", result.content.decode("utf-8", "ignore"))
        run = store.get_run(run_id) or {}
        scope = run.get("scope") or "host"
        include = run.get("include_pattern")
        excl = exclude_pattern
        if excl is None:
            excl = (run.get("config") or {}).get("exclude_pattern")
        batch = []
        for loc in locs[:500]:
            n = normalize_url(loc.strip())
            if n and in_scope(
                n,
                seed=seed,
                scope=scope,
                include_pattern=include,
                exclude_pattern=excl,
            ):
                batch.append((n, 1))
                h = (urlparse(n).hostname or "").lower()
                if h:
                    self._discovered_hosts.add(h)
        if batch:
            store.enqueue_urls(run_id, batch)

    def run_until_done(self, run_id: int) -> dict:
        render.reset_render_budget()
        # Global reclaim: the frontier is a single shared pool across every
        # run (see store.claim_url's docstring), so a lease stuck under a
        # DIFFERENT run_id must be reclaimed too, or it can sit forever.
        reclaimed = store.reclaim_stale_leases(
            None, max_attempts=fetch.max_retries()
        )
        if reclaimed:
            _log_harvest(
                f"[harvest] run={run_id} reclaimed {reclaimed} stale "
                f"fetching lease(s) back to pending"
            )
        run = store.get_run(run_id)
        if not run:
            self.stats["errors"].append("run not found")
            return self.stats
        if run["status"] == "cancelled":
            return self.stats

        config = run.get("config") or {}
        page_cap = int(config.get("max_pages") or max_pages())
        depth_cap = int(config.get("max_depth") if config.get("max_depth") is not None else max_depth())
        force = bool(config.get("force"))
        scope = run.get("scope") or "page"
        include = run.get("include_pattern")
        exclude = config.get("exclude_pattern")
        if (scope or "").lower() in ("open", "web", "openweb", "any") and not exclude:
            exclude = extract.default_open_exclude_pattern()
        seeds = list(run.get("seeds") or [])
        seed0 = seeds[0] if seeds else ""

        # Was capped at host_concurrency()*4, which (at the default
        # host_concurrency=1) silently limited the whole crawl to ~4-way
        # concurrency no matter how high http_concurrency was raised —
        # measured in production as the crawler idling at 10% CPU while
        # thousands of URLs sat pending. The HostGate already enforces the
        # real per-host limit (its own semaphore + token bucket); the global
        # pool here should simply be able to use the full http_concurrency
        # budget to fan out across DISTINCT hosts (claim_url's host-diverse
        # ordering is what makes that fanout actually land on many hosts).
        workers = max(1, fetch.http_concurrency())
        processed = 0
        idle_rounds = 0
        last_progress_t = 0.0
        last_progress_pages = 0
        last_completion_t = time.monotonic()
        show_progress = progress_enabled()
        deadline_s = fetch_deadline_seconds()
        stall_s = stall_warn_seconds()
        last_stall_warn_t = 0.0
        last_reclaim_t = time.monotonic()

        def _emit_progress(*, force_line: bool = False) -> None:
            nonlocal last_progress_t, last_progress_pages
            if not show_progress and not force_line:
                return
            now = time.monotonic()
            pages_ok = int(self.stats.get("pages_ok") or 0)
            if (
                force_line
                or (pages_ok - last_progress_pages >= 25)
                or (now - last_progress_t >= 10.0)
            ):
                hosts = len(self._fetched_hosts) or int(self.stats.get("distinct_hosts") or 0)
                # GLOBAL counts, not run-scoped: the frontier is one shared
                # pool (store.claim_url), so this is what actually predicts
                # whether the next claim will find work.
                counts = store.frontier_counts(None) or {}
                line = (
                    f"[harvest] run={run_id} pages_ok={pages_ok} "
                    f"hosts={hosts} candidates={self.stats.get('candidates', 0)} "
                    f"stored={self.stats.get('images_stored', 0)} "
                    f"deduped={self.stats.get('images_deduped', 0)} "
                    f"bytes_in={self.stats.get('bytes_in', 0)} "
                    f"pending={counts.get('pending', 0)} "
                    f"fetching={counts.get('fetching', 0)}\n"
                )
                _log_harvest(line)
                last_progress_t = now
                last_progress_pages = pages_ok

        _emit_progress(force_line=True)

        while processed < page_cap:
            if self.cancel_check():
                store.set_run_status(run_id, "cancelled")
                self.stats["status"] = "cancelled"
                break
            run_row = store.get_run(run_id)
            if run_row and run_row.get("status") == "cancelled":
                self.stats["status"] = "cancelled"
                break

            total_cap = max_total_bytes()
            if total_cap and self.stats["bytes_in"] >= total_cap:
                self.stats["errors"].append(f"max_total_bytes {total_cap} reached")
                break

            now = time.monotonic()
            if now - last_reclaim_t >= 30.0:
                # Global: a lease can now be stuck under any run_id (see
                # store.claim_url), not just this one.
                n = store.reclaim_stale_leases(
                    None, max_attempts=fetch.max_retries()
                )
                if n:
                    _log_harvest(
                        f"[harvest] run={run_id} reclaimed {n} stale "
                        f"fetching lease(s) back to pending"
                    )
                last_reclaim_t = now

            if now - last_completion_t >= stall_s and now - last_stall_warn_t >= stall_s:
                stall_counts = store.frontier_counts(None) or {}
                stall_pending = stall_counts.get("pending", 0)
                stall_fetching = stall_counts.get("fetching", 0)
                _log_harvest(
                    f"[harvest] run={run_id} WARNING: no URL completed for "
                    f"{int(now - last_completion_t)}s "
                    f"(pages_ok={self.stats.get('pages_ok', 0)} "
                    f"stored={self.stats.get('images_stored', 0)} "
                    f"global_pending={stall_pending} global_fetching={stall_fetching})"
                )
                last_stall_warn_t = now
                # A stall with GLOBAL pending work sitting there is a bug —
                # the whole point of the shared frontier is that this can't
                # happen — so don't just log it and keep idling on the
                # 30s/idle_rounds throttles: re-adopt/re-claim immediately.
                if stall_pending > 0:
                    n = store.reclaim_stale_leases(
                        None, max_attempts=fetch.max_retries()
                    )
                    _log_harvest(
                        f"[harvest] run={run_id} WARNING: stalled with "
                        f"{stall_pending} pending URL(s) globally claimable — "
                        f"forcing an immediate reclaim ({n} lease(s) freed)"
                    )
                    last_reclaim_t = now

            claimed = []
            for _ in range(workers):
                row = store.claim_url(run_id, max_attempts=fetch.max_retries())
                if row:
                    claimed.append(row)
            if not claimed:
                idle_rounds += 1
                # GLOBAL counts: whether this run can still find work depends
                # on the whole shared frontier, not what this run itself
                # discovered — a run must never idle out just because ITS
                # OWN backlog looks empty while thousands of already-
                # discovered URLs from other runs sit claimable.
                counts = store.frontier_counts(None)
                # Only pending/fetching keep the loop alive. Exhausted ``error``
                # rows are not claimable (attempts >= max), so counting them as
                # pending pinned the runner forever after deadline-abandons.
                pending = counts.get("pending", 0)
                fetching = counts.get("fetching", 0)
                if pending == 0 and fetching == 0:
                    break
                if idle_rounds > 3:
                    n = store.reclaim_stale_leases(
                        None, max_attempts=fetch.max_retries()
                    )
                    if n:
                        _log_harvest(
                            f"[harvest] run={run_id} reclaimed {n} stale "
                            f"fetching lease(s) back to pending"
                        )
                    idle_rounds = 0
                _emit_progress()
                time.sleep(0.2)
                continue
            idle_rounds = 0

            def _one(row):
                return self._process_url(
                    run_id,
                    row,
                    scope=scope,
                    include_pattern=include,
                    exclude_pattern=exclude,
                    seed=seed0,
                    depth_cap=depth_cap,
                    force=force,
                    page_cap=page_cap,
                )

            if len(claimed) == 1:
                try:
                    _one(claimed[0])
                except Exception as exc:
                    self.stats["errors"].append(str(exc))
                    store.finish_url(
                        claimed[0]["id"],
                        status="error",
                        error=f"worker exception: {exc}",
                    )
                processed += 1
                last_completion_t = time.monotonic()
            else:
                # wait=False on shutdown so an abandoned (deadline) future that
                # is still winding down its own HTTP timeout cannot pin the
                # whole batch forever.
                pool = ThreadPoolExecutor(max_workers=len(claimed))
                fut_to_row = {pool.submit(_one, r): r for r in claimed}
                pending_futs = set(fut_to_row)
                started = {f: time.monotonic() for f in pending_futs}
                try:
                    while pending_futs:
                        done, pending_futs = wait(
                            pending_futs,
                            timeout=1.0,
                            return_when=FIRST_COMPLETED,
                        )
                        for f in done:
                            row = fut_to_row[f]
                            try:
                                f.result()
                            except Exception as exc:
                                self.stats["errors"].append(str(exc))
                                store.finish_url(
                                    row["id"],
                                    status="error",
                                    error=f"worker exception: {exc}",
                                )
                            processed += 1
                            last_completion_t = time.monotonic()
                        now = time.monotonic()
                        abandoned = []
                        for f in list(pending_futs):
                            if now - started[f] >= deadline_s:
                                abandoned.append(f)
                        for f in abandoned:
                            row = fut_to_row[f]
                            pending_futs.discard(f)
                            err = (
                                f"fetch deadline exceeded "
                                f"({int(deadline_s)}s) — abandoned"
                            )
                            store.finish_url(
                                row["id"],
                                status="error",
                                error=err,
                                exhaust_retries=True,
                            )
                            with self._lock:
                                self.stats["pages_error"] += 1
                                self.stats["errors"].append(f"{row['url']}: {err}")
                            _log_harvest(
                                f"[harvest] run={run_id} abandoned "
                                f"url_id={row['id']} after {int(deadline_s)}s: "
                                f"{row['url'][:120]}"
                            )
                            processed += 1
                            last_completion_t = time.monotonic()
                            # Best-effort cancel (only works if not started).
                            f.cancel()
                        _emit_progress()
                finally:
                    pool.shutdown(wait=False, cancel_futures=False)
            store.heartbeat(run_id)
            _emit_progress()

        # Optional text-only summary pass (never sends pixels).
        try:
            sp = summary.run_summary_pass(run_id)
            self.stats["summary_pass"] = sp
        except Exception as exc:
            self.stats["summary_pass"] = {"skipped": str(exc)}

        self.stats["distinct_hosts"] = len(self._fetched_hosts)
        self.stats["hosts_discovered"] = len(self._discovered_hosts)

        status = self.stats.get("status") or "completed"
        store.update_run_stats(run_id, self.stats, status=status)
        path = report.write_report(run_id, {**self.stats, "status": status}, label=run.get("label"))
        self.stats["report_path"] = str(path)
        self.stats["status"] = status
        return self.stats

    def _process_url(
        self,
        run_id: int,
        row: dict,
        *,
        scope: str,
        include_pattern: str | None,
        exclude_pattern: str | None,
        seed: str,
        depth_cap: int,
        force: bool,
        page_cap: int,
    ) -> None:
        url = row["url"]
        depth = int(row["depth"])
        host = row["host"]
        url_id = row["id"]
        host_budget = per_host_budget(scope)

        with self._lock:
            n_host = self._host_page_counts.get(host, 0)
            if n_host >= host_budget:
                store.finish_url(url_id, status="skipped", error="max_pages_per_host")
                self.stats["pages_skipped"] += 1
                return
            # Also respect global page cap for ok pages.
            if self.stats["pages_ok"] >= page_cap:
                store.finish_url(url_id, status="skipped", error="max_pages")
                self.stats["pages_skipped"] += 1
                return

        result = self.fetcher.fetch(url)
        if not result.ok and result.error.startswith("disallowed"):
            store.finish_url(url_id, status="disallowed", error=result.error)
            with self._lock:
                self.stats["pages_disallowed"] += 1
            return
        if not result.ok:
            store.finish_url(
                url_id,
                status="error",
                http_status=result.status_code or None,
                error=result.error,
                retry_after_seconds=result.retry_after,
            )
            with self._lock:
                self.stats["pages_error"] += 1
                self.stats["errors"].append(f"{url}: {result.error}")
            return

        final_url = normalize_url(result.url) or result.url
        ctype = (result.content_type or "").split(";", 1)[0].strip().lower()

        # Direct image URL (e.g. upload.wikimedia.org thumb from discovery) —
        # ingest as a single candidate instead of trying to parse binary as HTML.
        if ctype.startswith("image/") or hashing.is_plausible_image(
            result.content, result.content_type
        ):
            self._ingest_direct_image(
                run_id,
                url_id,
                row,
                final_url,
                result,
                page_cap=page_cap,
                host=host,
            )
            return

        html = result.content
        html_sha = hashlib.sha256(html).hexdigest()
        page_id = store.upsert_page(
            final_url,
            last_status=result.status_code,
            html_sha256=html_sha,
            render_mode="http",
        )
        if page_id is None:
            store.finish_url(url_id, status="error", error="db upsert_page failed")
            return

        # Unchanged HTML short-circuit.
        if not force:
            # upsert_page already wrote the new hash; check via a prior visit.
            # Simpler Phase-1 approach: skip only when a visit for this run
            # already exists with the same html_sha (re-claim after crash).
            pass

        # Linked CSS (up to 5).
        linked: list[tuple[str, str]] = []
        for href in extract.stylesheet_hrefs(html.decode("utf-8", "ignore"), final_url, limit=5):
            css_r = self.fetcher.fetch(href, referer=final_url, accept="text/css,*/*;q=0.1")
            if css_r.ok:
                linked.append((css_r.url, css_r.content.decode("utf-8", "ignore")))

        extraction = extract.extract_images(
            html.decode("utf-8", "ignore"), final_url, linked_css=linked
        )

        kept, drop_counts = filters.filter_candidates(extraction.candidates)
        render_mode = "http"
        total_candidates = len(extraction.candidates)

        # Browser-render escalation: only when the static/HTTP extraction
        # under-yielded (see render.should_escalate — default: zero kept
        # candidates). HTTP stays the fast default for every other page.
        if (
            render.render_enabled()
            and render.should_escalate(len(kept))
            and not render.is_render_skip_host(host)
        ):
            with self._lock:
                self.stats["render_attempts"] += 1
            rr = render.render_page(final_url)
            if rr.ok and rr.html:
                rendered_extraction = extract.extract_images(rr.html, rr.url or final_url)
                rendered_kept, rendered_drops = filters.filter_candidates(
                    rendered_extraction.candidates
                )
                # Merge in only NEW candidates (dedupe by image_url) — the
                # static pass may have already found some of the same images.
                existing_urls = {c.image_url for c in kept}
                new_candidates = [
                    c for c in rendered_kept if c.image_url not in existing_urls
                ]
                if new_candidates:
                    kept = kept + new_candidates
                    total_candidates += len(rendered_extraction.candidates)
                    if not extraction.page_title and rendered_extraction.page_title:
                        extraction.page_title = rendered_extraction.page_title
                    render_mode = "js"
                    with self._lock:
                        self.stats["render_used"] += 1
                        self.stats["render_candidates"] += len(new_candidates)
                    for reason, n in rendered_drops.items():
                        for _ in range(n):
                            with self._lock:
                                filters.record_drop(self.stats, reason)
            elif not rr.ok and rr.error:
                with self._lock:
                    self.stats["render_errors"] += 1

        # Persist page/visit metadata AFTER the render decision so
        # render_mode/js_heavy reflect what actually happened on this page —
        # exposes, per page, which fetch path (http vs js) was used.
        store.upsert_page(
            final_url,
            title=extraction.page_title,
            last_status=result.status_code,
            render_mode=render_mode,
            js_heavy=(render_mode == "js"),
        )
        store.upsert_visit(
            run_id,
            page_id,
            render_mode=render_mode,
            http_status=result.status_code,
            html_sha256=html_sha,
            bytes_read=len(html),
            candidates_found=total_candidates,
        )

        with self._lock:
            self.stats["pages_ok"] += 1
            self.stats["bytes_in"] += len(html)
            self.stats["candidates"] += total_candidates
            self.stats["candidates_kept"] += len(kept)
            if render_mode == "js":
                self.stats["rendered_pages"] += 1
            else:
                self.stats["http_only_pages"] += 1
            for reason, n in drop_counts.items():
                for _ in range(n):
                    filters.record_drop(self.stats, reason)
            self._host_page_counts[host] = self._host_page_counts.get(host, 0) + 1
            if host:
                self._fetched_hosts.add(host)

        # Enqueue outlinks when crawling (select_outlinks enforces depth_cap).
        # Link-followed pages do NOT inherit discovery seed (leave seed NULL).
        if scope != "page":
            batch = select_outlinks(
                extraction.links,
                referer_url=final_url,
                seed=seed,
                scope=scope,
                include_pattern=include_pattern,
                exclude_pattern=exclude_pattern,
                max_links=max_links_per_page(),
                max_per_host=max_links_per_host_per_page(),
                depth_cap=depth_cap,
                current_depth=depth,
            )
            if batch:
                with self._lock:
                    for link_url, _d in batch:
                        h = (urlparse(link_url).hostname or "").lower()
                        if h:
                            self._discovered_hosts.add(h)
                store.enqueue_urls(run_id, batch, referer_page_id=page_id)

        page_meta = {
            "page_title": extraction.page_title or "",
            "site_name": extraction.site_name or "",
            "page_topic": extraction.page_topic or "",
            "path_section": extraction.path_section or "",
            "seed": row.get("seed") or None,
            "seed_category": row.get("seed_category") or None,
            "discovery_source": row.get("discovery_source") or None,
            "license": row.get("license") or None,
            "attribution": row.get("attribution") or None,
            "creator": row.get("creator") or None,
            "credit": row.get("credit") or None,
        }

        # Download + store each kept candidate (furniture already filtered).
        for cand in kept:
            self._ingest_candidate(run_id, page_id, final_url, cand, page_meta=page_meta)

        store.finish_url(url_id, status="fetched", http_status=result.status_code)

    def _ingest_direct_image(
        self,
        run_id: int,
        url_id: int,
        row: dict,
        final_url: str,
        result: fetch.FetchResult,
        *,
        page_cap: int,
        host: str,
    ) -> None:
        """Ingest a frontier URL that resolved to image bytes (no HTML parse)."""
        page_id = store.upsert_page(
            final_url,
            last_status=result.status_code,
            html_sha256=hashlib.sha256(result.content).hexdigest(),
            render_mode="http",
            title=row.get("seed") or "",
        )
        if page_id is None:
            store.finish_url(url_id, status="error", error="db upsert_page failed")
            return
        store.upsert_visit(
            run_id,
            page_id,
            render_mode="http",
            http_status=result.status_code,
            html_sha256=hashlib.sha256(result.content).hexdigest(),
            bytes_read=len(result.content),
            candidates_found=1,
        )
        with self._lock:
            self.stats["pages_ok"] += 1
            self.stats["bytes_in"] += len(result.content)
            self.stats["candidates"] += 1
            self.stats["candidates_kept"] += 1
            self._host_page_counts[host] = self._host_page_counts.get(host, 0) + 1
            if host:
                self._fetched_hosts.add(host)

        from .extract import ImageCandidate

        cand = ImageCandidate(
            image_url=final_url,
            source_kind="img",
            alt=row.get("seed") or "",
            title=row.get("seed") or "",
            data_bytes=result.content,
        )
        page_meta = {
            "page_title": row.get("seed") or "",
            "site_name": "",
            "page_topic": "",
            "path_section": "",
            "seed": row.get("seed") or None,
            "seed_category": row.get("seed_category") or None,
            "discovery_source": row.get("discovery_source") or None,
            "license": row.get("license") or None,
            "attribution": row.get("attribution") or None,
            "creator": row.get("creator") or None,
            "credit": row.get("credit") or None,
        }
        self._ingest_candidate(run_id, page_id, final_url, cand, page_meta=page_meta)
        store.finish_url(url_id, status="fetched", http_status=result.status_code)

    def _ingest_candidate(
        self,
        run_id: int,
        page_id: int,
        page_url: str,
        cand: ImageCandidate,
        *,
        page_meta: dict | None = None,
    ) -> None:
        data: Optional[bytes] = cand.data_bytes
        final_image_url = cand.image_url
        http_status = None
        err = None
        page_meta = page_meta or {}

        if data is None:
            # Skip non-http sentinel URLs (inline-svg already has data_bytes).
            if cand.image_url.startswith("inline-svg:"):
                return
            # robots checked for the image URL too (Fetcher does this).
            img_r = self.fetcher.fetch_image(cand.image_url, referer=page_url)
            if not img_r.ok:
                err = img_r.error
                http_status = img_r.status_code or None
                # Still record a failed occurrence? Skip if we have no bytes
                # and no sha — can't attach to images table without bytes.
                return
            data = img_r.content
            final_image_url = img_r.url
            http_status = img_r.status_code
            if not hashing.is_plausible_image(data, img_r.content_type):
                return

        try:
            storage = self._get_storage()
        except RuntimeError:
            return

        ident = hashing.identify(data)

        from pathlib import PurePosixPath

        filename = ""
        try:
            filename = PurePosixPath(urlparse(final_image_url).path).name
        except Exception:
            pass

        # Post-decode furniture gate — junk never enters the bucket.
        decoded_drop = filters.drop_reason_decoded(
            width=ident.width,
            height=ident.height,
            filename=filename,
            alt=cand.alt or "",
            title=cand.title or "",
            source_kind=cand.source_kind,
        )
        if decoded_drop is not None:
            with self._lock:
                filters.record_drop(self.stats, decoded_drop.reason)
            return

        # DB lookup short-circuit: if we already know this sha256, skip PUT.
        already = store.image_exists(ident.sha256)
        key = sink.s3_key_for(ident.sha256, ident.ext)
        uploaded = False
        if already or storage.exists(key):
            uploaded = False
        else:
            _, key, uploaded = sink.store_bytes(
                data, storage, identity=ident, origin_url=final_image_url
            )

        store.upsert_image(
            sha256=ident.sha256,
            mime=ident.mime,
            bytes_len=ident.bytes_len,
            width=ident.width,
            height=ident.height,
            dhash=ident.dhash,  # stored; Phase 1 never merges on dHash
            s3_bucket=self._bucket_label(),
            s3_key=key,
        )

        # Inline local focus analysis (OpenCV when available; never remote vision).
        try:
            analysis = focus.analyze_image(
                data,
                meta={
                    "alt": cand.alt or "",
                    "title": cand.title or "",
                    "figcaption": cand.figcaption or "",
                    "caption": cand.caption or "",
                    "nearby_text": cand.nearby_text or "",
                    "filename": filename,
                },
            )
            store.update_image_analysis(ident.sha256, **analysis.as_store_kwargs())
            with self._lock:
                self.stats["analyzed"] = int(self.stats.get("analyzed", 0) or 0) + 1
                if analysis.is_human or analysis.focus_hit:
                    self.stats["human_hits"] = int(self.stats.get("human_hits", 0) or 0) + 1
        except Exception as exc:
            with self._lock:
                self.stats["errors"].append(f"analyze {ident.sha256[:12]}: {exc}")

        section = (cand.section or "").strip() or (page_meta.get("path_section") or "") or None
        seed = page_meta.get("seed") or ""
        discovery_source = page_meta.get("discovery_source") or ""
        text_signals: dict = {
            "alt": cand.alt or "",
            "title": cand.title or "",
            "aria_label": cand.aria_label or "",
            "figcaption": cand.figcaption or "",
            "caption": cand.caption or "",
            "nearby_text": cand.nearby_text or "",
            "page_title": page_meta.get("page_title") or "",
            "page_topic": page_meta.get("page_topic") or "",
            "filename": filename,
            "image_url": final_image_url or cand.image_url,
            "seed": seed,
            "discovery_source": discovery_source,
        }
        # Only set seed_is_person when True (or an explicit page_meta flag).
        # Omitting False lets the heuristic fall back to name-plausibility for
        # non-precise sources (e.g. commons_search) that still carry a real name.
        _precise = {"commons_depicts", "wikidata_p18", "wikidata"}
        if "seed_is_person" in page_meta and page_meta.get("seed_is_person") is not None:
            text_signals["seed_is_person"] = bool(page_meta.get("seed_is_person"))
        elif str(discovery_source).strip().lower() in _precise:
            text_signals["seed_is_person"] = True
        if text_signals.get("seed_is_person"):
            text_signals["seed_person"] = seed
        # Always run the offline heuristic; optional LLM pass later merges.
        extracted = names.extract_names_heuristic(text_signals)

        store.upsert_occurrence(
            image_sha256=ident.sha256,
            page_id=page_id,
            run_id=run_id,
            source_kind=cand.source_kind,
            image_url=cand.image_url,
            position=cand.position,
            final_image_url=final_image_url,
            filename=filename or None,
            srcset_descriptor=cand.srcset_descriptor or None,
            alt=cand.alt or None,
            title=cand.title or None,
            aria_label=cand.aria_label or None,
            figcaption=cand.figcaption or None,
            caption=cand.caption or None,
            nearby_text=cand.nearby_text or None,
            width_attr=cand.width_attr,
            height_attr=cand.height_attr,
            http_status=http_status,
            error=err,
            person_names=extracted.person_names or None,
            person_roles=extracted.person_roles or None,
            context=extracted.context or None,
            names_source=extracted.names_source or None,
            page_title=page_meta.get("page_title") or None,
            site_name=page_meta.get("site_name") or None,
            section=section,
            page_topic=page_meta.get("page_topic") or None,
            seed=page_meta.get("seed") or None,
            seed_category=page_meta.get("seed_category") or None,
            discovery_source=page_meta.get("discovery_source") or None,
            license=page_meta.get("license") or None,
            attribution=page_meta.get("attribution") or None,
            creator=page_meta.get("creator") or None,
            credit=page_meta.get("credit") or None,
            summary_json=extracted.summary_json or None,
        )

        with self._lock:
            self.stats["bytes_in"] += len(data)
            if uploaded:
                self.stats["images_stored"] += 1
            else:
                self.stats["images_deduped"] += 1


def harvest(
    seeds: list[str],
    *,
    scope: str = "page",
    label: str | None = None,
    include_pattern: str | None = None,
    exclude_pattern: str | None = None,
    max_pages_override: int | None = None,
    max_depth_override: int | None = None,
    follow_sitemap: bool = False,
    force: bool = False,
    render: bool = False,
    storage: sink.Storage | None = None,
    fetcher: fetch.Fetcher | None = None,
) -> str:
    """Create + run a harvest; return the prose summary string."""
    runner = HarvestRunner(storage=storage, fetcher=fetcher)
    run_id, err = runner.start_run(
        seeds,
        scope=scope,
        label=label,
        include_pattern=include_pattern,
        exclude_pattern=exclude_pattern,
        max_pages_override=max_pages_override,
        max_depth_override=max_depth_override,
        follow_sitemap=follow_sitemap,
        force=force,
        render=render,
    )
    if err:
        return err
    assert run_id is not None
    stats = runner.run_until_done(run_id)
    return report.short_summary(stats, run_id, stats.get("report_path"))


def resume(run_id: int, *, storage: sink.Storage | None = None) -> str:
    # Global reclaim (not scoped to run_id): the frontier is shared across
    # runs (see store.claim_url), so a stale fetching lease left by ANY run
    # — not just this one — must come back before this run starts draining
    # the shared pool.
    n = store.reclaim_stale_leases(None, max_attempts=fetch.max_retries())
    if n:
        _log_harvest(
            f"[harvest] run={run_id} reclaimed {n} stale "
            f"fetching lease(s) back to pending"
        )
    store.set_run_status(run_id, "running")
    runner = HarvestRunner(storage=storage)
    # Storage must already have been usable when the run started; still resolve.
    try:
        runner._get_storage()
    except RuntimeError as exc:
        if "IMAGE_HARVEST_S3_BUCKET" in str(exc):
            return "error: IMAGE_HARVEST_S3_BUCKET is not set"
        return f"error: {exc}"
    stats = runner.run_until_done(run_id)
    return report.short_summary(stats, run_id, stats.get("report_path"))
