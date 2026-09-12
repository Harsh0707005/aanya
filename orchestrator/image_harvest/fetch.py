"""HTTP fetch layer: politeness gate, robots.txt cache, retries, byte caps.

All knobs come from ``IMAGE_HARVEST_*`` env vars — never hardcoded defaults
in call sites beyond the documented fallbacks in ``_env_*`` helpers.
"""

from __future__ import annotations

import os
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Optional
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import requests

from . import store as harvest_store

# ── env helpers ──────────────────────────────────────────────────────


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def user_agent() -> str:
    contact = os.environ.get("IMAGE_HARVEST_UA_CONTACT") or "https://aanya.examplecorp.com"
    return f"aanya-image-harvester/0.1 (+https://aanya.examplecorp.com; contact: {contact})"


def max_image_bytes() -> int:
    return _env_int("IMAGE_HARVEST_MAX_IMAGE_BYTES", 26_214_400)


def max_page_bytes() -> int:
    return _env_int("IMAGE_HARVEST_MAX_PAGE_BYTES", 5_242_880)


def connect_timeout() -> float:
    return _env_float("IMAGE_HARVEST_TIMEOUT_CONNECT", 10.0)


def read_timeout() -> float:
    return _env_float("IMAGE_HARVEST_TIMEOUT_READ", 30.0)


def max_retries() -> int:
    return _env_int("IMAGE_HARVEST_MAX_RETRIES", 3)


def host_rps() -> float:
    return _env_float("IMAGE_HARVEST_HOST_RPS", 1.0)


def http_concurrency() -> int:
    return _env_int("IMAGE_HARVEST_HTTP_CONCURRENCY", 8)


def host_concurrency() -> int:
    return _env_int("IMAGE_HARVEST_HOST_CONCURRENCY", 1)


# ── token bucket (per host) ──────────────────────────────────────────


class TokenBucket:
    """Simple per-host rate limiter. ``clock`` is injectable for tests."""

    def __init__(
        self,
        rate: float,
        burst: float = 2.0,
        *,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ):
        self.rate = max(rate, 0.01)
        self.burst = max(burst, 1.0)
        self._tokens = self.burst
        self._updated = 0.0
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._updated = self._clock()

    def set_rate(self, rate: float) -> None:
        with self._lock:
            self.rate = max(rate, 0.01)

    def acquire(self, n: float = 1.0) -> float:
        """Block until ``n`` tokens are available. Returns seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                elapsed = now - self._updated
                self._updated = now
                self._tokens = min(self.burst, self._tokens + elapsed * self.rate)
                if self._tokens >= n:
                    self._tokens -= n
                    return waited
                need = n - self._tokens
                delay = need / self.rate
            self._sleep(delay)
            waited += delay


class HostGate:
    """Per-host token buckets + optional crawl-delay floor."""

    def __init__(
        self,
        *,
        default_rps: float | None = None,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ):
        self._default_rps = default_rps if default_rps is not None else host_rps()
        self._buckets: dict[str, TokenBucket] = {}
        self._lock = threading.Lock()
        self._clock = clock
        self._sleeper = sleeper
        self._host_sems: dict[str, threading.Semaphore] = {}
        self._global_sem = threading.Semaphore(http_concurrency())

    def _bucket(self, host: str) -> TokenBucket:
        with self._lock:
            b = self._buckets.get(host)
            if b is None:
                b = TokenBucket(
                    self._default_rps,
                    burst=2.0,
                    clock=self._clock,
                    sleeper=self._sleeper,
                )
                self._buckets[host] = b
            return b

    def set_crawl_delay(self, host: str, delay_ms: int | None) -> None:
        if delay_ms is None or delay_ms <= 0:
            return
        # Crawl-delay is a floor — never go faster than the site asked.
        rate = 1000.0 / delay_ms
        self._bucket(host).set_rate(min(self._default_rps, rate))

    def host_slot(self, host: str):
        with self._lock:
            sem = self._host_sems.get(host)
            if sem is None:
                sem = threading.Semaphore(host_concurrency())
                self._host_sems[host] = sem
            return sem

    def acquire(self, host: str) -> None:
        self._global_sem.acquire()
        self.host_slot(host).acquire()
        try:
            self._bucket(host).acquire()
        except Exception:
            self.host_slot(host).release()
            self._global_sem.release()
            raise

    def release(self, host: str) -> None:
        self.host_slot(host).release()
        self._global_sem.release()


# ── robots ───────────────────────────────────────────────────────────


@dataclass
class RobotsDecision:
    allowed: bool
    crawl_delay_ms: Optional[int]
    reason: str = ""


def _parse_crawl_delay(robots_txt: str, ua: str) -> Optional[int]:
    """Extract Crawl-delay (seconds → ms) for our UA or ``*``."""
    delay: Optional[float] = None
    current_applies = False
    for line in (robots_txt or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip()
        if key == "user-agent":
            agent = val.lower()
            current_applies = agent == "*" or agent in ua.lower()
        elif key == "crawl-delay" and current_applies:
            try:
                delay = float(val)
            except ValueError:
                pass
    if delay is None:
        return None
    return int(delay * 1000)


class RobotsCache:
    """Fetch robots.txt once per host per 24 h; cache in ``hosts`` table."""

    def __init__(
        self,
        session: requests.Session | None = None,
        *,
        gate: HostGate | None = None,
        fetcher: Callable[[str], tuple[int, str]] | None = None,
    ):
        self._session = session
        self._gate = gate
        self._fetcher = fetcher
        self._mem: dict[str, tuple[datetime, RobotsDecision, str]] = {}
        self._lock = threading.Lock()

    def _fetch_robots(self, host: str) -> tuple[int, str]:
        if self._fetcher:
            return self._fetcher(host)
        url = f"https://{host}/robots.txt"
        # Also try http if https fails — but prefer https.
        sess = self._session or requests.Session()
        try:
            r = sess.get(
                url,
                timeout=(connect_timeout(), read_timeout()),
                headers={"User-Agent": user_agent()},
                allow_redirects=True,
            )
            return r.status_code, r.text if r.status_code == 200 else ""
        except requests.RequestException:
            # Soft-fail: try http.
            try:
                r = sess.get(
                    f"http://{host}/robots.txt",
                    timeout=(connect_timeout(), read_timeout()),
                    headers={"User-Agent": user_agent()},
                    allow_redirects=True,
                )
                return r.status_code, r.text if r.status_code == 200 else ""
            except requests.RequestException:
                return 599, ""

    def decision(self, url: str) -> RobotsDecision:
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return RobotsDecision(False, None, "no host")
        ua = user_agent()
        now = datetime.now(timezone.utc)

        with self._lock:
            cached = self._mem.get(host)
            if cached and (now - cached[0]).total_seconds() < 86400:
                dec = cached[1]
                # Re-check the specific URL against the cached body.
                return self._allowed(host, url, cached[2], dec.crawl_delay_ms, dec.reason)

        # DB cache
        row = harvest_store.get_host(host)
        if row and row.get("robots_fetched_at"):
            fetched = row["robots_fetched_at"]
            if getattr(fetched, "tzinfo", None) is None:
                fetched = fetched.replace(tzinfo=timezone.utc)
            age = (now - fetched).total_seconds()
            if age < 86400:
                body = row.get("robots_txt") or ""
                delay = row.get("crawl_delay_ms")
                if row.get("robots_allowed") is False and not body:
                    # 5xx cached as disallow-all
                    dec = RobotsDecision(False, delay, "robots 5xx (cached)")
                else:
                    dec = self._allowed(host, url, body, delay, "db cache")
                with self._lock:
                    self._mem[host] = (now, dec, body)
                return dec

        status, body = self._fetch_robots(host)
        if status == 404:
            # 404 = allowed everything.
            harvest_store.upsert_host_robots(
                host, robots_txt="", robots_allowed=True, crawl_delay_ms=None
            )
            dec = RobotsDecision(True, None, "robots 404")
            with self._lock:
                self._mem[host] = (now, dec, "")
            return dec
        if status >= 500 or status == 599:
            # Conservative: treat as disallow.
            harvest_store.upsert_host_robots(
                host, robots_txt=None, robots_allowed=False, crawl_delay_ms=None
            )
            dec = RobotsDecision(False, None, f"robots {status}")
            with self._lock:
                self._mem[host] = (now, dec, "")
            return dec

        delay = _parse_crawl_delay(body, ua)
        harvest_store.upsert_host_robots(
            host, robots_txt=body, robots_allowed=True, crawl_delay_ms=delay
        )
        if self._gate and delay:
            self._gate.set_crawl_delay(host, delay)
        dec = self._allowed(host, url, body, delay, "fetched")
        with self._lock:
            self._mem[host] = (now, dec, body)
        return dec

    def _allowed(
        self,
        host: str,
        url: str,
        body: str,
        delay: Optional[int],
        reason: str,
    ) -> RobotsDecision:
        if not body:
            return RobotsDecision(True, delay, reason)
        rp = RobotFileParser()
        try:
            rp.parse(body.splitlines())
            ok = rp.can_fetch(user_agent(), url)
        except Exception:
            ok = True
        return RobotsDecision(ok, delay, reason if ok else f"disallowed by robots ({reason})")


# ── fetch results ────────────────────────────────────────────────────


@dataclass
class FetchResult:
    ok: bool
    status_code: int = 0
    url: str = ""  # final URL after redirects
    content: bytes = b""
    content_type: str = ""
    error: str = ""
    attempts: int = 0
    retry_after: Optional[float] = None


def _parse_retry_after(header: str | None) -> Optional[float]:
    if not header:
        return None
    header = header.strip()
    try:
        return float(header)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(header)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


def _backoff(attempt: int) -> float:
    # 1s, 4s, 12s ± 30%
    base = (1.0, 4.0, 12.0)[min(attempt, 2)]
    jitter = base * 0.3 * (random.random() * 2 - 1)
    return max(0.1, base + jitter)


class Fetcher:
    def __init__(
        self,
        *,
        gate: HostGate | None = None,
        robots: RobotsCache | None = None,
        session: requests.Session | None = None,
        sleeper: Callable[[float], None] | None = None,
    ):
        self.gate = gate or HostGate()
        self.robots = robots or RobotsCache(gate=self.gate)
        self.session = session or requests.Session()
        self._sleep = sleeper or time.sleep

    def fetch(
        self,
        url: str,
        *,
        referer: str | None = None,
        accept: str | None = None,
        max_bytes: int | None = None,
        check_robots: bool = True,
    ) -> FetchResult:
        host = (urlparse(url).hostname or "").lower()
        if check_robots:
            dec = self.robots.decision(url)
            if not dec.allowed:
                return FetchResult(
                    ok=False, status_code=0, url=url, error=f"disallowed: {dec.reason}"
                )
            if dec.crawl_delay_ms:
                self.gate.set_crawl_delay(host, dec.crawl_delay_ms)

        cap = max_bytes if max_bytes is not None else max_page_bytes()
        headers = {
            "User-Agent": user_agent(),
            "Accept": accept
            or "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        if referer:
            headers["Referer"] = referer

        attempts = 0
        last_err = ""
        retry_after: Optional[float] = None
        while attempts < max_retries():
            attempts += 1
            self.gate.acquire(host)
            try:
                resp = self.session.get(
                    url,
                    headers=headers,
                    timeout=(connect_timeout(), read_timeout()),
                    allow_redirects=True,
                    stream=True,
                )
                # Early Content-Length reject.
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > cap:
                    resp.close()
                    return FetchResult(
                        ok=False,
                        status_code=resp.status_code,
                        url=resp.url,
                        error=f"content-length {cl} exceeds cap {cap}",
                        attempts=attempts,
                    )

                code = resp.status_code
                if code in (429, 503):
                    retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                    resp.close()
                    last_err = f"HTTP {code}"
                    wait = retry_after if retry_after is not None else _backoff(attempts - 1)
                    self._sleep(wait)
                    continue
                if code == 408:
                    resp.close()
                    last_err = "HTTP 408"
                    self._sleep(_backoff(attempts - 1))
                    continue
                if 400 <= code < 500:
                    # Never retry other 4xx.
                    body = b""
                    try:
                        body = resp.content[: min(cap, 65536)]
                    finally:
                        resp.close()
                    return FetchResult(
                        ok=False,
                        status_code=code,
                        url=resp.url,
                        content=body,
                        content_type=resp.headers.get("Content-Type", ""),
                        error=f"HTTP {code}",
                        attempts=attempts,
                    )
                if code >= 500:
                    resp.close()
                    last_err = f"HTTP {code}"
                    self._sleep(_backoff(attempts - 1))
                    continue

                # Stream with cap.
                chunks: list[bytes] = []
                total = 0
                truncated = False
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > cap:
                        truncated = True
                        break
                    chunks.append(chunk)
                resp.close()
                if truncated:
                    return FetchResult(
                        ok=False,
                        status_code=code,
                        url=resp.url,
                        error=f"stream exceeded cap {cap}",
                        attempts=attempts,
                    )
                data = b"".join(chunks)
                return FetchResult(
                    ok=True,
                    status_code=code,
                    url=resp.url,
                    content=data,
                    content_type=resp.headers.get("Content-Type", ""),
                    attempts=attempts,
                )
            except requests.RequestException as exc:
                last_err = str(exc)
                self._sleep(_backoff(attempts - 1))
            finally:
                self.gate.release(host)

        return FetchResult(
            ok=False,
            status_code=0,
            url=url,
            error=last_err or "max retries exceeded",
            attempts=attempts,
            retry_after=retry_after,
        )

    def fetch_image(
        self,
        url: str,
        *,
        referer: str | None = None,
        check_robots: bool = True,
    ) -> FetchResult:
        # robots for the image URL too when origin differs — decision() always
        # checks the URL's own host.
        return self.fetch(
            url,
            referer=referer,
            accept="image/avif,image/webp,image/*,*/*;q=0.8",
            max_bytes=max_image_bytes(),
            check_robots=check_robots,
        )
