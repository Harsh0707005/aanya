"""Which of the person's devices a request came from.

The desktop app sends its device id with every request (`X-Aanya-Device`).
When someone has several computers connected, "open this on my computer" means
the one they are typing on, so device routing prefers that device by default
(device_routing._pick_device). Carried in a ContextVar and re-bound on worker
threads the same way the caller's user id is.
"""

from __future__ import annotations

import contextvars

HEADER = "x-aanya-device"

_current: contextvars.ContextVar[str | None] = contextvars.ContextVar("aanya_origin_device", default=None)


def set_current(device_id: str | None):
    value = (device_id or "").strip()[:128] or None
    return _current.set(value)


def reset(token) -> None:
    try:
        _current.reset(token)
    except Exception:
        pass


def current() -> str | None:
    return _current.get()
