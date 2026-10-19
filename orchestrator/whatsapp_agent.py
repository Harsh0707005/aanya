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

import sys
import threading

from . import conversations, manager, user_scope, whatsapp_cloud, whatsapp_links
from .tasks.registry import TaskStatus

_registered = False
_register_lock = threading.Lock()

# What an unlinked sender gets, exactly once (then silence until they link).
_NOT_LINKED_NOTICE = (
    "Hi — this number isn't linked to an aanya account yet. Open the aanya "
    "desktop app, go to Settings, and add this WhatsApp number to start "
    "chatting with me here."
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
        _notify_unlinked(msg.from_number)
        return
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
        convo = _ensure_conversation(uid)
        # core.run also binds this, but we set it around the whole turn so the
        # manager's start_task (which reads conversations.current_id() when it
        # dispatches) tags every background task with this WhatsApp thread —
        # that's what scopes the progress updates below to this channel.
        if convo:
            conv_token = conversations.set_current_id(convo)

        from .core import run as core_run
        from .server import headless_excluded_tools

        answer = core_run(
            msg.body,
            manager=True,
            voice=False,
            source=f"whatsapp:{uid}",
            conversation_id=convo,
            exclude_tools=headless_excluded_tools(),
        )
        answer = (answer or "").strip()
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
