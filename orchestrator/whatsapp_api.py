"""Authenticated endpoints for a user to link their WhatsApp number to their
aanya account from the desktop app (naive, no OTP — see the project brief).

Included by ``server.py`` behind the same bearer-auth dependency as the chat API
router, so the caller is already resolved and bound into ``user_scope`` by the
server's auth middleware. A number is linked to whoever is signed in.

    GET    /whatsapp/link   -> {configured, linked, phone, created_at}
    POST   /whatsapp/link   {phone}  -> {linked, phone, created_at}
    DELETE /whatsapp/link   -> {linked: false}
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from . import user_scope, whatsapp_cloud, whatsapp_links

router = APIRouter()


class LinkRequest(BaseModel):
    phone: str = ""


def _current_user():
    return user_scope.effective_user_id()


def _link_out(link: dict | None) -> dict:
    return {
        "configured": whatsapp_cloud.is_configured(),
        "linked": bool(link),
        "phone": (link or {}).get("phone"),
        "created_at": (link or {}).get("created_at"),
    }


@router.get("/whatsapp/link")
def get_whatsapp_link() -> dict:
    return _link_out(whatsapp_links.get_link(_current_user()))


@router.post("/whatsapp/link")
def set_whatsapp_link(payload: LinkRequest) -> dict:
    phone = (payload.phone or "").strip()
    if not phone:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="phone is required")
    try:
        link = whatsapp_links.link_number(_current_user(), phone)
    except whatsapp_links.NumberTakenError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    except ConnectionError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=str(exc)) from None
    return _link_out(link)


@router.delete("/whatsapp/link")
def delete_whatsapp_link() -> dict:
    whatsapp_links.unlink_user(_current_user())
    return _link_out(None)
