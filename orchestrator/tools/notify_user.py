"""notify_user: send a notification to the person's phone.

For the moments when they are not looking at the app and should know now: a
reminder that has come due, something you were asked to watch that changed, a
finding that matters today. The notification opens the chat it belongs to."""

from .. import conversations as conv_store
from .. import push, user_scope
from .base import Tool
from .registry import register


def _notify_user(title: str = "", body: str = "") -> str:
    title, body = (title or "").strip(), (body or "").strip()
    if not body:
        return "error: body is empty. Say what they need to know in one or two short sentences."
    if not push.configured():
        return "Notifications are not set up on this server, so nothing was sent. Tell them in your reply as usual."
    key = str(user_scope.effective_user_id())
    if not push.tokens_for(key):
        return ("No phone is registered for this person (they have not opened the phone app, or turned "
                "notifications off), so nothing was sent. Tell them in your reply as usual.")
    cid = None
    try:
        cid = conv_store.current_id()
    except Exception:
        cid = None
    sent = push.send_to_user(key, title or "aanya", body, conversation_id=cid, kind="note")
    if not sent:
        return "The notification could not be delivered just now. Tell them in your reply as usual."
    return f"Sent to their phone ({sent} device{'s' if sent != 1 else ''})."


register(Tool(
    name="notify_user",
    aliases={"message": "body", "text": "body", "content": "body"},
    description=(
        "Send a notification to the person's phone. Use it when they should know something NOW and "
        "are probably not looking at the app: a reminder they asked for has come due, something "
        "you were asked to watch has changed, or a scheduled or self-started check found something "
        "that matters today. Write it like a message from a person: a short title (a few words) and "
        "a body of one or two short sentences with the actual news, no markdown and no links. Do "
        "not use it to repeat a reply they are about to read in the chat, for routine 'nothing "
        "changed' results, or more than once for the same thing. A background task's final "
        "result is sent to their phone by itself when the task ends, so do not call this just to "
        "announce that."
    ),
    parameters={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "A few words naming it, e.g. 'Flight AI 128' or 'Reminder'."},
            "body": {"type": "string", "description": "One or two short sentences with the news itself."},
        },
        "required": ["body"],
    },
    handler=_notify_user,
))
