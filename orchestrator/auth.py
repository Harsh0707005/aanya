"""Account/session endpoints — the identity layer beneath the legacy single
`AANYA_API_TOKEN` bearer (see `auth_store.py` and `user_scope.py` for the
storage + scoping mechanics this sits on top of).

Deliberately a separate router `server.py` imports and includes, the same
house pattern `chat_api.py` already established. Unlike `chat_router` (which is
included with a blanket `dependencies=[Depends(_require_auth)]`), THIS
router is included with no such blanket dependency — signup/login must be
reachable with no token at all, and logout/whoami need the concrete resolved
user (not just a yes/no check), so their auth requirement is applied per-route
below instead.

Every route below imports what it needs from `server.py` LAZILY, inside the
function body, never at module import time. `server.py` imports THIS
module's `router` at its own top level (to call `app.include_router(...)`),
so a top-level `from .server import ...` here would risk a circular partial
import depending on which module happens to be imported first; a local
import sidesteps that entirely (the same "import where you need it, not at
the top" convention this codebase already uses e.g. in `chat_api.py`), and is
cheap — the module is already fully loaded by the time any of these routes
actually run.

**Open signup.** New accounts are active at once and get a session. With
AANYA_SIGNUP_APPROVAL=1 they are created `pending` instead (no session token)
until an admin approves them. Emails listed in `AANYA_ADMIN_EMAILS` are always
active admins.
Structured stderr events `user.signup_pending` / `user.signup_auto_approved`
are also emitted to ``notify.emit`` for transactional email (soft-fail —
never blocks or breaks signup when email is unavailable).
"""

from __future__ import annotations

import re
import secrets
import sys

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator

from . import auth_store

router = APIRouter()

# Deliberately its own instance rather than importing server.py's — a
# stateless FastAPI security scheme, so a second instance is harmless and
# keeps this module free of any top-level dependency on server.py.
_bearer = HTTPBearer(auto_error=False)

# Simple, dependency-free format check (this project does not depend on
# `email-validator`, which pydantic's EmailStr would require) — good enough
# to reject obvious garbage; the account is confirmed by actually being able
# to sign in with it, same as most real signup forms.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_MIN_PASSWORD_LENGTH = 8

_PENDING_SIGNUP_MESSAGE = (
    "Your invitation has been received. We'll be in touch as soon as it's approved."
)


def _client_ip(request: Request) -> str:
    """Duplicated from server.py on purpose (same reasoning as `_bearer`
    above) rather than imported at module load time — trivial, side-effect
    free, and this is the exact same X-Forwarded-For handling server.py's
    own `_client_ip` uses."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class SignupRequest(BaseModel):
    email: str
    password: str
    display_name: str = ""

    @field_validator("email")
    @classmethod
    def _valid_email(cls, v: str) -> str:
        v = (v or "").strip()
        if not _EMAIL_RE.match(v):
            raise ValueError("invalid email address")
        return v

    @field_validator("password")
    @classmethod
    def _valid_password(cls, v: str) -> str:
        if len(v or "") < _MIN_PASSWORD_LENGTH:
            raise ValueError(f"password must be at least {_MIN_PASSWORD_LENGTH} characters")
        return v


class LoginRequest(BaseModel):
    email: str
    password: str = Field(min_length=1)


class UserOut(BaseModel):
    id: str
    email: str
    display_name: str
    status: str
    created_at: str | None = None
    is_admin: bool = False


class SessionOut(BaseModel):
    id: str
    created_at: str | None = None
    expires_at: str | None = None
    last_seen_at: str | None = None
    user_agent: str | None = None
    ip: str | None = None


class AuthResponse(BaseModel):
    user: UserOut
    token: str
    expires_at: str | None = None


class SignupResponse(BaseModel):
    user: UserOut
    status: str
    requires_approval: bool
    message: str
    token: str | None = None
    expires_at: str | None = None


class WhoamiResponse(BaseModel):
    user: UserOut
    auth: str
    session: SessionOut | None = None
    # Owner POWERS (the master token, or an AANYA_OWNER_EMAILS account).
    is_owner: bool = False


class LogoutResponse(BaseModel):
    ok: bool = True
    revoked: int = 0


def _iso(stamp) -> str | None:
    if stamp is None:
        return None
    if hasattr(stamp, "isoformat"):
        return stamp.isoformat()
    return str(stamp)


def _user_out(row: dict) -> UserOut:
    return UserOut(
        id=str(row["id"]),
        email=row["email"],
        display_name=row.get("display_name") or "",
        status=row.get("status") or "active",
        created_at=_iso(row.get("created_at")),
        is_admin=bool(row.get("is_admin")),
    )


def _session_out(session: dict | None) -> SessionOut | None:
    if not session:
        return None
    return SessionOut(
        id=str(session.get("id")),
        created_at=_iso(session.get("created_at")),
        expires_at=_iso(session.get("expires_at")),
        last_seen_at=_iso(session.get("last_seen_at")),
        user_agent=session.get("user_agent"),
        ip=session.get("ip"),
    )


def _resolved_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> "auth_store.ResolvedUser":
    """Dependency for routes that need the CONCRETE caller (logout, whoami) —
    a thin, lazily-imported delegate to server.py's own resolver, so this
    router's auth semantics (master token OR session token, same lockout,
    same 401/429/503 behaviour) are identical everywhere in the app rather
    than a second implementation that could drift."""
    from . import server as srv

    return srv._resolved_user(request, credentials)


@router.post("/auth/signup", response_model=SignupResponse)
def signup(payload: SignupRequest, request: Request) -> SignupResponse:
    from . import server as srv

    ip = _client_ip(request)
    ip_key = f"signup-ip:{ip}"
    srv._check_lockout(ip_key)
    # Always on, whatever AANYA_AUTH_LOCKOUT says: sign-up spam and probing.
    from . import password_reset as _pr

    _pr._throttle(f"signup-always:{ip}", limit=10, window=3600)

    try:
        user = auth_store.create_user(payload.email, payload.password, payload.display_name)
    except auth_store.EmailTakenError:
        # Counts against the same per-IP lockout as a login failure would —
        # repeatedly probing for which emails already have accounts is the
        # same "brute force is expensive" shape login lockout exists for.
        srv._record_auth_failure(ip_key)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="email already registered")
    except ConnectionError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="account store unavailable (is DATABASE_URL reachable?)",
        )

    user_status = user.get("status") or "pending"
    if user_status != "active":
        # Pending (the normal invite-only case): no session — a session for a
        # non-active account would be dead on arrival (resolve_session only
        # returns status='active').
        print(
            f"[auth] event=user.signup_pending email={user['email']} user_id={user['id']}",
            file=sys.stderr,
        )
        # Soft-fail email — never raises, never blocks the response.
        from . import notify

        notify.emit("user.signup_pending", user=user)
        return SignupResponse(
            user=_user_out(user),
            status=user_status,
            requires_approval=True,
            message=_PENDING_SIGNUP_MESSAGE,
            token=None,
            expires_at=None,
        )

    # Auto-active (AANYA_ADMIN_EMAILS): issue a real session so an operator
    # can sign in immediately without waiting for approval.
    created = auth_store.create_session(
        user["id"], user_agent=request.headers.get("user-agent", ""), ip=ip
    )
    if created is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="account store unavailable (is DATABASE_URL reachable?)",
        )
    raw_token, session = created
    print(
        f"[auth] event=user.signup_auto_approved email={user['email']} user_id={user['id']}",
        file=sys.stderr,
    )
    from . import notify

    notify.emit("user.signup_auto_approved", user=user)
    return SignupResponse(
        user=_user_out(user),
        status="active",
        requires_approval=False,
        message="Your account is ready.",
        token=raw_token,
        expires_at=_iso(session.get("expires_at")),
    )


@router.post("/auth/login", response_model=AuthResponse)
def login(payload: LoginRequest, request: Request):
    from . import server as srv

    ip = _client_ip(request)
    email_norm = (payload.email or "").strip().lower()
    ip_key = f"login-ip:{ip}"
    email_key = f"login-email:{email_norm}"
    srv._check_lockout(ip_key)
    srv._check_lockout(email_key)
    # Always on, whatever AANYA_AUTH_LOCKOUT says. Only failures count, so
    # normal use is never limited but guessing is.
    from . import password_reset as _pr

    fail_ip = f"login-fail-ip:{ip}"
    fail_email = f"login-fail-email:{email_norm}"
    _pr._throttle(fail_ip, limit=30, window=900, count=False)
    if email_norm:
        _pr._throttle(fail_email, limit=10, window=900, count=False)

    row = auth_store.find_user_for_login(email_norm)
    ok = bool(row) and auth_store.verify_password(row.get("password_hash") or "", payload.password)
    if not ok:
        _pr._record_failure(fail_ip)
        if email_norm:
            _pr._record_failure(fail_email)
        srv._record_auth_failure(ip_key)
        if email_norm:
            srv._record_auth_failure(email_key)
        # Deliberately identical for "no such account" and "wrong password" —
        # distinguishing them would let an attacker enumerate real emails.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid email or password")

    account_status = row.get("status") or ""
    if account_status != "active":
        # Correct password but not active — do NOT count as a lockout failure.
        # Return JSONResponse directly so the body keeps both `error` and
        # `code` (HTTPException's handler wraps detail into {"error": ...}
        # alone).
        if account_status == "pending":
            code = "pending"
            message = (
                "Your account is waiting for approval. "
                "We'll be in touch as soon as it's approved."
            )
        elif account_status == "declined":
            code = "declined"
            message = (
                "This account wasn't approved. "
                "Reply to the invitation email if you think that's a mistake."
            )
        else:
            code = "inactive"
            message = "This account is not active."
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"error": message, "code": code, "status": account_status},
        )

    created = auth_store.create_session(
        row["id"], user_agent=request.headers.get("user-agent", ""), ip=ip
    )
    if created is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="account store unavailable (is DATABASE_URL reachable?)",
        )
    raw_token, session = created
    user_out = {k: v for k, v in row.items() if k != "password_hash"}
    return AuthResponse(user=_user_out(user_out), token=raw_token, expires_at=_iso(session.get("expires_at")))


@router.post("/auth/logout", response_model=LogoutResponse)
def logout(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> LogoutResponse:
    """Revoke the CURRENT session. A master-token caller has no session to
    revoke — returns revoked=0, still 200.

    Idempotent BY DESIGN, not just by accident: revoking an already-revoked
    token must still return 200, but a revoked token can no longer prove who
    is calling via the normal (strict) session resolution — so a second
    logout call with the same token would otherwise 401 instead of being a
    no-op. Deliberately does its OWN lenient lookup (any session row
    matching this token's hash, regardless of revoked/expired state) rather
    than going through `_resolved_user`/`resolve_session`, which is correct
    for every OTHER endpoint but wrong here specifically.
    """
    from . import server as srv

    ip = _client_ip(request)
    supplied = credentials.credentials if credentials else ""
    expected = srv._expected_token()
    if supplied and expected and secrets.compare_digest(supplied, expected):
        return LogoutResponse(ok=True, revoked=0)

    session_row = auth_store.find_session_by_token(supplied) if supplied else None
    if session_row is None:
        if not expected:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="server misconfigured: AANYA_API_TOKEN is not set",
            )
        # Same rule as server._resolve_token: credential first, lockout only
        # for a token that was actually presented and is wrong.
        if not supplied:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="authentication required"
            )
        srv._check_lockout(ip)
        srv._record_auth_failure(ip)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid or missing bearer token")

    n = auth_store.revoke_session(supplied)
    return LogoutResponse(ok=True, revoked=n)


@router.get("/auth/whoami", response_model=WhoamiResponse)
def whoami(resolved: "auth_store.ResolvedUser" = Depends(_resolved_user)) -> WhoamiResponse:
    user_row = {
        "id": resolved.user_id,
        "email": resolved.email,
        "display_name": resolved.display_name,
        "status": resolved.status,
        "created_at": resolved.created_at,
        "is_admin": resolved.is_admin,
    }
    return WhoamiResponse(
        user=_user_out(user_row),
        auth=resolved.auth_method,
        session=_session_out(resolved.session),
        is_owner=bool(resolved.is_owner),
    )


# ----------------------------------------------------------------- profile
class ProfileOut(BaseModel):
    email: str
    display_name: str = ""
    gender: str = ""
    country: str = ""
    city: str = ""
    timezone: str = ""
    language: str = ""
    editable: bool = True


class ProfileUpdate(BaseModel):
    """Every field is optional; one that is left out is not changed, and an
    empty string clears it."""

    display_name: str | None = Field(default=None, max_length=80)
    gender: str | None = Field(default=None, max_length=80)
    country: str | None = Field(default=None, max_length=80)
    city: str | None = Field(default=None, max_length=80)
    timezone: str | None = Field(default=None, max_length=80)
    language: str | None = Field(default=None, max_length=80)


@router.get("/auth/profile", response_model=ProfileOut)
def get_profile(resolved: "auth_store.ResolvedUser" = Depends(_resolved_user)) -> ProfileOut:
    """The caller's own name and the optional details they have given."""
    if resolved.auth_method != "session":
        # The master token is not a person's account: nothing to edit.
        return ProfileOut(email=resolved.email or "", display_name=resolved.display_name or "", editable=False)
    got = auth_store.get_profile(resolved.user_id)
    if got is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Your details are unavailable right now.")
    return ProfileOut(**got)


@router.patch("/auth/profile", response_model=ProfileOut)
def update_profile(payload: ProfileUpdate, resolved: "auth_store.ResolvedUser" = Depends(_resolved_user)) -> ProfileOut:
    """Change the caller's own name or optional details."""
    if resolved.auth_method != "session":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Sign in with your account to edit these details.")
    data = payload.model_dump(exclude_unset=True)
    name = data.pop("display_name", None)
    if name is not None and not " ".join(str(name).split()):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Your name can't be empty.")
    got = auth_store.update_profile(resolved.user_id, display_name=name, values=data)
    if got is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Couldn't save your details right now.")
    try:  # aanya is told who she is talking to from this row: show the change on the next message
        from . import core as _core

        _core.forget_person(resolved.user_id)
    except Exception:
        pass
    return ProfileOut(**got)
