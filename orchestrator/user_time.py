"""What time it is for the person being answered.

aanya ran on people's own computers first, so "local time" meant the machine's.
On the shared server the machine is in UTC, and "remind me at 9am" was being set
for 9am UTC (2:30pm in India) while the prompt told the model the wrong hour.

A person's zone is, in order: the one in their account details, the one their
app reports with each message (remembered, so background work has it too), the
only zone of the country they told us. When none is known this says so, and the
prompt asks the model to find out instead of guessing.
"""

from __future__ import annotations

import time as _time
from datetime import datetime, tzinfo
from zoneinfo import ZoneInfo

from . import user_scope

# Countries with a single time zone, for someone who filled in only a country.
_COUNTRY_ZONE = {
    "india": "Asia/Kolkata", "nepal": "Asia/Kathmandu", "sri lanka": "Asia/Colombo", "bangladesh": "Asia/Dhaka",
    "pakistan": "Asia/Karachi", "united arab emirates": "Asia/Dubai", "uae": "Asia/Dubai", "qatar": "Asia/Qatar",
    "saudi arabia": "Asia/Riyadh", "oman": "Asia/Muscat", "kuwait": "Asia/Kuwait", "singapore": "Asia/Singapore",
    "malaysia": "Asia/Kuala_Lumpur", "thailand": "Asia/Bangkok", "philippines": "Asia/Manila", "japan": "Asia/Tokyo",
    "south korea": "Asia/Seoul", "china": "Asia/Shanghai", "hong kong": "Asia/Hong_Kong", "israel": "Asia/Jerusalem",
    "united kingdom": "Europe/London", "uk": "Europe/London", "ireland": "Europe/Dublin", "france": "Europe/Paris",
    "germany": "Europe/Berlin", "italy": "Europe/Rome", "netherlands": "Europe/Amsterdam", "sweden": "Europe/Stockholm",
    "switzerland": "Europe/Zurich", "poland": "Europe/Warsaw", "south africa": "Africa/Johannesburg",
    "nigeria": "Africa/Lagos", "kenya": "Africa/Nairobi", "egypt": "Africa/Cairo",
}

_TTL = 120.0
_cache: dict[str, tuple[float, ZoneInfo | None]] = {}


def forget(user_id=None) -> None:
    """Drop the remembered zone (their device or account details changed)."""
    if user_id is None:
        _cache.clear()
    else:
        _cache.pop(str(user_id), None)


def _valid(name) -> ZoneInfo | None:
    try:
        return ZoneInfo(str(name)) if name else None
    except Exception:  # noqa: BLE001
        return None


def zone() -> ZoneInfo | None:
    """The person's time zone, or None when nothing says what it is."""
    uid = user_scope.current_user_id()
    key = str(user_scope.effective_user_id())
    hit = _cache.get(key)
    if hit and hit[0] > _time.monotonic():
        return hit[1]
    profile: dict = {}
    if uid is not None and not user_scope.is_owner_identity(uid):
        try:
            from . import auth_store

            profile = auth_store.get_profile(uid) or {}
        except Exception:  # noqa: BLE001
            profile = {}
    found = _valid(profile.get("timezone"))
    if found is None:
        try:
            from . import initiative

            found = _valid(initiative.get_state().get("tz"))
        except Exception:  # noqa: BLE001
            found = None
    if found is None:
        found = _valid(_COUNTRY_ZONE.get(str(profile.get("country") or "").strip().lower()))
    _cache[key] = (_time.monotonic() + _TTL, found)
    return found


def zone_name() -> str | None:
    z = zone()
    return z.key if z is not None else None


def tz() -> tzinfo:
    """The person's zone, else the machine's."""
    return zone() or datetime.now().astimezone().tzinfo


def now() -> datetime:
    z = zone()
    return datetime.now(z) if z is not None else datetime.now().astimezone()


def unknown() -> bool:
    """True when the hour shown is only the server's, so it must not be used as theirs."""
    from . import deployment

    return deployment.is_production() and zone() is None
