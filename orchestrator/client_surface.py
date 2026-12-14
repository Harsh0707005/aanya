"""Which kind of screen a request came from.

The phone app sends ``client: "phone"`` with a turn. A reply read on a phone
has to be skimmed in a few seconds, so the request carries one short note
saying so, and a background task started from that turn is told the same.
Nothing is set for other callers, and they are unchanged."""
from __future__ import annotations

import contextvars

_current: contextvars.ContextVar[str | None] = contextvars.ContextVar("aanya_client_surface", default=None)

_KNOWN = {"phone"}

PHONE_NOTE = (
    "The person is reading this on their phone. Write a reply they can take in at a glance:\n"
    "- Lead with the answer itself in one or two short sentences. For a check (a flight, an order, "
    "the weather, a price, a status) that is the result and the one detail that matters, and "
    "usually nothing else.\n"
    "- Add at most three or four short bullets, and only when each one is something they need. "
    "Leave out how you checked, cross-checks, timelines, conversions and background unless they "
    "asked for them. If there is more worth having, offer it in one short closing line.\n"
    "- Keep one caveat when it changes what they should do; drop the rest.\n"
    "- Give sources as markdown links on a last line by themselves, like "
    "[Air India status](https://example.com). The app tucks them behind a small sources button, "
    "so never write a sentence naming where things came from.\n"
    "A request for depth (a plan, an explanation, a comparison, a draft) still gets the length it needs."
)

WORKER_NOTE = (
    "\n\n(The person will read your result on their phone. Report it so it can be taken in at a "
    "glance: the answer in one or two short sentences, then at most three or four short bullets "
    "they actually need. Leave out how you checked and any background. Put sources as markdown "
    "links on a last line by themselves, never as a sentence naming sites.)"
)


def set_current(value: str | None):
    v = (value or "").strip().lower()
    return _current.set(v if v in _KNOWN else None)


def reset(token) -> None:
    try:
        _current.reset(token)
    except Exception:
        pass


def current() -> str | None:
    return _current.get()


def request_note() -> str | None:
    return PHONE_NOTE if current() == "phone" else None


def worker_note() -> str:
    return WORKER_NOTE if current() == "phone" else ""
