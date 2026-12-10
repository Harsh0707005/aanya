"""Admin API — invite approval and user management for the multi-user
identity layer.

**Endpoints** (all JSON, all admin-only):
  - ``GET  /admin/users`` — paginated user list (optional ``status`` filter)
  - ``GET  /admin/users/{user_id}`` — detail + paginated conversations/memories
  - ``GET  /admin/users/{user_id}/conversations/{conversation_id}/messages`` —
    read one of that user's conversations (same message shape as the chat API's
    own ``GET /conversations/{id}/messages``)
  - ``POST /admin/users/{user_id}/approve`` — set status ``active``
  - ``POST /admin/users/{user_id}/decline`` — set status ``declined``
  - ``POST /admin/users/{user_id}/admin`` — set/clear ``is_admin``
  - ``DELETE /admin/users/{user_id}`` — delete the account and all its data (body ``{"confirm": email}``)
  - ``GET  /admin/presence`` — who is connected right now (chat sockets + device links)

**Voice day-groups.** ``day:<date>`` items are synthetic groups the chat UIs
build out of un-threaded voice exchanges — they are not rows in the
``conversations`` table and the only reader for them (``day_exchanges``) is not
user-scoped. So they are EXCLUDED from the admin conversation list
(``conversations.day_groups == "excluded"`` in the ``GET /admin/users/{id}``
payload) and asking for one directly is a clear 404, never an unscoped read.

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


class DeleteBody(BaseModel):
    confirm: str = ""


def _live_device(info) -> dict:
    import time

    now = time.monotonic()
    return {
        "device_id": info.device_id,
        "name": info.name,
        "platform": info.platform,
        "transport": info.transport,
        "version": getattr(info, "version", "") or "",
        "os_version": getattr(info, "os_version", "") or "",
        "arch": getattr(info, "arch", "") or "",
        "connected_for_s": int(max(0.0, now - info.registered_at)),
        "quiet_for_s": int(max(0.0, now - info.last_seen)),
    }


def _presence_map() -> dict[str, dict]:
    """Who is connected RIGHT NOW, keyed by user id: open chat sockets
    (the app is running and signed in) and live device links (the app's Mac
    or PC is reachable for tools)."""
    out: dict[str, dict] = {}
    try:
        from . import ws_hub

        for uid, n in ws_hub.connected_user_ids().items():
            out.setdefault(uid, {"chat_connections": 0, "devices": []})["chat_connections"] = n
    except Exception:
        pass
    try:
        from .device_registry import registry as device_registry

        for info in device_registry.list_all_live():
            out.setdefault(info.user_id, {"chat_connections": 0, "devices": []})["devices"].append(_live_device(info))
    except Exception:
        pass
    for entry in out.values():
        entry["online"] = bool(entry["chat_connections"] or entry["devices"])
    return out


def _attach_presence(rows: list[dict]) -> list[dict]:
    """Add ``online`` / ``chat_connections`` / ``devices`` (live) and
    ``devices_seen`` (what ever connected, with app version and OS) to
    serialized user rows."""
    presence = _presence_map()
    try:
        from . import device_history

        seen = device_history.for_users([r["id"] for r in rows])
    except Exception:
        seen = {}
    for r in rows:
        p = presence.get(r["id"]) or {"online": False, "chat_connections": 0, "devices": []}
        r["online"] = bool(p.get("online"))
        r["chat_connections"] = int(p.get("chat_connections") or 0)
        r["devices"] = list(p.get("devices") or [])
        r["devices_seen"] = list(seen.get(r["id"]) or [])
        latest = r["devices"][0] if r["devices"] else (r["devices_seen"][0] if r["devices_seen"] else None)
        r["app_version"] = (latest or {}).get("version") or None
        r["platform"] = (latest or {}).get("platform") or None
    return rows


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
        "users": _attach_presence([_public_user(u) for u in users]),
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
    _attach_presence([user_out])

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
            # Synthetic "Voice · day" groups are never listed here (see the
            # module docstring) — say so, so a UI doesn't wonder where they went.
            "day_groups": "excluded",
        },
        "memories": {
            "total": mem_total,
            "limit": mem_limit,
            "offset": mem_offset,
            "items": mem_items,
        },
    }


@router.get("/admin/users/{user_id}/conversations/{conversation_id}/messages")
def get_user_conversation_messages(
    user_id: str,
    conversation_id: str,
    _admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    """Read one conversation belonging to ``user_id``.

    Ownership is verified through the scope-aware ``get_conversation`` under
    ``acting_as(uid)`` BEFORE any exchange is read —
    ``conversation_exchanges`` itself has no user scope (the ``exchanges``
    table has no ``user_id``), so without that check an admin URL with a
    mismatched user/conversation pair would happily read another user's thread.
    ``day:`` voice groups are not conversations (see the module docstring) →
    404 with an explicit message.
    """
    from . import chat_api, pending_turns

    uid = _parse_user_id(user_id)
    detail = auth_store.get_user_detail(uid)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")

    if conversation_id.startswith("day:"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="voice day-groups are not conversations and are not readable from the admin panel",
        )

    with user_scope.acting_as(uid):
        row = conversations.get_conversation(conversation_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="conversation not found")

    # The exchange rows ARE user-stamped (``exchanges.user_id``), and
    # ``conversation_exchanges`` filters by the effective user. Reading them
    # under the admin's own scope returned nothing for any other user's
    # conversation ("0 messages" in the admin panel while the thread was full),
    # so the read happens as the conversation's owner, same as the check above.
    with user_scope.acting_as(uid):
        exchanges = conversations.conversation_exchanges(conversation_id)
        interrupted = pending_turns.interrupted(conversation_id)
        # Helper results are looked up by task id ("t3"), which is only unique
        # within one server run and is scoped to the effective user — so this
        # must also run as the conversation's owner, or the admin's own "t3"
        # (a different person's work) gets shown in this person's chat.
        messages = chat_api.format_chat_messages(exchanges)
    # Same as the chat API endpoint: a turn that was sent but never answered (the
    # app was closed mid-reply) is shown as the user's text + interrupted flag.
    for turn in interrupted:
        messages.append(
            {
                "id": f"pending-{turn['id']}",
                "query": turn["query"],
                "response": "",
                "created_at": _iso(turn.get("started_at")),
                "interrupted": True,
                "steps": [],
                "tasks": [],
            }
        )

    return {
        "user": _public_user(detail),
        "conversation": {
            "id": row["id"],
            "title": row.get("title"),
            "source": row.get("source"),
            "updated_at": _iso(row.get("updated_at")),
            "message_count": len(messages),
            "total_messages": len(exchanges),
        },
        "messages": messages,
    }


@router.get("/admin/users/{user_id}/files/{file_id}")
def get_user_file(
    user_id: str,
    file_id: str,
    admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    """Serve one file that ``user_id`` uploaded or that aanya made for them.

    Read as the file's owner (same pattern as the conversation read above), so
    the usual per-user file check still decides, and only an admin gets here.
    """
    from fastapi.responses import FileResponse

    from . import attachments, outbound_files

    uid = _parse_user_id(user_id)
    if auth_store.get_user_detail(uid) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    with user_scope.acting_as(uid):
        path = outbound_files.resolve(file_id) or attachments.resolve_upload(file_id)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="file not found")
    name = path.name.split("_", 1)[1] if "_" in path.name else path.name
    media = outbound_files.guess_content_type(name)
    inline = media.startswith("image/") or media == "application/pdf"
    headers = {"X-Content-Type-Options": "nosniff"}
    if media != "application/pdf":
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"
    return FileResponse(
        path,
        filename=name,
        media_type=media,
        content_disposition_type="inline" if inline else "attachment",
        headers=headers,
    )


@router.post("/admin/users/{user_id}/approve")
def approve_user(
    user_id: str,
    admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    uid = _parse_user_id(user_id)
    if user_scope.is_owner_identity(uid):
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
    if user_scope.is_owner_identity(uid):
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
    if user_scope.is_owner_identity(uid) and not body.is_admin:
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


@router.get("/admin/presence")
def presence(_admin: "auth_store.ResolvedUser" = Depends(require_admin)):
    """Everyone connected right now: open chat sockets and live device links,
    keyed by user id. The users list carries the same per row; this is the
    cheap whole-picture read a dashboard can poll."""
    pm = _presence_map()
    return {
        "users": pm,
        "online_count": sum(1 for p in pm.values() if p.get("online")),
        "device_count": sum(len(p.get("devices") or []) for p in pm.values()),
    }


@router.delete("/admin/users/{user_id}")
def delete_user(
    user_id: str,
    body: DeleteBody | None = None,
    admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    """Delete a person's account and every row stored under their user id
    (conversations, memories, tasks, schedules, credentials, …) plus their
    server workspace. One transaction: all or nothing. Guards: never the
    owner pseudo-user, never an owner-email account, never yourself; the
    body must repeat the account's email (``{"confirm": email}``)."""
    uid = _parse_user_id(user_id)
    if user_scope.is_owner_identity(uid):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cannot delete the owner pseudo-user")
    if user_scope.is_owner(uid):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cannot delete an owner account")
    if admin.user_id is not None and str(admin.user_id) == str(uid):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="you cannot delete your own account from here")
    existing = auth_store.get_user_detail(uid)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    email = (existing.get("email") or "").strip().lower()
    confirm = ((body.confirm if body else "") or "").strip().lower()
    if not confirm or confirm != email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="confirm the deletion by sending the account's email address",
        )
    from . import account_delete

    try:
        result = account_delete.purge_user(uid)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"delete failed: {exc}")
    # Their live device links lose their registry entries now; the sessions
    # went with the users row, so the app's next request signs it out.
    try:
        from .device_registry import registry as device_registry

        for info in device_registry.list_live(str(uid)):
            device_registry.unregister(str(uid), info.device_id)
    except Exception:
        pass
    print(
        f"[admin] event=user.deleted user_id={uid} email={email} actor={admin.user_id} "
        f"rows={sum(result['tables'].values())}",
        file=sys.stderr,
    )
    return {"ok": True, "event": "user.deleted", "user_id": str(uid), "email": email, "deleted": result}


# ---------------------------------------------------------------------------
# WhatsApp: every conversation across all users (read-only, admin)
# ---------------------------------------------------------------------------

@router.get("/admin/whatsapp/conversations")
def whatsapp_conversations(
    limit: int = Query(50),
    offset: int = Query(0),
    search: str | None = Query(None),
    _admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    """Every WhatsApp number aanya has chatted with, newest first, joined to
    the linked account. Read-only."""
    from . import whatsapp_cloud

    return whatsapp_cloud.admin_conversations(limit=limit, offset=offset, search=search)


@router.get("/admin/whatsapp/conversations/{phone}/messages")
def whatsapp_conversation_messages(
    phone: str,
    limit: int = Query(200),
    offset: int = Query(0),
    _admin: "auth_store.ResolvedUser" = Depends(require_admin),
):
    """Every message in one WhatsApp conversation (one external number),
    oldest first. Read-only."""
    from . import whatsapp_cloud

    return whatsapp_cloud.admin_messages(phone, limit=limit, offset=offset)


@router.get("/admin/whatsapp/media/{file_id}")
def whatsapp_media(
    file_id: str,
    request: Request,
    credentials: "HTTPAuthorizationCredentials | None" = Depends(_bearer),
):
    """Serve a WhatsApp media file (sent or received) to an admin. Accepts the
    token in the Authorization header OR ``?token=`` (so an <img>/download link
    works — the path is in server.py's ?token allow-list)."""
    import mimetypes

    from fastapi.responses import FileResponse

    from .server import _client_ip, _resolve_token, _supplied_token

    resolved = _resolve_token(_client_ip(request), _supplied_token(request, credentials))
    if not resolved.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin required")

    from . import whatsapp_cloud

    path = whatsapp_cloud.resolve_media_file(file_id)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="file not found")
    ct = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    return FileResponse(str(path), media_type=ct, filename=path.name)
