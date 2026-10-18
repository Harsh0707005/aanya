"""What an error looks like to the person who hit it.

On a shared production server most people are not technical, and a raw
exception ("psycopg.OperationalError: connection to server at ...", "Error
code: 429 - [{'error': ...}]") is both useless to them and a leak of server
internals. So in production a non-owner gets ONE plain sentence and the
detail goes to the server log; the owner (and everyone in dev mode) keeps
the detail, which is what they debug with.

Exceptions that already carry a sentence written for people (quota and rate
limit refusals) pass through unchanged.
"""

from __future__ import annotations

import sys

from . import deployment, user_scope

GENERIC = "Something went wrong on aanya's side. Please try again in a moment."
SERVICE_BUSY = "aanya's AI service is busy right now. Please try again in a minute."
SERVICE_UNREACHABLE = "aanya couldn't reach the AI service just now. Please try again in a moment."
TRANSCRIPTION = "aanya couldn't understand that recording. Please try again."
SPEECH = "aanya couldn't speak that reply right now."
TASK_FAILED = "This task ran into a problem and stopped. You can ask aanya to try it again."
MONITORS_UNAVAILABLE = "Monitors are temporarily unavailable. Please try again in a moment."

_UNSET = object()


def shows_details(user_id=_UNSET) -> bool:
    """Whether this caller sees raw technical detail: always in dev mode,
    and for the owner (master token or an AANYA_OWNER_EMAILS account) in
    production."""
    if not deployment.is_production():
        return True
    uid = user_scope.effective_user_id() if user_id is _UNSET else user_id
    try:
        return user_scope.is_owner(uid)
    except Exception:
        return False


def _readable_message(exc: BaseException) -> str | None:
    """A message the exception itself wrote for people, if it has one."""
    try:
        from . import limits, quota

        if isinstance(exc, (quota.QuotaExceeded, limits.RateLimited)):
            return getattr(exc, "message", None) or str(exc)
    except Exception:
        pass
    msg = getattr(exc, "user_message", None)
    return msg if isinstance(msg, str) and msg.strip() else None


def _classify(text: str) -> str:
    low = text.lower()
    if "429" in low or "rate limit" in low or "resource_exhausted" in low or "quota" in low:
        return SERVICE_BUSY
    if any(k in low for k in ("timed out", "timeout", "connection", "unreachable", "502", "503", "504")):
        return SERVICE_UNREACHABLE
    return GENERIC


def for_caller(exc_or_text, plain: str | None = None, *, user_id=_UNSET, where: str = "") -> str:
    """The error text to hand back to the current caller.

    `plain` is the sentence a non-owner sees in production; when omitted it is
    chosen from the error text (busy / unreachable / generic). The full detail
    is always written to the server log when it is withheld."""
    if isinstance(exc_or_text, BaseException):
        readable = _readable_message(exc_or_text)
        if readable:
            return readable
        detail = str(exc_or_text) or exc_or_text.__class__.__name__
    else:
        detail = str(exc_or_text or "")
    if shows_details(user_id):
        return detail
    if where:
        print(f"[server] {where}: {detail}", file=sys.stderr, flush=True)
    return plain or _classify(detail)


def meta_for_caller(exc: BaseException, *, user_id=_UNSET) -> dict:
    """Extra fields for an error event, so a client never has to guess what kind
    of failure it was from the wording. A model provider refusing the call is
    kind "provider" (with which provider and why); the raw detail is included
    only for callers who see details. Never claims an auth problem: aanya's own
    sign-in failures are HTTP 401s, not error events."""
    try:
        from . import provider_errors

        if isinstance(exc, provider_errors.ProviderUnavailable):
            meta = {"kind": "provider", "provider": exc.provider, "reason": exc.reason}
            if shows_details(user_id):
                meta["detail"] = exc.detail
            return meta
        if provider_errors.classify(exc):
            return {"kind": "provider", "reason": provider_errors.classify(exc)}
    except Exception:
        pass
    return {"kind": "error"}
