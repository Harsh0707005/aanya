"""Which calendar event was this conversation?

When listening stops, the person's connected Google Calendar (through
Composio, their own account) is asked what was on at that time. The event
that overlaps the conversation most gives it a name and says who it was with,
which the audio alone cannot: nobody says their own name in a meeting.

Read-only, best-effort and quiet: no connected calendar, no event at that
time, or any error simply means no match. ``AANYA_LISTEN_CALENDAR=0`` turns
it off.
"""
from __future__ import annotations

import datetime as dt
import os
import sys

_SLUG = "GOOGLECALENDAR_EVENTS_LIST"
_TOOLKIT = "googlecalendar"
_MIN_OVERLAP_S = 120


def enabled() -> bool:
    return os.environ.get("AANYA_LISTEN_CALENDAR", "1").strip().lower() not in ("0", "false", "no", "off")


def _parse(value) -> dt.datetime | None:
    try:
        d = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _events(account: str, start: dt.datetime, end: dt.datetime) -> list[dict]:
    from .. import composio_link

    res = composio_link.execute("COMPOSIO_MULTI_EXECUTE_TOOL", {
        "tools": [{"tool_slug": _SLUG, "account": account, "arguments": {
            "calendarId": "primary", "singleEvents": True, "maxResults": 20,
            "timeMin": (start - dt.timedelta(minutes=20)).isoformat(),
            "timeMax": (end + dt.timedelta(minutes=5)).isoformat()}}],
        "sync_response_to_workbench": False,
    })
    if res.get("error"):
        return []
    try:
        first = (res.get("data") or {}).get("results")[0]["response"]
        return list((first.get("data") or {}).get("items") or []) if first.get("successful") else []
    except (AttributeError, IndexError, KeyError, TypeError):
        return []


def pick(events: list[dict], start: dt.datetime, end: dt.datetime) -> dict | None:
    """The timed event that overlaps [start, end] the most, as
    {title, attendees, start, end}; None when nothing overlaps enough."""
    need = min(_MIN_OVERLAP_S, max(30.0, (end - start).total_seconds() * 0.5))
    best, best_overlap = None, 0.0
    for ev in events or []:
        if (ev.get("status") or "") == "cancelled":
            continue
        e0, e1 = _parse((ev.get("start") or {}).get("dateTime")), _parse((ev.get("end") or {}).get("dateTime"))
        if e0 is None or e1 is None:      # an all-day entry is not a meeting
            continue
        people = ev.get("attendees") or []
        if any(a.get("self") and a.get("responseStatus") == "declined" for a in people):
            continue
        overlap = (min(end, e1) - max(start, e0)).total_seconds()
        if overlap >= need and overlap > best_overlap:
            names = []
            for a in people:
                if a.get("self") or a.get("resource"):
                    continue
                name = str(a.get("displayName") or a.get("email") or "").strip()
                if name and name not in names:
                    names.append(name)
            best, best_overlap = {"title": str(ev.get("summary") or "").strip()[:200], "attendees": names[:30],
                                  "start": e0.isoformat(), "end": e1.isoformat()}, overlap
    return best


def match(started_at, ended_at) -> dict | None:
    """The calendar event for a conversation between two ISO times."""
    if not enabled():
        return None
    start, end = _parse(started_at), _parse(ended_at)
    if start is None or end is None or end <= start:
        return None
    try:
        from .. import composio_link

        if not composio_link.configured():
            return None
        accounts = [a for a in (composio_link._accounts().get(_TOOLKIT) or []) if a.get("status") == "connected"]
        found = []
        for acc in accounts[:4]:
            ev = pick(_events(acc["name"], start, end), start, end)
            if ev:
                ev["account"] = acc["name"]
                found.append(ev)
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: calendar lookup failed: {exc}", file=sys.stderr)
        return None
    if not found:
        return None
    # the one with people on it wins over a solo block at the same time
    found.sort(key=lambda e: (len(e["attendees"]) == 0, -len(e["attendees"])))
    return found[0]
