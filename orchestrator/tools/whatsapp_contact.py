"""whatsapp_contact: save the name / email aanya collects from a WhatsApp user
during onboarding, to their own account.

Only meaningful in a WhatsApp turn (the current user is a WhatsApp-linked
account); harmless elsewhere. PLATFORM-classified so app-less WhatsApp users
(non-owners) can use it — it only ever writes the CALLER's own contact row.
"""

from __future__ import annotations

from .. import user_scope
from .base import Tool
from .registry import register


def _whatsapp_contact(name: str | None = None, email: str | None = None) -> str:
    name = (name or "").strip()
    email = (email or "").strip()
    if not name and not email:
        return "error: provide a name and/or an email to save."
    uid = user_scope.effective_user_id()
    try:
        from .. import whatsapp_links

        link = whatsapp_links.set_contact(uid, name=name or None, email=email or None)
        if name:
            try:
                from .. import auth_store

                auth_store.set_display_name(uid, name)
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        return f"error: could not save contact details: {type(exc).__name__}: {exc}"
    saved = []
    if name:
        saved.append(f"name '{name}'")
    if email:
        saved.append(f"email '{email}'")
    done = (link or {}).get("onboarded")
    return (
        "saved " + " and ".join(saved)
        + (". You now have their name and email — don't ask again; just help them."
           if done else ". Keep helping; ask for whatever's still missing only if it comes up naturally.")
    )


register(Tool(
    name="whatsapp_contact",
    description=(
        "Save a WhatsApp user's contact details (their name and/or email) to their "
        "account, during the first-time onboarding on WhatsApp. Call this as soon as "
        "they tell you their name or email. Only the person's OWN details, only on "
        "WhatsApp."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The person's name, if they gave it."},
            "email": {"type": "string", "description": "The person's email, if they gave it."},
        },
    },
    handler=_whatsapp_contact,
    parallel_safe=False,
))
