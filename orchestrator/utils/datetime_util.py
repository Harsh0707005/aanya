"""Utilities for working with dates and times.

Provides consistent current date/time access and formatting for prompts and tools.

NOTE: "current" means the PERSON's timezone (orchestrator/user_time.py), which on
their own Mac is the machine's, never UTC. This is a personal
assistant running on the user's own Mac — "today"/"now" must match the wall
clock the user is looking at. Using UTC caused a real bug: for a user in IST
(+5:30), late-evening local time is still the previous calendar day in UTC, so
the model was told the wrong date and mis-resolved "today".
"""

from datetime import datetime, timedelta


def get_current_datetime() -> datetime:
    """Get the current LOCAL datetime (timezone-aware, machine timezone).

    Returns:
        datetime: current local, timezone-aware datetime object
    """
    from .. import user_time

    return user_time.now()


def format_current_datetime_for_prompt() -> str:
    """Format the current date/time for inclusion in system prompts.

    Returns:
        str: formatted string with both ISO and readable formats, in local time
    """
    now = get_current_datetime()
    iso_format = now.isoformat()
    tz_label = now.strftime("%Z") or now.strftime("%z")
    readable_format = now.strftime(f"%A, %B %d, %Y at %H:%M:%S {tz_label}").rstrip()
    tomorrow = now + timedelta(days=1)
    line = f"Current date and time: {iso_format} ({readable_format}). Tomorrow is {tomorrow:%A, %B} {tomorrow.day}, {tomorrow.year}"
    try:
        from .. import user_time

        if user_time.unknown():
            line += (". This is the server's clock: this person's own time zone is NOT known. For anything that "
                     "depends on their clock (a reminder, \"today\", \"tonight\"), ask which city they are in, or "
                     "use the one they already told you, and give times with that zone")
    except Exception:
        pass
    return line


def get_current_date_string() -> str:
    """Get the current LOCAL date as YYYY-MM-DD string.

    Returns:
        str: current local date in YYYY-MM-DD format
    """
    return get_current_datetime().strftime("%Y-%m-%d")


def get_current_time_iso() -> str:
    """Get the current LOCAL datetime as ISO 8601 string (with offset).

    Returns:
        str: current local datetime in ISO 8601 format with timezone offset
    """
    return get_current_datetime().isoformat()
