"""Time-sensitive memories get a check-by date.

A fact like "the migration still needs running" or "the server is up on
i-0abc" was true when it was written and quietly stops being true. Such
memories are saved with ``valid_until`` set; once that date passes, retrieval
stops putting them in the prompt (store.py already filters on valid_until),
and the Memory screen shows them as "may be out of date" so the person can
confirm or delete them.

Measured on the owner's store (2026-10-21): 214 of 10,103 active memories
matched this wording, and half of those were over 30 days old.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

# How long a time-sensitive fact is trusted before it needs confirming.
CHECK_AFTER = timedelta(days=30)

_TIME_SENSITIVE = re.compile(
    r"\b(as of|currently|right now|at the moment|for now|not yet|pending|in progress|as of today"
    r"|still (needs?|needed|pending|running|open|todo|waiting)"
    r"|is (running|live|up|down|open|closed))\b",
    re.IGNORECASE,
)


def is_time_sensitive(text: str) -> bool:
    return bool(_TIME_SENSITIVE.search(text or ""))


def check_by(text: str, now: datetime | None = None) -> datetime | None:
    """The valid_until to store for ``text``: a date for time-sensitive
    wording, None (no expiry) otherwise."""
    if not is_time_sensitive(text):
        return None
    return (now or datetime.now(timezone.utc)) + CHECK_AFTER
