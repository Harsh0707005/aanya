"""WhatsApp phone-number ↔ aanya account links (Postgres).

A user links their WhatsApp number from the desktop app (naive, no OTP — see
``whatsapp_api.py``). Thereafter a message from that number routes through the
normal aanya brain *as that user* (``whatsapp_agent.py``): their memory,
integrations, device and scoping, operated from WhatsApp.

This is a system ROUTING table, keyed by an explicit ``user_id`` / ``phone``
the caller supplies — NOT a per-user scoped store, so it deliberately does not
go through ``user_scope.scope_clause()`` (the webhook that resolves an inbound
number has no authenticated identity; resolving the number is the whole job).
Writes always carry the authenticated user id from the linking endpoint.

Best-effort and self-migrating, the same pattern as ``schedules/store.py`` and
``whatsapp_cloud.py``: a missing / unreachable ``DATABASE_URL`` degrades to a
no-op (no link, so the number simply isn't recognised) and never raises into
the webhook or the linking endpoint.

Invariants:
  * one number per account (``user_id`` is the primary key);
  * one account per number (``phone`` is unique) — linking a number already
    held by a different account raises ``NumberTakenError``.
"""

from __future__ import annotations

import os
import sys
import threading
import uuid

from . import db
from .whatsapp_cloud import _normalize_msisdn

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS whatsapp_links (
    user_id UUID PRIMARY KEY,
    phone TEXT NOT NULL,
    conversation_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS whatsapp_links_phone_idx ON whatsapp_links (phone);

CREATE TABLE IF NOT EXISTS whatsapp_unlinked_notices (
    phone TEXT PRIMARY KEY,
    notified_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Public (app-less) WhatsApp accounts auto-created on first contact: origin
-- distinguishes them from app-linked rows, welcomed_at gates the one-time
-- welcome, and contact_* / onboarded_at hold the name+email collected in chat.
ALTER TABLE whatsapp_links ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT 'app';
ALTER TABLE whatsapp_links ADD COLUMN IF NOT EXISTS contact_name TEXT;
ALTER TABLE whatsapp_links ADD COLUMN IF NOT EXISTS contact_email TEXT;
ALTER TABLE whatsapp_links ADD COLUMN IF NOT EXISTS onboarded_at TIMESTAMPTZ;
ALTER TABLE whatsapp_links ADD COLUMN IF NOT EXISTS welcomed_at TIMESTAMPTZ;
"""

_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727043

# E.164 digits-only: country code (1-3) + subscriber; 8..15 total is the ITU
# range. We never require a leading + (normalisation strips everything but
# digits) — a user may paste "+91 98…" or "9198…" and both compare equal.
_MIN_DIGITS = 8
_MAX_DIGITS = 15


class NumberTakenError(Exception):
    """The phone number is already linked to a different account."""


def _available() -> bool:
    return bool(psycopg is not None and os.environ.get("DATABASE_URL"))


def _connect():
    conn = db.connect(os.environ["DATABASE_URL"], connect_timeout=5)
    _ensure_schema(conn)
    return conn


def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            cur.execute(_SCHEMA)
        conn.commit()
        _schema_ready = True


def normalize(phone: str) -> str:
    return _normalize_msisdn(phone)


def is_valid_number(phone: str) -> bool:
    digits = normalize(phone)
    return _MIN_DIGITS <= len(digits) <= _MAX_DIGITS


def _as_uuid(value) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def link_number(user_id, phone: str) -> dict:
    """Link ``phone`` to ``user_id`` (one number per account, one account per
    number). Replacing the account's own number with a different one starts a
    fresh WhatsApp conversation thread (``conversation_id`` reset to NULL).

    Raises ``ValueError`` on a malformed number, ``NumberTakenError`` if the
    number already belongs to another account, ``ConnectionError`` if the
    store is unreachable.
    """
    uid = _as_uuid(user_id)
    digits = normalize(phone)
    if not (_MIN_DIGITS <= len(digits) <= _MAX_DIGITS):
        raise ValueError(
            "that doesn't look like a valid phone number — include the country "
            "code, digits only (e.g. +1 555 123 4567)."
        )
    if not _available():
        raise ConnectionError("the account store is unavailable right now")
    # If the number is currently held by an app-less GUEST account (someone
    # chatted on WhatsApp first, now linking it from their real app account),
    # absorb the guest into this account rather than rejecting it. A number
    # held by another REAL account is still refused. Done before the main
    # connection so account_merge can use its own.
    owner, origin = link_origin_for_number(digits)
    if owner is not None and owner != uid:
        if origin == "whatsapp":
            from . import account_merge

            account_merge.merge_data(owner, uid)  # also deletes the guest users row
            try:
                with _connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute("DELETE FROM whatsapp_links WHERE user_id = %s", (str(owner),))
                    conn.commit()
            except Exception:  # noqa: BLE001
                pass
        else:
            raise NumberTakenError(
                "that number is already linked to a different aanya account"
            )
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                # Guard the one-account-per-number invariant explicitly so the
                # caller gets NumberTakenError, not a raw unique-violation.
                cur.execute(
                    "SELECT user_id FROM whatsapp_links WHERE phone = %s", (digits,)
                )
                row = cur.fetchone()
                if row is not None and _as_uuid(row[0]) != uid:
                    raise NumberTakenError(
                        "that number is already linked to a different aanya account"
                    )
                cur.execute(
                    """
                    INSERT INTO whatsapp_links (user_id, phone)
                    VALUES (%s, %s)
                    ON CONFLICT (user_id) DO UPDATE SET
                        phone = EXCLUDED.phone,
                        conversation_id = CASE
                            WHEN whatsapp_links.phone = EXCLUDED.phone
                            THEN whatsapp_links.conversation_id ELSE NULL END,
                        updated_at = now()
                    RETURNING phone, conversation_id, created_at
                    """,
                    (str(uid), digits),
                )
                out = cur.fetchone()
            conn.commit()
        # Linking a number clears any earlier "not linked" notice for it.
        clear_notice(digits)
        return {
            "phone": out[0],
            "conversation_id": out[1],
            "created_at": out[2].isoformat() if out[2] else None,
        }
    except NumberTakenError:
        raise
    except (ValueError, ConnectionError):
        raise
    except Exception as exc:  # noqa: BLE001
        # A unique-violation that slipped past the guard (a race) still means
        # the number is taken; anything else is a store failure.
        name = type(exc).__name__
        if "Unique" in name or "unique" in str(exc).lower():
            raise NumberTakenError(
                "that number is already linked to a different aanya account"
            ) from None
        raise ConnectionError(f"could not link the number: {name}: {exc}") from None


def unlink_user(user_id) -> bool:
    """Remove ``user_id``'s WhatsApp link. Returns True if a row was removed."""
    if not _available():
        return False
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM whatsapp_links WHERE user_id = %s", (str(_as_uuid(user_id)),)
                )
                removed = cur.rowcount
            conn.commit()
        return bool(removed)
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_links] unlink failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return False


_LINK_SELECT = (
    "phone, conversation_id, created_at, origin, contact_name, contact_email, "
    "onboarded_at, welcomed_at"
)


def _link_row_to_dict(row) -> dict:
    return {
        "phone": row[0],
        "conversation_id": row[1],
        "created_at": row[2].isoformat() if row[2] else None,
        "origin": row[3] or "app",
        "contact_name": row[4],
        "contact_email": row[5],
        "onboarded": row[6] is not None,
        "welcomed": row[7] is not None,
    }


def get_link(user_id) -> dict | None:
    """The account's WhatsApp link, or None if not linked / store down."""
    if not _available():
        return None
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_LINK_SELECT} FROM whatsapp_links WHERE user_id = %s",
                    (str(_as_uuid(user_id)),),
                )
                row = cur.fetchone()
        return _link_row_to_dict(row) if row else None
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_links] get_link failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return None


# ---------------------------------------------------------------------------
# Public (app-less) WhatsApp accounts
# ---------------------------------------------------------------------------

def provision(phone: str) -> tuple[uuid.UUID, bool]:
    """Ensure a whatsapp-origin account/link exists for ``phone``. Returns
    ``(user_id, is_new)`` — ``is_new`` True only on the very first contact.

    Mints a fresh user id (no users-table dependency here — the agent layer
    creates the account row best-effort). With no store, returns a throwaway
    id and True (degraded: the turn can still run, nothing persists)."""
    digits = normalize(phone)
    if not digits:
        return uuid.uuid4(), True
    if not _available():
        return uuid.uuid4(), True
    try:
        new_id = uuid.uuid4()
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO whatsapp_links (user_id, phone, origin) "
                    "VALUES (%s, %s, 'whatsapp') ON CONFLICT (phone) DO NOTHING "
                    "RETURNING user_id",
                    (str(new_id), digits),
                )
                row = cur.fetchone()
                if row is None:  # already existed (another message raced us)
                    cur.execute(
                        "SELECT user_id FROM whatsapp_links WHERE phone = %s", (digits,)
                    )
                    row = cur.fetchone()
            conn.commit()
        return _as_uuid(row[0]), (str(_as_uuid(row[0])) == str(new_id))
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_links] provision failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return uuid.uuid4(), True


def mark_welcomed(user_id) -> None:
    if not _available():
        return
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE whatsapp_links SET welcomed_at = now(), updated_at = now() "
                    "WHERE user_id = %s AND welcomed_at IS NULL",
                    (str(_as_uuid(user_id)),),
                )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_links] mark_welcomed failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


def set_contact(user_id, name: str | None = None, email: str | None = None) -> dict | None:
    """Record the name / email collected in chat. Sets ``onboarded_at`` once
    both are known. Returns the updated link dict (best-effort)."""
    if not _available():
        return None
    name = (name or "").strip() or None
    email = (email or "").strip() or None
    if name is None and email is None:
        return get_link(user_id)
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE whatsapp_links SET
                        contact_name  = COALESCE(%s, contact_name),
                        contact_email = COALESCE(%s, contact_email),
                        updated_at = now()
                    WHERE user_id = %s
                    """,
                    (name, email, str(_as_uuid(user_id))),
                )
                cur.execute(
                    "UPDATE whatsapp_links SET onboarded_at = now() "
                    "WHERE user_id = %s AND onboarded_at IS NULL "
                    "AND contact_name IS NOT NULL AND contact_email IS NOT NULL",
                    (str(_as_uuid(user_id)),),
                )
            conn.commit()
        return get_link(user_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_links] set_contact failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return None


# A phone matches by its last N digits when an exact match fails — so a number
# linked WITHOUT its country code (e.g. the app user typed "9638724826") still
# matches the full E.164 WhatsApp always delivers ("919638724826"). 10 = a
# full national subscriber number in most countries, enough to be unambiguous
# at this scale while never matching on a short fragment.
_SUFFIX_MATCH_DIGITS = 10


def _suffix_match(inbound: str, stored: str) -> bool:
    """True if one of the two numbers is the other's trailing-digit suffix and
    they share at least _SUFFIX_MATCH_DIGITS trailing digits (country code the
    only difference)."""
    if not inbound or not stored:
        return False
    short, long_ = (stored, inbound) if len(stored) <= len(inbound) else (inbound, stored)
    return len(short) >= _SUFFIX_MATCH_DIGITS and long_.endswith(short)


def user_for_number(phone: str) -> uuid.UUID | None:
    """The account linked to ``phone``, or None. Exact match first, then a
    suffix match (tolerating a stored number that omits the country code).
    Best-effort."""
    digits = normalize(phone)
    if not digits or not _available():
        return None
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id FROM whatsapp_links WHERE phone = %s", (digits,)
                )
                row = cur.fetchone()
                if row:
                    return _as_uuid(row[0])
                # No exact row — try a suffix match against all links.
                cur.execute("SELECT user_id, phone FROM whatsapp_links")
                matches = [r for r in cur.fetchall() if _suffix_match(digits, r[1] or "")]
        # Only trust a suffix match when it's unambiguous (one candidate).
        if len(matches) == 1:
            return _as_uuid(matches[0][0])
        return None
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_links] user_for_number failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return None


def set_conversation_id(user_id, conversation_id: str) -> None:
    """Remember the persistent WhatsApp conversation thread for this account."""
    if not _available() or not conversation_id:
        return
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE whatsapp_links SET conversation_id = %s, updated_at = now() "
                    "WHERE user_id = %s",
                    (conversation_id, str(_as_uuid(user_id))),
                )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_links] set_conversation_id failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


def link_to_account(guest_uid, target_uid) -> bool:
    """Re-point a guest WhatsApp number to an existing account ``target_uid``
    (unifying the number with that account). Keeps the collected contact info,
    marks it a real ('app') link, and starts a fresh WhatsApp thread under the
    target. If the target already has a linked number, the guest's extra link
    row is dropped instead (one number per account). Best-effort."""
    if not _available():
        return False
    guest = str(_as_uuid(guest_uid))
    target = str(_as_uuid(target_uid))
    if guest == target:
        return False
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM whatsapp_links WHERE user_id = %s", (target,))
                target_has_link = cur.fetchone() is not None
                if target_has_link:
                    # Target already has its own number; don't create a second,
                    # but keep the MORE COMPLETE number (the one with a country
                    # code) so routing from inbound E.164 still matches.
                    cur.execute("SELECT phone FROM whatsapp_links WHERE user_id = %s", (target,))
                    tphone = (cur.fetchone() or [""])[0] or ""
                    cur.execute("SELECT phone FROM whatsapp_links WHERE user_id = %s", (guest,))
                    gphone = (cur.fetchone() or [""])[0] or ""
                    if len(gphone) > len(tphone):
                        cur.execute(
                            "UPDATE whatsapp_links SET phone = %s, updated_at = now() "
                            "WHERE user_id = %s",
                            (gphone, target),
                        )
                    cur.execute("DELETE FROM whatsapp_links WHERE user_id = %s", (guest,))
                else:
                    cur.execute(
                        "UPDATE whatsapp_links SET user_id = %s, origin = 'app', "
                        "onboarded_at = COALESCE(onboarded_at, now()), "
                        "conversation_id = NULL, updated_at = now() "
                        "WHERE user_id = %s",
                        (target, guest),
                    )
            conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_links] link_to_account failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return False


def link_origin_for_number(phone: str) -> tuple[uuid.UUID | None, str | None]:
    """(user_id, origin) currently owning ``phone``, or (None, None)."""
    digits = normalize(phone)
    if not digits or not _available():
        return None, None
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, origin FROM whatsapp_links WHERE phone = %s", (digits,)
                )
                row = cur.fetchone()
        return (_as_uuid(row[0]), row[1] or "app") if row else (None, None)
    except Exception:  # noqa: BLE001
        return None, None


# --- one-time "this number isn't linked" notice bookkeeping ----------------

def was_notified(phone: str) -> bool:
    digits = normalize(phone)
    if not digits or not _available():
        # No store → treat as "already notified" so we never spam a stranger
        # in a loop when the DB is down.
        return True
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM whatsapp_unlinked_notices WHERE phone = %s", (digits,)
                )
                return cur.fetchone() is not None
    except Exception:  # noqa: BLE001
        return True


def mark_notified(phone: str) -> None:
    digits = normalize(phone)
    if not digits or not _available():
        return
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO whatsapp_unlinked_notices (phone) VALUES (%s) "
                    "ON CONFLICT (phone) DO NOTHING",
                    (digits,),
                )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_links] mark_notified failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


def clear_notice(phone: str) -> None:
    digits = normalize(phone)
    if not digits or not _available():
        return
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM whatsapp_unlinked_notices WHERE phone = %s", (digits,)
                )
            conn.commit()
    except Exception:  # noqa: BLE001
        pass
