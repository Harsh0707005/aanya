"""Deployment mode: `dev` (today's single-user behaviour, the default) or
`production` (a shared multi-user server that desktop apps connect to).

One explicit switch, read here and nowhere else, so every multi-user
behaviour — tool isolation, per-user credentials, quotas, worker caps,
connection pooling, shared knowledge — keys off the same answer and `dev`
stays byte-identical to what runs on the owner's Mac today.

    AANYA_DEPLOYMENT=dev          (default; unset means dev)
    AANYA_DEPLOYMENT=production

`production` is never inferred from the platform or from a database URL: a
mis-detected production would lock the owner out of their own tools, and a
mis-detected dev would expose the owner's credentials and files to other
users. It must be set deliberately (deploy/aanya-server.service does).
"""

from __future__ import annotations

import os

DEV = "dev"
PRODUCTION = "production"
_ALIASES = {
    "dev": DEV, "development": DEV, "local": DEV, "": DEV,
    "prod": PRODUCTION, "production": PRODUCTION, "multiuser": PRODUCTION, "multi-user": PRODUCTION,
}


def mode() -> str:
    raw = (os.environ.get("AANYA_DEPLOYMENT") or "").strip().lower()
    return _ALIASES.get(raw, DEV)  # an unrecognised value fails SAFE-for-the-owner: dev


def is_production() -> bool:
    return mode() == PRODUCTION


def env_int(name: str, dev_default: int, prod_default: int) -> int:
    """An integer setting whose default depends on the mode; an explicit,
    parseable env value always wins."""
    raw = (os.environ.get(name) or "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return prod_default if is_production() else dev_default
