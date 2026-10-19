"""Run an inbound WhatsApp message through the normal aanya brain, AS the
linked user, and send the reply + live progress back over WhatsApp.

This is the glue between the WhatsApp transport (``whatsapp_cloud.py``, which
knows nothing about accounts or the agent loop) and the brain:

  * ``whatsapp_cloud`` parses + persists every inbound message and, for each
    new one with a body, calls the handler registered here.
  * ``handle_inbound`` resolves the sender's number to an aanya account
    (``whatsapp_links``). An unknown number gets ONE "you're not linked yet"
    reply, then silence (the user chose this). A known number spawns a worker
    thread that runs the turn as that user.
  * The turn runs through ``core.run(manager=True)`` exactly like ``/ask`` —
    same memory, integrations, scoping, and device routing. Because the thread
    binds the user first, any background task the manager dispatches carries
    that user id and runs as them (so device work lands on THEIR laptop, and a
    tool the brain can't carry without a connected device is refused with a
    plain "your laptop isn't connected" — ``headless_excluded_tools``).
  * ``core.run(manager=True)`` returns an acknowledgement promptly for heavy
    work (the real work runs in the background). That ack is sent at once;
    then a task-event listener forwards the same done/failed/slow/reviewing
    banners the desktop shows, so WhatsApp gets live updates like a real chat.

Everything here is best-effort: a store/LLM/network failure is logged and the
worker thread dies quietly — it never crashes the webhook or the server.
"""

from __future__ import annotations

import os
import re
import sys
import threading

from . import auth_store, conversations, manager, user_scope, whatsapp_cloud, whatsapp_links
from .tasks.registry import TaskStatus

_registered = False
_register_lock = threading.Lock()

# What an unlinked sender gets, exactly once, when PUBLIC mode is OFF (then
# silence until they link via the desktop app).
_NOT_LINKED_NOTICE = (
    "Hi — this number isn't linked to an aanya account yet. Open the aanya "
    "desktop app, go to Settings, and add this WhatsApp number to start "
    "chatting with me here."
)

# PUBLIC mode: let anyone chat without the app. The first message from a new
# number auto-creates an account for them and sends this welcome (which asks
# for their name + email); from the next message on, the brain runs as them.
_WELCOME = (
    "Hi! I'm aanya — your personal assistant. 🤍\n\n"
    "Before we dive in, what's your name, and an email I can reach you at?\n\n"
    "Then just tell me whatever you need — questions, research, reminders, "
    "connecting your apps, and more."
)


def public_enabled() -> bool:
    """Whether anyone (no desktop app) can chat by messaging the number. Read
    at call time from AANYA_WHATSAPP_PUBLIC (1/true/yes/on); default OFF so the
    behaviour is explicit per deployment."""
    return (os.environ.get("AANYA_WHATSAPP_PUBLIC") or "").strip().lower() in {"1", "true", "yes", "on"}


def _synthetic_email(phone: str) -> str:
    """A stable, non-routable login id for an app-less WhatsApp account. The
    person's REAL email is stored separately as contact info (never as the
    login identity — that would let one person claim another's account)."""
    return f"wa.{whatsapp_links.normalize(phone)}@whatsapp.aanya"


def link_guest_by_email(guest_uid, email: str) -> tuple[str, str]:
    """If ``email`` (given by an app-less WhatsApp guest) matches an existing
    account, unify this WhatsApp number with it. Returns (status, detail):
      - ("linked", <account name>)  — merged into the existing account
      - ("blocked", <reason>)       — refused (owner/admin: takeover guard)
      - ("none", "")                — no existing account / not a guest / no-op

    SAFETY: a chat-typed email must never grant another account. We hard-refuse
    linking into an owner or admin account (the catastrophic case); regular
    accounts link per the product's naive-linking choice.
    """
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return ("none", "")
    link = whatsapp_links.get_link(guest_uid) or {}
    if link.get("origin") != "whatsapp":
        return ("none", "")  # already a real/app account — nothing to unify
    try:
        target = auth_store.find_user_by_email(email)
    except Exception:  # noqa: BLE001
        target = None
    if not target:
        return ("none", "")
    tid = target.get("id")
    if tid is None or str(tid) == str(guest_uid):
        return ("none", "")
    if target.get("is_admin") or user_scope.is_owner(tid):
        print(f"[whatsapp_agent] refused auto-link into protected account for {email}",
              file=sys.stderr, flush=True)
        return ("blocked", "that account is protected")
    whatsapp_links.link_to_account(guest_uid, tid)
    try:
        from . import account_merge

        account_merge.merge_data(guest_uid, tid)
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_agent] merge_data failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
    return ("linked", target.get("display_name") or email)


def _onboarding_context(link: dict) -> str:
    missing = []
    if not link.get("contact_name"):
        missing.append("their name")
    if not link.get("contact_email"):
        missing.append("their email")
    missing_str = " and ".join(missing) if missing else "nothing"
    return (
        "This person is new to aanya and reached you on WhatsApp; you've already welcomed "
        f"them and asked for their details. You still don't have {missing_str}. If their "
        "message contains it, save it right away by calling whatsapp_contact(name=..., "
        "email=...). If it's still missing, ask warmly — once, conversationally, not as a "
        "form — while you go ahead and help; never hold up their actual request to collect "
        f"it. Known so far: name={link.get('contact_name') or 'unknown'}, "
        f"email={link.get('contact_email') or 'unknown'}."
    )


def register() -> None:
    """Wire the WhatsApp message handler + task-progress forwarder into the
    brain. Idempotent and safe to call even when WhatsApp isn't configured
    (the handler just never fires, since no webhook arrives)."""
    global _registered
    with _register_lock:
        if _registered:
            return
        whatsapp_cloud.set_message_handler(handle_inbound)
        try:
            from .tasks import runner

            runner.add_event_listener(_on_task_event)
        except Exception as exc:  # noqa: BLE001
            print(f"[whatsapp_agent] could not add task listener: {exc}",
                  file=sys.stderr, flush=True)
        _registered = True


# ---------------------------------------------------------------------------
# Inbound → the agent loop
# ---------------------------------------------------------------------------

def handle_inbound(msg: "whatsapp_cloud.InboundMessage") -> None:
    """Route one new inbound WhatsApp text message. Non-blocking: the real work
    runs in a daemon thread so the webhook returns to Meta immediately."""
    uid = whatsapp_links.user_for_number(msg.from_number)
    if uid is None:
        if not public_enabled():
            # Invite-only: only desktop-app-linked numbers get through.
            _notify_unlinked(msg.from_number)
            return
        # Public mode: auto-provision an app-less account for this number.
        uid, _is_new = whatsapp_links.provision(msg.from_number)
        try:
            auth_store.provision_user(uid, _synthetic_email(msg.from_number))
        except Exception as exc:  # noqa: BLE001 — account row is best-effort
            print(f"[whatsapp_agent] provision_user failed: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
    t = threading.Thread(
        target=_run_turn,
        args=(uid, msg),
        name=f"wa-turn-{str(uid)[:8]}",
        daemon=True,
    )
    t.start()


def _notify_unlinked(from_number: str) -> None:
    """One-time 'not linked' reply to a number we don't recognise, then never
    again (so a stranger is never messaged in a loop)."""
    try:
        if whatsapp_links.was_notified(from_number):
            return
        whatsapp_links.mark_notified(from_number)
        _send(from_number, _NOT_LINKED_NOTICE)
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_agent] unlinked-notice failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


def _run_turn(uid, msg: "whatsapp_cloud.InboundMessage") -> None:
    token = user_scope.set_current_user_id(uid)
    conv_token = None
    answer = ""
    try:
        link = whatsapp_links.get_link(uid) or {}
        origin = link.get("origin", "app")
        # A public (app-less) user's very first contact: welcome + ask for their
        # name/email, and stop — the brain takes over from their next message.
        if origin == "whatsapp" and not link.get("welcomed"):
            _send(msg.from_number, _WELCOME, in_reply_to=msg.wa_message_id)
            whatsapp_links.mark_welcomed(uid)
            return
        onboarding = (
            _onboarding_context(link)
            if origin == "whatsapp" and not link.get("onboarded")
            else None
        )
        convo = _ensure_conversation(uid)
        # core.run also binds this, but we set it around the whole turn so the
        # manager's start_task (which reads conversations.current_id() when it
        # dispatches) tags every background task with this WhatsApp thread —
        # that's what scopes the progress updates below to this channel.
        if convo:
            conv_token = conversations.set_current_id(convo)

        from .core import run as core_run
        from .server import headless_excluded_tools

        connect_links: list[str] = []
        answer = core_run(
            msg.body,
            manager=True,
            voice=False,
            source=f"whatsapp:{uid}",
            conversation_id=convo,
            exclude_tools=headless_excluded_tools(),
            extra_context=onboarding,
            on_tool_result=lambda tool, result: _collect_connect_links(result, connect_links),
        )
        answer = (answer or "").strip()
        answer = _ensure_connect_link(answer, connect_links)
        try:
            from . import public_surface

            if public_surface.should_scrub():
                answer = public_surface.scrub_answer(answer)
        except Exception:  # noqa: BLE001
            pass
        if not answer:
            answer = "(no reply)"
        _send(msg.from_number, answer, in_reply_to=msg.wa_message_id)
    except Exception as exc:  # noqa: BLE001 — never crash the worker thread
        err = f"{type(exc).__name__}: {exc}"
        print(f"[whatsapp_agent] turn failed: {err}", file=sys.stderr, flush=True)
        try:
            _send(
                msg.from_number,
                "Sorry — something went wrong handling that. Please try again.",
                in_reply_to=msg.wa_message_id,
                error=err,
                body_for_log=answer or msg.body,
            )
        except Exception:  # noqa: BLE001
            pass
    finally:
        if conv_token is not None:
            conversations.reset_current_id(conv_token)
        user_scope.reset_current_user_id(token)


# A connect/sign-in link must reach the user EXACTLY as the connector returned
# it. The model (under the "don't reveal brand names" rule) has been seen
# rewriting the domain — e.g. composio.dev → "the app connection.dev" — which
# breaks the link. We capture the real link from the tool result and, if the
# model's reply doesn't contain it verbatim, re-append the correct one.
_CONNECT_URL_RE = re.compile(r"https?://[^\s\"'<>)]+")


def _collect_connect_links(result: str, into: list[str]) -> None:
    try:
        for url in _CONNECT_URL_RE.findall(result or ""):
            low = url.lower()
            if ("composio" in low or "/link/lk" in low) and url not in into:
                into.append(url)
    except Exception:  # noqa: BLE001
        pass


def _ensure_connect_link(answer: str, links: list[str]) -> str:
    """Guarantee every connect link reaches the user EXACTLY as the connector
    returned it. The model has been seen rewriting the domain to hide a brand
    (composio.dev -> "the app connection.dev"), which breaks the link. Each
    real link has a unique token (…/lk_XXXX); wherever that token appears in a
    mangled URL, replace the whole URL span with the real one. If a link was
    omitted entirely, append it. Deterministic — no reliance on the model."""
    if not links:
        return answer
    for real in links:
        if not real:
            continue
        token = real.rstrip("/").rsplit("/", 1)[-1]  # e.g. lk_vqTy0YzzPGTo
        if not token:
            continue
        if token not in answer:
            answer = (answer.rstrip() + "\n\n" + real).strip()  # omitted → append
            continue
        if real in answer and _is_clean(answer, real):
            continue  # already correct (and no mangled copy to fix — checked below)
        # Protect any already-correct copies, repair every mangled occurrence,
        # then restore. A guard prevents any pathological loop.
        placeholder = "\x00AANYA_LINK\x00"
        protected = answer.replace(real, placeholder)
        guard = 0
        while token in protected and guard < 20:
            guard += 1
            idx = protected.find(token)
            start = max(protected.rfind("https://", 0, idx), protected.rfind("http://", 0, idx))
            if start == -1:
                break  # token not part of a URL — leave it alone
            protected = protected[:start] + placeholder + protected[idx + len(token):]
        answer = protected.replace(placeholder, real)
    return answer


def _is_clean(answer: str, real: str) -> bool:
    """True if `real` appears and there's no OTHER (mangled) copy of its token."""
    token = real.rstrip("/").rsplit("/", 1)[-1]
    return answer.count(token) == answer.count(real)


def _ensure_conversation(uid) -> str | None:
    """A stable conversation thread per WhatsApp account, so context carries
    across messages and across restarts. Created once (bound as ``uid``) and
    remembered on the link row."""
    link = whatsapp_links.get_link(uid)
    if link and link.get("conversation_id"):
        return link["conversation_id"]
    try:
        cid = conversations.create_conversation("WhatsApp", source="whatsapp")
    except Exception:  # noqa: BLE001
        cid = None
    if cid:
        whatsapp_links.set_conversation_id(uid, cid)
    return cid


# ---------------------------------------------------------------------------
# Background-task progress → WhatsApp (ack is already sent by _run_turn)
# ---------------------------------------------------------------------------

_TERMINAL = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED}


def _on_task_event(kind: str, task, detail: str = "") -> None:
    """Forward a background task's lifecycle banner to the WhatsApp user who
    started it — but ONLY for tasks born from a WhatsApp turn (matched by the
    per-user WhatsApp conversation thread), so desktop/voice tasks never ping
    WhatsApp. Best-effort; a failure here never affects the task."""
    try:
        uid = getattr(task, "user_id", None)
        convo = getattr(task, "conversation_id", None)
        if uid is None or not convo:
            return
        link = whatsapp_links.get_link(uid)
        if not link or link.get("conversation_id") != convo:
            return
        # Drop a stale "still working" that raced a task already finishing.
        if kind == "slow" and getattr(task, "status", None) in _TERMINAL:
            return
        text = manager.format_announcement(kind, task, detail)
        if not text:
            return
        _send(link["phone"], text)
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp_agent] task-event forward failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Send helper
# ---------------------------------------------------------------------------

def _send(
    to_number: str,
    text: str,
    *,
    in_reply_to: str | None = None,
    error: str | None = None,
    body_for_log: str | None = None,
) -> None:
    """Send a WhatsApp text and record it. ``error`` logs a failed send attempt
    instead."""
    if error is not None:
        whatsapp_cloud.store_outbound(
            to_number=to_number, body=body_for_log or text,
            error=error, in_reply_to=in_reply_to,
        )
        return
    try:
        resp = whatsapp_cloud.send_text(to_number, text)
        out_id = None
        msgs = resp.get("messages") if isinstance(resp, dict) else None
        if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
            out_id = msgs[0].get("id")
        whatsapp_cloud.store_outbound(
            to_number=to_number, body=text,
            wa_message_id=str(out_id) if out_id else None,
            raw=resp if isinstance(resp, dict) else None,
            in_reply_to=in_reply_to,
        )
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        print(f"[whatsapp_agent] send failed to {to_number}: {err}",
              file=sys.stderr, flush=True)
        whatsapp_cloud.store_outbound(
            to_number=to_number, body=text, error=err, in_reply_to=in_reply_to,
        )
