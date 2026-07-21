"""Utilities for working with dates and times.

Provides consistent current date/time access and formatting for prompts and tools.
"""

from datetime import datetime, timezone


def get_current_datetime() -> datetime:
    """Get the current UTC datetime.

    Returns:
        datetime: current UTC datetime object
    """
    return datetime.now(timezone.utc)


def format_current_datetime_for_prompt() -> str:
    """Format the current date/time for inclusion in system prompts.

    Returns:
        str: formatted string with both ISO and readable formats
    """
    now = get_current_datetime()
    iso_format = now.isoformat()
    readable_format = now.strftime("%A, %B %d, %Y at %H:%M:%S UTC")
    return f"Current date and time: {iso_format} ({readable_format})"


def get_current_date_string() -> str:
    """Get the current date as YYYY-MM-DD string.

    Returns:
        str: current date in YYYY-MM-DD format
    """
    return get_current_datetime().strftime("%Y-%m-%d")


def get_current_time_iso() -> str:
    """Get the current datetime as ISO 8601 string.

    Returns:
        str: current datetime in ISO 8601 format with UTC timezone
    """
    return get_current_datetime().isoformat()
