"""Schedule-time math: turn a human schedule into concrete next-fire times.

All times are LOCAL (the machine's timezone) — a personal assistant schedules
against the wall clock the user reads, same reasoning as datetime_util. Supported
kinds: once, interval, daily, weekly, monthly. (No cron dependency — these cover
"daily / monthly / any interval" directly and are fully self-contained.)
"""

import calendar
from datetime import datetime, timedelta

VALID_KINDS = ("once", "interval", "daily", "weekly", "monthly")

_WEEKDAYS = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2,
    "wed": 2, "thursday": 3, "thu": 3, "thurs": 3, "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5, "sunday": 6, "sun": 6,
}
_WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def local_now() -> datetime:
    return datetime.now().astimezone()


def _parse_weekday(value) -> int:
    if isinstance(value, int):
        if 0 <= value <= 6:
            return value
        raise ValueError("weekday number must be 0 (Monday) through 6 (Sunday)")
    s = str(value).strip().lower()
    if s.isdigit():
        n = int(s)
        if 0 <= n <= 6:
            return n
    if s in _WEEKDAYS:
        return _WEEKDAYS[s]
    raise ValueError(f"unrecognized weekday '{value}' — use e.g. 'monday' or 0-6 (0=Monday)")


def _parse_hhmm(value) -> tuple[int, int]:
    s = str(value).strip()
    try:
        parts = s.split(":")
        h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        raise ValueError(f"time '{value}' must be in 24-hour HH:MM form, e.g. '09:00' or '18:30'")
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"time '{value}' is out of range (hours 0-23, minutes 0-59)")
    return h, m


def _next_time_of_day(after: datetime, hour: int, minute: int) -> datetime:
    cand = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand <= after:
        cand += timedelta(days=1)
    return cand


def compute_next_run(kind: str, spec: dict, after: datetime | None = None) -> datetime | None:
    """Next fire time strictly after `after` (default: now), or None for a
    'once' schedule (which fires exactly at its stored time, then disables)."""
    after = after or local_now()
    if after.tzinfo is None:
        after = after.astimezone()

    if kind == "once":
        return None
    if kind == "interval":
        return after + timedelta(seconds=int(spec["seconds"]))
    if kind == "daily":
        return _next_time_of_day(after, spec["hour"], spec["minute"])
    if kind == "weekly":
        cand = after.replace(hour=spec["hour"], minute=spec["minute"], second=0, microsecond=0)
        cand += timedelta(days=(spec["weekday"] - after.weekday()) % 7)
        if cand <= after:
            cand += timedelta(days=7)
        return cand
    if kind == "monthly":
        year, month = after.year, after.month
        for _ in range(13):
            dim = calendar.monthrange(year, month)[1]
            day = min(int(spec["day"]), dim)  # clamp e.g. 31 -> 30/28
            cand = after.replace(
                year=year, month=month, day=day,
                hour=spec["hour"], minute=spec["minute"], second=0, microsecond=0,
            )
            if cand > after:
                return cand
            month += 1
            if month > 12:
                month, year = 1, year + 1
        return None
    raise ValueError(f"unknown schedule kind '{kind}'")


def build_schedule(
    kind: str,
    at: str | None = None,
    every_seconds=None,
    time: str | None = None,
    weekday=None,
    day=None,
) -> tuple[dict, datetime]:
    """Validate the fields for a kind and return (spec, first_run_at). Raises
    ValueError with a clear message on bad/missing input."""
    kind = (kind or "").strip().lower()
    if kind not in VALID_KINDS:
        raise ValueError(f"kind must be one of {', '.join(VALID_KINDS)}")
    now = local_now()

    if kind == "once":
        if not at:
            raise ValueError("'once' schedules need 'at' — an ISO datetime like 2026-07-28T09:00")
        run_at = datetime.fromisoformat(at)
        if run_at.tzinfo is None:
            run_at = run_at.astimezone()  # interpret naive as local
        if run_at <= now:
            raise ValueError(f"'at' ({at}) is in the past — schedule a future time")
        return {}, run_at

    if kind == "interval":
        if not every_seconds:
            raise ValueError("'interval' schedules need 'every_seconds' (e.g. 3600 for hourly)")
        secs = int(every_seconds)
        if secs < 60:
            raise ValueError("'every_seconds' must be at least 60 (once a minute) to avoid runaway")
        spec = {"seconds": secs}
        return spec, now + timedelta(seconds=secs)

    # daily / weekly / monthly all need a time-of-day
    if not time:
        raise ValueError(f"'{kind}' schedules need 'time' (24-hour HH:MM, e.g. '09:00')")
    hour, minute = _parse_hhmm(time)
    if kind == "daily":
        spec = {"hour": hour, "minute": minute}
    elif kind == "weekly":
        if weekday is None:
            raise ValueError("'weekly' schedules need 'weekday' (e.g. 'monday')")
        spec = {"weekday": _parse_weekday(weekday), "hour": hour, "minute": minute}
    else:  # monthly
        if day is None:
            raise ValueError("'monthly' schedules need 'day' (1-31; clamped to the month's length)")
        d = int(day)
        if not (1 <= d <= 31):
            raise ValueError("'day' must be 1-31")
        spec = {"day": d, "hour": hour, "minute": minute}
    return spec, compute_next_run(kind, spec, now)


def describe(kind: str, spec: dict) -> str:
    """A short human phrasing of a recurring schedule (for listings)."""
    if kind == "once":
        return "once"
    if kind == "interval":
        s = int(spec["seconds"])
        if s % 86400 == 0:
            return f"every {s // 86400} day(s)"
        if s % 3600 == 0:
            return f"every {s // 3600} hour(s)"
        if s % 60 == 0:
            return f"every {s // 60} minute(s)"
        return f"every {s} seconds"
    t = f"{spec.get('hour', 0):02d}:{spec.get('minute', 0):02d}"
    if kind == "daily":
        return f"daily at {t}"
    if kind == "weekly":
        return f"every {_WEEKDAY_NAMES[spec['weekday']]} at {t}"
    if kind == "monthly":
        return f"monthly on day {spec['day']} at {t}"
    return kind
