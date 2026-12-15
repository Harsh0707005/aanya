"""Schedule-time math: turn a human schedule into concrete next-fire times.

All times are LOCAL to the person (orchestrator/user_time.py): a personal
assistant schedules against the wall clock the user reads. The zone is stored in
the spec ("tz"), because the next run is worked out later by the scheduler loop,
which belongs to nobody. Supported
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
    from .. import user_time

    return user_time.now()


def _zone(spec: dict):
    """The zone a schedule was made in, or None for one saved before zones were."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(spec["tz"]) if spec.get("tz") else None
    except Exception:
        return None


def _stamp(spec: dict) -> dict:
    from .. import user_time

    name = user_time.zone_name()
    return {**spec, "tz": name} if name else spec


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
    zone = _zone(spec)
    if after is None:
        after = datetime.now(zone) if zone else datetime.now().astimezone()
    elif after.tzinfo is None:
        after = after.astimezone()
    if zone:
        after = after.astimezone(zone)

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
    timezone: str | None = None,
) -> tuple[dict, datetime]:
    """Validate the fields for a kind and return (spec, first_run_at). Raises
    ValueError with a clear message on bad/missing input."""
    kind = (kind or "").strip().lower()
    if kind not in VALID_KINDS:
        raise ValueError(f"kind must be one of {', '.join(VALID_KINDS)}")
    now = local_now()
    stamp = _stamp
    if timezone:
        from zoneinfo import ZoneInfo

        try:
            now = datetime.now(ZoneInfo(timezone))
        except Exception:
            raise ValueError(f"'timezone' ({timezone}) is not a zone name; use one like 'Asia/Kolkata'")
        stamp = lambda s: {**s, "tz": timezone}  # noqa: E731

    if kind == "once":
        if not at:
            raise ValueError("'once' schedules need 'at' — an ISO datetime like 2026-07-28T09:00")
        run_at = datetime.fromisoformat(at)
        if run_at.tzinfo is None:
            run_at = run_at.replace(tzinfo=now.tzinfo)  # a bare time is the person's own clock
        if run_at <= now:
            raise ValueError(f"'at' ({at}) is in the past — schedule a future time")
        return stamp({}), run_at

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
    spec = stamp(spec)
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


# ------------------------------------------------------------------ prechecks
#
# A recurring "notice when X changes" job used to cost a full LLM worker every
# time it fired — 7-11 model calls to conclude "nothing new" (measured: 374
# runs of one inbox monitor in 21 days, 324 of them no-ops). A precheck is a
# ZERO-LLM condition attached to the schedule: the scheduler runs ONE tool call
# directly, fingerprints its output, and only dispatches the worker when the
# condition holds. It is generic on purpose — any registered tool whose output
# reflects the watched state works (mail, a URL, a file, an API, a queue).
#
#   changed    fire when the (normalized) output differs from the last run
#   new_items  fire when a NEW item appears (items = regex matches, or lines);
#              items disappearing (aging out of a time window) do NOT fire
#   nonempty   fire when the output has any content (and isn't an error)
#   matches    fire when `check_expect` matches (substring, then regex — the
#              same rules wait_for uses)
#
# The decision itself is pure (`evaluate_precheck`) so it is testable without a
# database, a tool, or a clock.

import hashlib
import json
import re

PRECHECK_MODES = ("changed", "new_items", "nonempty", "matches")
_MAX_ITEMS = 1000  # cap on remembered items for new_items (keeps the row small)


def build_precheck(
    check_tool: str | None,
    check_args=None,
    fire_when: str | None = None,
    check_expect: str | None = None,
    check_fingerprint_regex: str | None = None,
    fire_on_first=False,
    registered_names=None,
    validate_args=None,
) -> dict | None:
    """Validate precheck fields and return the dict stored under spec['precheck'],
    or None when no precheck was requested. `registered_names` (set) and
    `validate_args(tool_name, args) -> error|None` are injected by the tool
    layer so this module stays free of registry imports. Raises ValueError."""
    tool = (check_tool or "").strip()
    mode = (fire_when or "").strip().lower()
    expect = (check_expect or "").strip()
    regex = (check_fingerprint_regex or "").strip()
    if not tool and not mode and not expect and not regex and not check_args:
        return None
    if not tool:
        raise ValueError("a precheck needs 'check_tool' (the registered tool to run)")
    if registered_names is not None and tool not in registered_names:
        raise ValueError(f"'check_tool' must be a registered tool; '{tool}' is not one")
    args = check_args
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            raise ValueError("'check_args' must be a JSON object (it arrived as a string that is not valid JSON)")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("'check_args' must be an object of parameter name -> value")
    if validate_args is not None:
        problem = validate_args(tool, args)
        if problem:
            raise ValueError(f"'check_args' are not valid for {tool}: {problem}")
    if not mode:
        mode = "changed"
    if mode not in PRECHECK_MODES:
        raise ValueError(f"'fire_when' must be one of {', '.join(PRECHECK_MODES)}")
    if mode == "matches" and not expect:
        raise ValueError("fire_when='matches' needs 'check_expect' (the text/regex to look for)")
    if regex:
        try:
            re.compile(regex)
        except re.error as exc:
            raise ValueError(f"'check_fingerprint_regex' is not a valid regex: {exc}")
    pre = {"tool": tool, "args": args, "fire_when": mode}
    if expect:
        pre["expect"] = expect
    if regex:
        pre["fingerprint_regex"] = regex
    if _truthy(fire_on_first):
        pre["fire_on_first"] = True
    return pre


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _collapse_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _matches(text: str, expect: str) -> bool:
    """Substring first, then regex, each also against a whitespace-collapsed
    copy — the same rules wait_for applies to its `expect` (duplicated rather
    than imported so the schedule layer doesn't depend on a tool module)."""
    if expect in text:
        return True
    flat_text, flat_expect = _collapse_ws(text), _collapse_ws(expect)
    if flat_expect and flat_expect in flat_text:
        return True
    for haystack in (text, flat_text):
        try:
            if re.search(expect, haystack, re.I | re.S) is not None:
                return True
        except re.error:
            break
    return False


def is_error_output(output: str) -> bool:
    head = (output or "").lstrip()[:12].lower()
    return head.startswith("error:") or head.startswith("refused:")


def precheck_items(precheck: dict, output: str) -> list[str]:
    """The comparable items in an output: the sorted, de-duplicated regex
    matches (first capture group when the pattern has one) when a fingerprint
    regex is set, otherwise the non-empty whitespace-collapsed lines."""
    regex = precheck.get("fingerprint_regex")
    if regex:
        found = []
        for m in re.finditer(regex, output or ""):
            found.append(m.group(1) if m.groups() else m.group(0))
        return sorted(set(found))[:_MAX_ITEMS]
    lines = [_collapse_ws(line) for line in (output or "").splitlines()]
    return sorted(set(line for line in lines if line))[:_MAX_ITEMS]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def evaluate_precheck(precheck: dict, output: str, previous: str | None) -> tuple[bool, str | None, str]:
    """Decide whether a precheck result should dispatch the worker.

    Returns (fire, fingerprint_to_store, reason). An error/refused output
    never fires and returns the PREVIOUS fingerprint unchanged, so a transient
    failure can't erase the baseline (the runner counts those separately).
    """
    mode = precheck.get("fire_when", "changed")
    if is_error_output(output):
        return False, previous, "precheck returned an error"
    normalized = _collapse_ws(output)
    first = previous is None
    fire_on_first = bool(precheck.get("fire_on_first"))

    if mode == "nonempty":
        fire = bool(normalized)
        return fire, _digest(normalized), ("output present" if fire else "output empty")

    if mode == "matches":
        fire = _matches(output or "", precheck.get("expect", ""))
        return fire, _digest(normalized), ("expect matched" if fire else "expect not matched")

    if mode == "new_items":
        items = precheck_items(precheck, output)
        fp = json.dumps(items)
        if first:
            return fire_on_first, fp, "baseline recorded" if not fire_on_first else "first run"
        try:
            prev_items = set(json.loads(previous))
        except (ValueError, TypeError):
            prev_items = set()
        new = [i for i in items if i not in prev_items]
        if new:
            shown = ", ".join(new[:10]) + (" …" if len(new) > 10 else "")
            return True, fp, f"{len(new)} new item(s): {shown}"
        return False, fp, "no new items"

    # changed
    if precheck.get("fingerprint_regex"):
        fp = _digest("\n".join(precheck_items(precheck, output)))
    else:
        fp = _digest(normalized)
    if first:
        return fire_on_first, fp, "baseline recorded" if not fire_on_first else "first run"
    fire = fp != previous
    return fire, fp, ("output changed" if fire else "unchanged")


def describe_precheck(precheck: dict | None) -> str:
    if not precheck:
        return ""
    mode = precheck.get("fire_when", "changed")
    text = f"precheck: {precheck.get('tool')}({_short_args(precheck.get('args') or {})}) fires when {mode}"
    if mode == "matches":
        text += f" {precheck.get('expect')!r}"
    if precheck.get("fingerprint_regex"):
        text += f", items by /{precheck['fingerprint_regex']}/"
    return text


def _short_args(args: dict) -> str:
    parts = []
    for k, v in args.items():
        s = json.dumps(v) if not isinstance(v, str) else v
        if len(s) > 40:
            s = s[:37] + "..."
        parts.append(f"{k}={s}")
    return ", ".join(parts)
