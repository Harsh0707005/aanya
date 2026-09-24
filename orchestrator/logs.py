"""Command-log API — what ran on the caller's own device, and (admin only) what
ran on the server.

Endpoints (per-route auth; NO blanket dependency, like admin.py):
  - ``GET /logs/events``        REST tail   ``{scope, rows, latest_id}``
  - ``GET /logs/stream``        SSE feed    hello → backfill → live rows
  - ``GET /admin/logs``         alias of /logs/events
  - ``GET /admin/logs/stream``  alias of /logs/stream

**Authz, in this exact order** (see ``_authorize``):
  1. resolve the caller — anonymous → 401 (no lockout failure counted);
  2. ``scope`` must be ``device`` or ``server`` → 422;
  3. ``scope == "server"`` and the caller is not an admin → **403**;
  4. ``user_id`` is honoured ONLY for admins; for anyone else it is ignored and
     the query is scoped to the caller's own user id.

Step 3 is a plain, unconditional check in one small function — there is no
code path that reaches the log store for scope=server without passing it. The
security invariant is: a non-admin can only ever read ``scope=device`` rows
stamped with THEIR OWN user id.

See ``docs/logs.md`` for the full contract.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import auth_store, command_log

router = APIRouter()

_bearer = HTTPBearer(auto_error=False)

_KEEPALIVE = ": keepalive\n\n"
_POLL_SECONDS = 15


@dataclass(frozen=True)
class _Caller:
    scope: str
    is_admin: bool
    user_id: uuid.UUID  # the caller's own id
    # What to query: all_users/filter_user_id already reflect the authz rules.
    all_users: bool
    filter_user_id: str | None


def _authorize(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    scope: str = Query("device"),
    user_id: str | None = Query(None),
) -> _Caller:
    from . import server as srv

    resolved = srv._resolved_user(request, credentials)  # anonymous → 401
    if scope not in (command_log.SCOPE_DEVICE, command_log.SCOPE_SERVER):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="scope must be 'device' or 'server'",
        )
    if scope == command_log.SCOPE_SERVER and not resolved.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin required")

    if not resolved.is_admin:
        # user_id is IGNORED for non-admins — never an error, never a filter escape.
        return _Caller(scope, False, resolved.user_id, False, str(resolved.user_id))

    filter_id: str | None = None
    if user_id:
        try:
            filter_id = str(uuid.UUID(str(user_id)))
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="user_id must be a UUID"
            )
    return _Caller(scope, True, resolved.user_id, filter_id is None, filter_id)


class _Emails:
    """Best-effort user_id → email lookup, cached per response."""

    def __init__(self) -> None:
        self._cache: dict[str, str | None] = {}

    def get(self, uid: str | None) -> str | None:
        if not uid:
            return None
        if uid not in self._cache:
            try:
                user = auth_store.get_user(uuid.UUID(uid))
                self._cache[uid] = (user or {}).get("email")
            except Exception:
                self._cache[uid] = None
        return self._cache[uid]


def _serialize(row: dict, caller: _Caller, emails: _Emails) -> dict:
    out = dict(row)
    if caller.is_admin:
        email = emails.get(out.get("user_id"))
        if email:
            out["user_email"] = email
    else:
        out.pop("user_email", None)
    return out


def _events(caller: _Caller, limit: int, after_id: int) -> dict:
    rows = command_log.tail(
        caller.scope,
        user_id=caller.filter_user_id,
        all_users=caller.all_users,
        limit=limit,
        after_id=after_id if after_id > 0 else None,
    )
    emails = _Emails()
    out = [_serialize(r, caller, emails) for r in rows]
    latest = max((r["id"] for r in out), default=max(after_id, 0))
    return {"scope": caller.scope, "rows": out, "latest_id": latest}


def _frame(payload: dict) -> str:
    return f"data: {json.dumps(payload, default=str)}\n\n"


def _stream(caller: _Caller, limit: int, after_id: int) -> StreamingResponse:
    def generate():
        emails = _Emails()
        # Subscribe BEFORE the backfill read so a row landing between the two
        # cannot be missed; ids seen in the backfill are skipped when they
        # arrive live too.
        with command_log.subscribe(
            caller.scope, user_id=caller.filter_user_id, all_users=caller.all_users
        ) as q:
            yield _frame({"type": "hello", "scope": caller.scope, "admin": caller.is_admin})
            seen: set[int] = set()
            for row in command_log.tail(
                caller.scope,
                user_id=caller.filter_user_id,
                all_users=caller.all_users,
                limit=limit,
                after_id=after_id if after_id > 0 else None,
            ):
                seen.add(row["id"])
                yield _frame({**_serialize(row, caller, emails), "backfill": True})
            import queue as _queue

            while True:
                try:
                    row = q.get(timeout=_POLL_SECONDS)
                except _queue.Empty:
                    yield _KEEPALIVE
                    continue
                if row is None:
                    return
                if row["id"] in seen:
                    continue
                yield _frame(_serialize(row, caller, emails))

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/logs/events")
@router.get("/admin/logs")
def logs_events(
    caller: _Caller = Depends(_authorize),
    limit: int = Query(200, ge=1, le=1000),
    after_id: int = Query(0, ge=0),
) -> dict:
    return _events(caller, limit, after_id)


@router.get("/logs/stream")
@router.get("/admin/logs/stream")
def logs_stream(
    caller: _Caller = Depends(_authorize),
    limit: int = Query(200, ge=1, le=1000),
    after_id: int = Query(0, ge=0),
) -> StreamingResponse:
    return _stream(caller, limit, after_id)
