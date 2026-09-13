"""Headless-browser (Playwright/Chromium) fallback for JS-rendered pages.

Only used when a plain HTTP fetch under-yields — see
``runner.HarvestRunner._maybe_render`` for the escalation gate. HTTP stays
the fast default for every page; this only kicks in when static extraction
found (near) nothing, which is the signature of a JS-rendered gallery /
lazy-loaded grid / infinite-scroll page a plain GET can't see.

Threading model mirrors ``orchestrator/mcp_client.py`` on purpose (same
project convention, same reasoning): Playwright's sync API is not safe to
call from arbitrary worker threads, so ONE private background thread runs an
asyncio event loop that owns the browser process for the whole crawler's
lifetime. ``render_page()`` (called from any ``ThreadPoolExecutor`` worker in
``runner.py``) submits a request onto that loop and blocks on a future —
the same submit/await idiom ``MCPServer._submit`` uses. Multiple concurrent
``render_page()`` calls become concurrent asyncio TASKS on that one loop,
each opening its own short-lived browser CONTEXT (never a whole new browser
process) — bounded by ``asyncio.Semaphore(max_contexts())`` so at most 2-3
contexts are ever open at once, matching "reuse a small pool, never one
browser per URL".

Guardrails (aanya-server also runs the production aanya orchestrator
process — this must never destabilise it):
  - Hard cap on concurrent contexts (``IMAGE_HARVEST_RENDER_MAX_CONTEXTS``).
  - A free-RAM floor checked via ``/proc/meminfo`` right before each render;
    below the floor, the render is skipped (not queued/blocked) and the
    caller falls back to whatever the HTTP-only extraction already found.
    Best-effort: platforms without ``/proc/meminfo`` (e.g. macOS dev boxes)
    just skip this specific check and rely on the concurrency cap alone.
  - Gracefully degrades to "unavailable" (``RenderResult.ok=False``) the
    moment Playwright isn't installed or Chromium hasn't been downloaded —
    never raises into the crawl loop. Diagnosed on the production box before
    this was built: Playwright wasn't installed at all, so this path must be
    a true no-op until the operator runs the one-time install step (see
    ``pyproject.toml`` / deployment notes for the exact command).
"""

from __future__ import annotations

import asyncio
import atexit
import os
import threading
import time
from dataclasses import dataclass
from typing import Optional

from . import fetch

_START_TIMEOUT = 30.0
_STOP_TIMEOUT = 5.0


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


def render_enabled() -> bool:
    return _env_bool("IMAGE_HARVEST_RENDER_ENABLED", True)


def max_contexts() -> int:
    return max(1, min(_env_int("IMAGE_HARVEST_RENDER_MAX_CONTEXTS", 3), 8))


def render_timeout_seconds() -> float:
    return max(5.0, _env_float("IMAGE_HARVEST_RENDER_TIMEOUT_SECONDS", 25.0))


def min_free_mb() -> int:
    """Free-RAM floor below which a render is skipped rather than attempted."""
    return max(0, _env_int("IMAGE_HARVEST_RENDER_MIN_FREE_MB", 512))


def escalate_below_candidates() -> int:
    """Escalate to browser render only when static extraction kept FEWER than
    this many image candidates. Default 1 → only when HTTP found nothing."""
    return max(0, _env_int("IMAGE_HARVEST_RENDER_ESCALATE_BELOW", 1))


# Server-rendered-by-construction domains: escalating here almost never
# finds new images (zero kept candidates on these hosts means the page
# genuinely has none / they were furniture-filtered, not that JS hasn't run
# yet), and this is the dominant fraction of this crawler's page-scope
# traffic — escalating on every such page would burn the render budget and
# add ~10-25s of latency per page for no yield. Discovery already pulls
# Commons/Wikidata images directly via their APIs (bypassing page HTML
# entirely), so this skip does not reduce coverage there.
_STATIC_HOST_SUFFIXES: tuple[str, ...] = (
    "wikipedia.org",
    "wikimedia.org",
    "wikidata.org",
    "mediawiki.org",
    "wiktionary.org",
    "wikibooks.org",
    "wikisource.org",
    "wikiquote.org",
    "wikinews.org",
    "wikiversity.org",
    "wikivoyage.org",
)


def _extra_skip_suffixes() -> tuple[str, ...]:
    raw = (os.environ.get("IMAGE_HARVEST_RENDER_SKIP_HOSTS") or "").strip()
    if not raw:
        return ()
    return tuple(h.strip().lower() for h in raw.split(",") if h.strip())


def is_render_skip_host(host: str) -> bool:
    """True for a host where render escalation is skipped (known static)."""
    h = (host or "").strip().lower()
    if not h:
        return False
    for suffix in _STATIC_HOST_SUFFIXES + _extra_skip_suffixes():
        if h == suffix or h.endswith("." + suffix):
            return True
    return False


def max_renders_per_run() -> int:
    """Absolute ceiling on browser renders in one ``run_until_done`` call —
    a second guardrail independent of the concurrency cap, so a run cannot
    spend its whole budget on the ~50-100x-costlier render path."""
    return max(0, _env_int("IMAGE_HARVEST_RENDER_MAX_PER_RUN", 200))


def available_memory_mb() -> Optional[float]:
    """Free+reclaimable RAM in MB, or ``None`` when it can't be determined
    (e.g. no ``/proc/meminfo`` — macOS dev boxes). Never raises."""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return float(parts[1]) / 1024.0
    except Exception:
        return None
    return None


@dataclass
class RenderResult:
    ok: bool
    html: str = ""
    url: str = ""
    error: str = ""
    duration_ms: int = 0


@dataclass
class _RenderRequest:
    url: str
    wait_selector: Optional[str]
    scroll: bool
    timeout_s: float
    future: "asyncio.Future | None" = None


class _RenderService:
    """One dedicated thread + asyncio loop owning a single Chromium process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._dead = threading.Event()
        self._start_error: str | None = None
        self._sem: "asyncio.Semaphore | None" = None
        atexit.register(self.stop)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._dead.is_set()

    def _ensure_started(self) -> None:
        if self.running and self._ready.is_set():
            return
        with self._lock:
            if self.running and self._ready.is_set():
                return
            self._dead.clear()
            self._ready.clear()
            self._start_error = None
            self._thread = threading.Thread(
                target=self._thread_main, name="image-harvest-render", daemon=True
            )
            self._thread.start()
        if not self._ready.wait(_START_TIMEOUT):
            self._dead.set()
            self._start_error = self._start_error or "browser did not start in time"

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._sem = asyncio.Semaphore(max_contexts())
        try:
            loop.run_until_complete(self._serve())
        except Exception as exc:  # noqa: BLE001 — report, never propagate into thread death
            self._start_error = self._start_error or str(exc)
        finally:
            self._dead.set()
            self._ready.set()
            try:
                loop.close()
            except Exception:
                pass

    async def _serve(self) -> None:
        try:
            from playwright.async_api import async_playwright
        except Exception as exc:
            self._start_error = f"playwright not installed: {exc}"
            self._ready.set()
            return

        self._pw = None
        self._browser = None
        try:
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
            )
        except Exception as exc:
            self._start_error = f"chromium launch failed (run: playwright install chromium): {exc}"
            self._ready.set()
            return

        self._stop_event = asyncio.Event()
        self._ready.set()
        await self._stop_event.wait()
        try:
            await self._browser.close()
        except Exception:
            pass
        try:
            await self._pw.stop()
        except Exception:
            pass

    async def _render_one(self, req: _RenderRequest) -> RenderResult:
        t0 = time.monotonic()
        mem = available_memory_mb()
        if mem is not None and mem < min_free_mb():
            return RenderResult(
                ok=False, error=f"low memory ({mem:.0f}MB free < {min_free_mb()}MB floor) — render skipped"
            )
        assert self._sem is not None
        async with self._sem:
            context = None
            page = None
            try:
                context = await self._browser.new_context(
                    user_agent=fetch.user_agent(),
                    ignore_https_errors=True,
                    viewport={"width": 1280, "height": 1600},
                )
                page = await context.new_page()
                page.set_default_timeout(req.timeout_s * 1000)
                await page.goto(
                    req.url, wait_until="networkidle", timeout=req.timeout_s * 1000
                )
                if req.wait_selector:
                    try:
                        await page.wait_for_selector(
                            req.wait_selector, timeout=min(5000, req.timeout_s * 1000)
                        )
                    except Exception:
                        pass
                if req.scroll:
                    try:
                        for _ in range(6):
                            await page.evaluate(
                                "window.scrollBy(0, Math.max(400, document.body.scrollHeight/6))"
                            )
                            await page.wait_for_timeout(300)
                    except Exception:
                        pass
                html = await page.content()
                final_url = page.url
                return RenderResult(
                    ok=True,
                    html=html,
                    url=final_url,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                )
            except Exception as exc:
                return RenderResult(
                    ok=False,
                    error=str(exc),
                    duration_ms=int((time.monotonic() - t0) * 1000),
                )
            finally:
                try:
                    if page is not None:
                        await page.close()
                except Exception:
                    pass
                try:
                    if context is not None:
                        await context.close()
                except Exception:
                    pass

    def render(
        self,
        url: str,
        *,
        wait_selector: str | None = None,
        scroll: bool = True,
        timeout_s: float,
    ) -> RenderResult:
        self._ensure_started()
        if self._start_error:
            return RenderResult(ok=False, error=self._start_error)
        loop = self._loop
        if loop is None or self._dead.is_set():
            return RenderResult(ok=False, error="render service is not running")

        req = _RenderRequest(url=url, wait_selector=wait_selector, scroll=scroll, timeout_s=timeout_s)
        done = threading.Event()
        holder: dict = {}

        def _enqueue() -> None:
            fut = loop.create_task(self._render_one(req))

            def _on_done(f: "asyncio.Future") -> None:
                holder["result"] = f
                done.set()

            fut.add_done_callback(_on_done)

        try:
            loop.call_soon_threadsafe(_enqueue)
        except RuntimeError as exc:
            return RenderResult(ok=False, error=f"render loop unavailable: {exc}")

        deadline = time.monotonic() + timeout_s + 15.0
        while not done.wait(0.25):
            if self._dead.is_set() or time.monotonic() > deadline:
                return RenderResult(ok=False, error="render timed out waiting for service")
        fut = holder.get("result")
        if fut is None:
            return RenderResult(ok=False, error="render produced no result")
        if fut.cancelled():
            return RenderResult(ok=False, error="render was cancelled")
        exc = fut.exception()
        if exc is not None:
            return RenderResult(ok=False, error=str(exc))
        return fut.result()

    def stop(self) -> None:
        with self._lock:
            loop, thread = self._loop, self._thread
            self._loop = None
            self._thread = None
            self._ready.clear()
        if loop is not None and thread is not None and thread.is_alive():
            stop_event = getattr(self, "_stop_event", None)
            if stop_event is not None:
                try:
                    loop.call_soon_threadsafe(stop_event.set)
                except RuntimeError:
                    pass
            thread.join(_STOP_TIMEOUT)


_service: _RenderService | None = None
_service_lock = threading.Lock()
_renders_this_process = 0
_renders_lock = threading.Lock()


def _get_service() -> _RenderService:
    global _service
    with _service_lock:
        if _service is None:
            _service = _RenderService()
        return _service


def render_page(
    url: str,
    *,
    wait_selector: str | None = None,
    scroll: bool = True,
    timeout_s: float | None = None,
) -> RenderResult:
    """Render ``url`` in headless Chromium and return the post-JS HTML.

    Never raises. Returns ``RenderResult(ok=False, error=...)`` when
    rendering is disabled, Playwright/Chromium is unavailable, memory is
    low, or the per-process render budget is exhausted.
    """
    if not render_enabled():
        return RenderResult(ok=False, error="render disabled (IMAGE_HARVEST_RENDER_ENABLED=0)")
    global _renders_this_process
    with _renders_lock:
        if _renders_this_process >= max_renders_per_run():
            return RenderResult(
                ok=False,
                error=f"render budget exhausted ({max_renders_per_run()}/process)",
            )
        _renders_this_process += 1
    ts = timeout_s if timeout_s is not None else render_timeout_seconds()
    try:
        return _get_service().render(url, wait_selector=wait_selector, scroll=scroll, timeout_s=ts)
    except Exception as exc:  # belt-and-suspenders — never let this crash a crawl worker
        return RenderResult(ok=False, error=f"render_page failed: {exc}")


def reset_render_budget() -> None:
    """Reset the per-process render counter (call at the start of a fresh run)."""
    global _renders_this_process
    with _renders_lock:
        _renders_this_process = 0


def should_escalate(kept_candidates: int) -> bool:
    """True when static HTTP extraction under-yielded enough to try a render."""
    return int(kept_candidates or 0) < escalate_below_candidates()
