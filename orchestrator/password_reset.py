"""Setting and resetting a password through an emailed one-time link.

Three public routes (no sign-in needed, by nature):

  POST /auth/password/forgot  {email}            ask for a link
  POST /auth/password/check   {token}            is this link still good?
  POST /auth/password/reset   {token, password}  use it

What keeps it safe, in one place:

- The token is 32 random bytes. Only its SHA-256 is stored (auth_store), it
  works once, expires (1 hour for a link someone asked for, 48 hours for one
  we send to a person we've just invited), and asking for a new link kills the
  old one. It travels in the URL FRAGMENT (``#t=``), which browsers never send
  to a server, so it isn't in access logs or Referer headers.
- "Forgot" answers the same way whether or not the email has an account, so it
  can't be used to find out who has one. The email is sent in a background
  thread so the response time doesn't give it away either.
- Every route has its own rate limit that is always on (the sign-in lockout
  setting doesn't govern these). A bad guess costs a lot and a good one is
  impossible: the token space is 2**256.
- Setting a password signs out every device and cancels any other open link.
  The owner account and anything not active can't use a link.
- Responses are never cached, and nothing logs a token.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from collections import defaultdict

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from . import auth_store

router = APIRouter()

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LENGTH = 8
# argon2 runs on whatever it is given, so an enormous "password" is a cheap way
# to burn CPU.
MAX_PASSWORD_LENGTH = 200

_FORGOT_REPLY = (
    "If that email has an aanya account, we've sent a link to set a new password. "
    "It can take a minute to arrive."
)
_INVALID_LINK = "This link has expired or has already been used. Ask for a new one."


def site_url() -> str:
    return (os.environ.get("AANYA_SITE_URL") or "https://doitaanya.com").rstrip("/")


def operator_address() -> str:
    """Who is told when an invited person sets their password."""
    return (os.environ.get("AANYA_ONBOARDING_NOTIFY_TO")
            or os.environ.get("AANYA_WAITLIST_NOTIFY_TO")
            or "owner@example.com").strip()


def link_for(raw_token: str) -> str:
    """The link that goes in the email. The token is in the fragment on purpose."""
    return f"{site_url()}/reset-password#t={raw_token}"


# ---------------------------------------------------------------------
# Rate limits (always on)
# ---------------------------------------------------------------------

_lock = threading.Lock()
_hits: dict[str, list[float]] = defaultdict(list)


def _retry_after(key: str, limit: int, window: float, now: float) -> int:
    """Seconds until `key` is under `limit` again, or 0 if it already is."""
    recent = [t for t in _hits[key] if now - t < window]
    _hits[key] = recent
    if len(recent) < limit:
        return 0
    return max(1, int(window - (now - recent[len(recent) - limit])) + 1)


def _throttle(key: str, limit: int, window: float, *, count: bool = True) -> None:
    """Raise 429 when `key` has used up `limit` hits in the last `window`
    seconds. With count=False the call only checks (for failure counting)."""
    if os.environ.get("AANYA_PASSWORD_RATE", "").strip().lower() in {"off", "0", "false"}:
        return
    now = time.monotonic()
    with _lock:
        wait = _retry_after(key, limit, window, now)
        if wait:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many attempts. Wait a while and try again.",
                headers={"Retry-After": str(wait)},
            )
        if count:
            _hits[key].append(now)
        # Don't let the table grow without bound.
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 3600]:
                _hits.pop(k, None)


def _record_failure(key: str) -> None:
    if os.environ.get("AANYA_PASSWORD_RATE", "").strip().lower() in {"off", "0", "false"}:
        return
    with _lock:
        _hits[key].append(time.monotonic())


def reset_limits() -> None:
    """Tests only."""
    with _lock:
        _hits.clear()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _mask_email(email: str) -> str:
    """j***n@example.com: enough for someone to recognise their own address."""
    local, _, domain = (email or "").partition("@")
    if len(local) <= 2:
        shown = local[:1] + "***"
    else:
        shown = local[0] + "***" + local[-1]
    return f"{shown}@{domain}"


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


# ---------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------


class ForgotRequest(BaseModel):
    email: str

    @field_validator("email")
    @classmethod
    def _valid_email(cls, v: str) -> str:
        v = (v or "").strip()
        if not _EMAIL_RE.match(v) or len(v) > 320:
            raise ValueError("invalid email address")
        return v


class TokenRequest(BaseModel):
    token: str

    @field_validator("token")
    @classmethod
    def _bounded(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or len(v) > 200:
            raise ValueError("invalid token")
        return v


class ResetRequest(TokenRequest):
    password: str

    @field_validator("password")
    @classmethod
    def _valid_password(cls, v: str) -> str:
        if len(v or "") < MIN_PASSWORD_LENGTH:
            raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
        if len(v) > MAX_PASSWORD_LENGTH:
            raise ValueError(f"password must be at most {MAX_PASSWORD_LENGTH} characters")
        return v


@router.post("/auth/password/forgot")
def forgot(payload: ForgotRequest, request: Request, response: Response):
    _no_store(response)
    email = payload.email.strip().lower()
    # Counted whether or not the account exists, so the limit tells nothing.
    _throttle(f"pw-forgot-ip:{_client_ip(request)}", limit=8, window=3600)
    _throttle(f"pw-forgot-email:{email}", limit=3, window=3600)

    try:
        user = auth_store.find_user_by_email(email)
    except Exception:
        user = None
    if user and user.get("status") == "active":
        raw = auth_store.create_password_token(user["id"], purpose="reset")
        if raw:
            print(
                f"[auth] event=user.password_reset_requested user_id={user['id']}",
                file=sys.stderr,
            )
            from . import notify

            notify.emit("user.password_reset_requested", user=user, url=link_for(raw))
    return {"ok": True, "message": _FORGOT_REPLY}


@router.post("/auth/password/check")
def check(payload: TokenRequest, request: Request, response: Response):
    _no_store(response)
    _throttle(f"pw-check-ip:{_client_ip(request)}", limit=40, window=900)
    try:
        info = auth_store.peek_password_token(payload.token)
    except auth_store.StoreUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Accounts are unavailable right now, try again shortly.")
    if not info:
        _record_failure(f"pw-bad-ip:{_client_ip(request)}")
        return {"valid": False}
    return {"valid": True, "email_hint": _mask_email(info["email"]), "purpose": info["purpose"]}


@router.post("/auth/password/reset")
def reset(payload: ResetRequest, request: Request, response: Response):
    _no_store(response)
    ip = _client_ip(request)
    bad_key = f"pw-bad-ip:{ip}"
    # Only failures count against this one, so a person who typed a short
    # password a few times is not locked out, but a guesser is.
    _throttle(bad_key, limit=10, window=900, count=False)

    try:
        peek = auth_store.peek_password_token(payload.token)
    except auth_store.StoreUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Accounts are unavailable right now, try again shortly.")
    if not peek:
        _record_failure(bad_key)
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST,
                            content={"error": _INVALID_LINK, "code": "invalid_link"},
                            headers={"Cache-Control": "no-store"})
    if payload.password.strip().lower() == (peek["email"] or "").strip().lower():
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST,
                            content={"error": "Choose a password that isn't your email address.",
                                     "code": "weak_password"},
                            headers={"Cache-Control": "no-store"})

    try:
        done = auth_store.set_password_with_token(payload.token, payload.password)
    except auth_store.StoreUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Accounts are unavailable right now, try again shortly.")
    if not done:
        _record_failure(bad_key)
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST,
                            content={"error": _INVALID_LINK, "code": "invalid_link"},
                            headers={"Cache-Control": "no-store"})

    print(
        f"[auth] event=user.password_set user_id={done['user_id']} purpose={done['purpose']}",
        file=sys.stderr,
    )
    from . import notify

    notify.emit(
        "user.password_set",
        user={"email": done["email"], "display_name": done["display_name"]},
        welcome=(done["purpose"] == "welcome"),
    )
    if done["purpose"] == "welcome":
        # Somebody we invited opened the email and set a password: they are
        # getting started. A normal "forgot password" is not worth a message.
        notify.emit(
            "admin.invitee_password_set",
            user={"email": done["email"], "display_name": done["display_name"]},
            to=operator_address(),
        )
    return {"ok": True, "message": "Your password is set. You can sign in now."}
