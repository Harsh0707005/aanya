"""Per-user request admission for the multi-user (production) server: a token
bucket on how OFTEN a user can start an /ask turn, a cap on how many they may
have IN FLIGHT at once, and the daily quota check (quota.py) — all raised as
HTTP 429 with ``Retry-After`` and a JSON body the desktop app can show.

PRODUCTION ONLY. In dev (the default) ``admit()`` returns a no-op ticket
without touching any state, so the owner's single-user behaviour is
byte-identical. The owner and admins are exempt in production too.

State is IN-PROCESS. That is correct under the intended deployment: the
reverse proxy shards requests by USER (affinity), so every request from one
user lands on the same server process and that process sees all of that
user's traffic. If you ever run several server processes WITHOUT user
affinity, each process enforces the limits independently (a user could get
N times the rate across N processes) — fix the proxy, don't share this
state. The daily quota, by contrast, lives in Postgres and is exact across
processes.

Settings (production defaults shown; 0 turns a limit off; dev is always off):
    AANYA_RATE_ASK_PER_MIN        20   sustained /ask starts per user per minute
    AANYA_RATE_ASK_BURST           8   bucket size (back-to-back starts allowed)
    AANYA_MAX_INFLIGHT_PER_USER    3   concurrent /ask + /ask/stream per user
"""

from __future__ import annotations

import threading
import time
import uuid

from . import deployment, quota, user_scope

# A foreground turn is a MANAGER run — it dispatches heavy work and returns —
# so nothing legitimate stays in flight this long. A ticket that was never
# released (a client that vanished before a stream began) is reclaimed after it.
_TICKET_MAX_AGE_S = 2 * 3600.0
_IDLE_BUCKET_S = 30 * 60.0


class RateLimited(Exception):
    """A 429 raised at admission. ``message`` is user-readable."""

    def __init__(self, message: str, retry_after_s: int, reason: str):
        super().__init__(message)
        self.message = message
        self.retry_after_s = max(1, int(retry_after_s))
        self.reason = reason  # "rate" | "inflight"


class TokenBucket:
    """Classic token bucket: ``burst`` tokens, refilled at ``rate_per_min``/60
    per second. ``clock`` is injectable for tests."""

    def __init__(self, rate_per_min: float, burst: int, clock=time.monotonic):
        self.rate_per_s = max(0.0001, float(rate_per_min) / 60.0)
        self.burst = max(1, int(burst))
        self._clock = clock
        self.tokens = float(self.burst)
        self.updated = clock()

    def take(self) -> tuple[bool, float]:
        """(allowed, seconds_until_a_token_is_available)."""
        now = self._clock()
        self.tokens = min(float(self.burst), self.tokens + (now - self.updated) * self.rate_per_s)
        self.updated = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True, 0.0
        return False, (1.0 - self.tokens) / self.rate_per_s


class Ticket:
    """One admitted request. ``release()`` is idempotent (a request is
    released by whichever finishes first: the worker thread's finally or the
    stream generator's finally)."""

    __slots__ = ("_limiter", "_uid", "_id", "_done")

    def __init__(self, limiter: "AskLimiter | None", uid: str | None, tid: str | None):
        self._limiter, self._uid, self._id, self._done = limiter, uid, tid, limiter is None

    def release(self) -> None:
        if self._done:
            return
        self._done = True
        self._limiter._release(self._uid, self._id)


_NOOP = Ticket(None, None, None)


class AskLimiter:
    def __init__(self, rate_per_min=None, burst=None, max_inflight=None, clock=time.monotonic):
        self._rate = rate_per_min
        self._burst = burst
        self._max_inflight = max_inflight
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, TokenBucket] = {}
        self._seen: dict[str, float] = {}
        self._inflight: dict[str, dict[str, float]] = {}

    # configuration is read at use time so env/monkeypatch changes apply
    def _cfg(self) -> tuple[float, int, int]:
        rate = self._rate if self._rate is not None else deployment.env_int("AANYA_RATE_ASK_PER_MIN", 0, 20)
        burst = self._burst if self._burst is not None else deployment.env_int("AANYA_RATE_ASK_BURST", 0, 8)
        cap = self._max_inflight if self._max_inflight is not None else deployment.env_int("AANYA_MAX_INFLIGHT_PER_USER", 0, 3)
        return rate, burst, cap

    def admit(self, uid: str, *, check_quota: bool = True) -> Ticket:
        """Raise ``RateLimited`` / ``quota.QuotaExceeded`` or return a Ticket.
        Order: token bucket (cheapest) -> daily quota (one cached DB read) ->
        in-flight cap (the only step that holds state)."""
        rate, burst, cap = self._cfg()
        if self._rate is None:
            # The admin page can set a rate for everyone or for one person.
            try:
                rate = quota.effective(uid)["ask_per_min"]
            except Exception:
                pass
        now = self._clock()
        with self._lock:
            self._prune(now)
            if rate > 0:
                bucket = self._buckets.get(uid)
                if bucket is not None and abs(bucket.rate_per_s - float(rate) / 60.0) > 1e-9:
                    bucket = None  # the limit was changed
                if bucket is None:
                    bucket = self._buckets[uid] = TokenBucket(rate, min(max(1, burst), max(1, int(rate))) if burst > 0 else max(1, int(rate)), self._clock)
                ok, wait = bucket.take()
                self._seen[uid] = now
                if not ok:
                    secs = int(wait) + 1
                    raise RateLimited(
                        f"You're sending requests faster than aanya allows. Try again in {secs} second{'s' if secs != 1 else ''}.",
                        secs, "rate",
                    )
        if check_quota:
            quota.check()  # raises QuotaExceeded
        if cap > 0:
            with self._lock:
                live = self._inflight.setdefault(uid, {})
                if len(live) >= cap:
                    raise RateLimited(
                        f"You already have {len(live)} request{'s' if len(live) != 1 else ''} running. "
                        "Wait for one to finish, then try again.",
                        5, "inflight",
                    )
                tid = uuid.uuid4().hex
                live[tid] = now
                return Ticket(self, uid, tid)
        return Ticket(self, uid, None)

    def _release(self, uid: str | None, tid: str | None) -> None:
        if uid is None or tid is None:
            return
        with self._lock:
            live = self._inflight.get(uid)
            if live is not None:
                live.pop(tid, None)
                if not live:
                    self._inflight.pop(uid, None)

    def _prune(self, now: float) -> None:
        for uid, live in list(self._inflight.items()):
            for tid, started in list(live.items()):
                if now - started > _TICKET_MAX_AGE_S:
                    live.pop(tid, None)
            if not live:
                self._inflight.pop(uid, None)
        for uid, seen in list(self._seen.items()):
            if now - seen > _IDLE_BUCKET_S and uid not in self._inflight:
                self._seen.pop(uid, None)
                self._buckets.pop(uid, None)

    def stats(self) -> dict:
        with self._lock:
            return {"inflight": {u: len(v) for u, v in self._inflight.items()}, "tracked_users": len(self._buckets)}


_limiter = AskLimiter()


def admit() -> Ticket:
    """The entry point server.py calls at the top of /ask and /ask/stream for
    the CURRENT user (bound by the scoping middleware)."""
    if not deployment.is_production():
        return _NOOP
    uid = user_scope.effective_user_id()
    if quota.is_exempt(uid):
        return _NOOP
    return _limiter.admit(str(uid))


def limiter() -> AskLimiter:
    return _limiter


def install(app) -> None:
    """Register the 429 handlers (call once from server.py)."""
    from fastapi.responses import JSONResponse

    @app.exception_handler(RateLimited)
    async def _rate_limited(_request, exc: RateLimited):
        return JSONResponse(
            status_code=429,
            content={"detail": exc.message, "error": "rate_limited", "reason": exc.reason,
                     "retry_after_s": exc.retry_after_s},
            headers={"Retry-After": str(exc.retry_after_s)},
        )

    @app.exception_handler(quota.QuotaExceeded)
    async def _quota_exceeded(_request, exc: quota.QuotaExceeded):
        return JSONResponse(
            status_code=429,
            content={"detail": exc.message, "error": "quota_exceeded", "retry_after_s": exc.retry_after_s,
                     "used_units": round(exc.used), "limit_units": round(exc.limit)},
            headers={"Retry-After": str(max(1, exc.retry_after_s))},
        )
