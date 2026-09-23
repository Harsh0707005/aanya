"""Admin API — invite approval and user management for the multi-user
identity layer.

**Endpoints** (all JSON, all admin-only):
  - ``GET  /admin/users`` — paginated user list (optional ``status`` filter)
  - ``GET  /admin/users/{user_id}`` — detail + paginated conversations/memories
  - ``POST /admin/users/{user_id}/approve`` — set status ``active``
  - ``POST /admin/users/{user_id}/decline`` — set status ``declined``
  - ``POST /admin/users/{user_id}/admin`` — set/clear ``is_admin``

**Auth model.** Owner/master token (``AANYA_API_TOKEN``) OR a session token
whose resolved user has ``is_admin``. Unauthenticated callers get 401;
authenticated non-admins get 403. Auth is applied per-route via
``require_admin`` (same lazy-import-of-server pattern as ``auth.py``).

**Events.** Successful approve / decline / admin changes print a structured
stderr line (``[admin] event=user.approved ...``) and fire soft-fail
transactional emails via ``notify.emit`` (approve / decline only). A
follow-up task may also render these in an admin panel.
"""

from __future__ import annotations

import sys
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from . import auth_store, conversations, user_scope
from .memory import store as memory_store

router = APIRouter()

_bearer = HTTPBearer(auto_error=False)


def _iso(stamp) -> str | None:
    if stamp is None:
        return None
    if hasattr(stamp, "isoformat"):
        return stamp.isoformat()
    return str(stamp)


def _parse_user_id(user_id: str) -> uuid.UUID:
    """Validate ``user_id`` as a UUID; malformed ids become a clean 404."""
    try:
        return uuid.UUID(str(user_id))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")


def require_admin(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> "auth_store.ResolvedUser":
    """Resolve the caller (master token OR session) and require ``is_admin``.
    Unauthenticated → 401 (from ``_resolved_user``); non-admin → 403."""
    from . import server as srv

    resolved = srv._resolved_user(request, credentials)
    if not resolved.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin required")
    return resolved


def _public_user(row: dict) -> dict:
    """Serialize an admin user row for JSON (ids/stamps as strings)."""
    out = {
        "id": str(row["id"]),
        "email": row.get("email"),
        "display_name": row.get("display_name") or "",
        "status": row.get("status"),
        "is_admin": bool(row.get("is_admin")),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
        "last_active_at": _iso(row.get("last_active_at")),
        "session_count": int(row.get("session_count") or 0),
    }
    if "approved_at" in row:
        out["approved_at"] = _iso(row.get("approved_at"))
    if "approved_by" in row:
        ab = row.get("approved_by")
        out["approved_by"] = str(ab) if ab is not None else None
    if "declined_at" in row:
        out["declined_at"] = _iso(row.get("declined_at"))
    if "is_owner" in row:
        out["is_owner"] = bool(row["is_owner"])
    return out


class AdminFlagBody(BaseModel):
    is_admin: bool


@router.get("/admin/users")
def list_users(
    status_filter: str | None = Query(None, alias="status"),
    limit: int = Query(50),
    offset: int = Query(0),
    _admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    limit = max(0, min(int(limit), 200))
    offset = max(0, int(offset))
    users = auth_store.list_users(limit=limit, offset=offset, status=status_filter)
    total = auth_store.count_users(status=status_filter)
    return {
        "users": [_public_user(u) for u in users],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/admin/users/{user_id}")
def get_user(
    user_id: str,
    conv_limit: int = Query(50),
    conv_offset: int = Query(0),
    mem_limit: int = Query(50),
    mem_offset: int = Query(0),
    _admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    uid = _parse_user_id(user_id)
    detail = auth_store.get_user_detail(uid)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")

    conv_limit = max(0, min(int(conv_limit), 100))
    conv_offset = max(0, int(conv_offset))
    mem_limit = max(0, min(int(mem_limit), 100))
    mem_offset = max(0, int(mem_offset))

    with user_scope.acting_as(uid):
        conv_total = conversations.count_conversations()
        conv_rows = conversations.list_conversations(limit=conv_limit, offset=conv_offset)
        mem_total = memory_store.count_memories()
        mem_rows = memory_store.list_memories_page(limit=mem_limit, offset=mem_offset)

    conv_items = [
        {
            "id": r["id"],
            "title": r.get("title"),
            "updated_at": _iso(r.get("updated_at")),
            "source": r.get("source"),
            "message_count": int(r.get("message_count") or 0),
        }
        for r in conv_rows
        if r.get("kind") == "conversation"
    ]
    mem_items = []
    for m in mem_rows:
        mem_items.append(
            {
                "id": m.get("id"),
                "type": m.get("type"),
                "content": m.get("content"),
                "confidence": m.get("confidence"),
                "created_at": _iso(m.get("created_at")),
                "last_accessed_at": _iso(m.get("last_accessed_at")),
                "access_count": m.get("access_count"),
                "archived": m.get("archived"),
            }
        )

    user_out = _public_user(detail)
    user_out["is_owner"] = user_scope.is_owner(uid)

    return {
        "user": user_out,
        "stats": {
            "conversations": conv_total,
            "memories": mem_total,
            "sessions": int(detail.get("session_count") or 0),
        },
        "conversations": {
            "total": conv_total,
            "limit": conv_limit,
            "offset": conv_offset,
            "items": conv_items,
        },
        "memories": {
            "total": mem_total,
            "limit": mem_limit,
            "offset": mem_offset,
            "items": mem_items,
        },
    }


@router.post("/admin/users/{user_id}/approve")
def approve_user(
    user_id: str,
    admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    uid = _parse_user_id(user_id)
    if user_scope.is_owner(uid):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cannot approve the owner pseudo-user",
        )
    existing = auth_store.get_user_detail(uid)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    if existing.get("status") == "active":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="user is already active",
        )
    updated = auth_store.set_user_status(uid, "active", actor_id=admin.user_id)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    print(
        f"[admin] event=user.approved user_id={uid} actor={admin.user_id}",
        file=sys.stderr,
    )
    # Soft-fail email — after the DB write + event line so an email problem
    # can never make this endpoint fail or return the wrong thing.
    from . import notify

    notify.emit("user.approved", user=updated)
    out = _public_user(updated)
    out["is_owner"] = False
    return {"ok": True, "event": "user.approved", "user": out}


@router.post("/admin/users/{user_id}/decline")
def decline_user(
    user_id: str,
    admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    uid = _parse_user_id(user_id)
    if user_scope.is_owner(uid):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cannot decline the owner pseudo-user",
        )
    existing = auth_store.get_user_detail(uid)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    updated = auth_store.set_user_status(uid, "declined", actor_id=admin.user_id)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    print(
        f"[admin] event=user.declined user_id={uid} actor={admin.user_id}",
        file=sys.stderr,
    )
    from . import notify

    notify.emit("user.declined", user=updated)
    out = _public_user(updated)
    out["is_owner"] = False
    return {"ok": True, "event": "user.declined", "user": out}


@router.post("/admin/users/{user_id}/admin")
def set_admin_flag(
    user_id: str,
    body: AdminFlagBody,
    admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    uid = _parse_user_id(user_id)
    if user_scope.is_owner(uid) and not body.is_admin:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cannot clear is_admin on the owner pseudo-user",
        )
    existing = auth_store.get_user_detail(uid)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    updated = auth_store.set_user_admin(uid, body.is_admin)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    print(
        f"[admin] event=user.admin_changed user_id={uid} actor={admin.user_id} "
        f"is_admin={bool(body.is_admin)}",
        file=sys.stderr,
    )
    out = _public_user(updated)
    out["is_owner"] = user_scope.is_owner(uid)
    return {"ok": True, "user": out}
