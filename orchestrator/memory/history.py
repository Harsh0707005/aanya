from ..providers.base import Message
from . import store

_RECENT_LIMIT = 6
_RECENT_WINDOW_MINUTES = 20
_MAX_MESSAGE_CHARS = 2000  # defensive cap so one long past answer can't bloat every future call


def _truncate(text: str) -> str:
    if len(text) <= _MAX_MESSAGE_CHARS:
        return text
    return text[:_MAX_MESSAGE_CHARS] + f"... [truncated, {len(text) - _MAX_MESSAGE_CHARS} more characters]"


def recent_turns() -> list[Message]:
    """Recent exchanges (bounded by count and recency) replayed as ordinary
    conversation turns, so a follow-up like "and what about X" naturally has
    something to attach to — even though each `aanya` invocation is a fresh
    process with no in-memory state of its own. Empty if the DB is
    unavailable or there's no recent history within the window."""
    exchanges = store.recent_exchanges(limit=_RECENT_LIMIT, within_minutes=_RECENT_WINDOW_MINUTES)
    messages: list[Message] = []
    for ex in exchanges:
        actions = ex.get("actions")
        source = ex.get("source") or ""

        if source.startswith("task:") or source.startswith("schedule:"):
            # A background worker OR a scheduled job ran this — it was NOT
            # something the user said in conversation, so replay it as a single
            # attributed assistant note (not a user/assistant pair), so aanya
            # can correctly say "that ran as a scheduled/background task" later.
            kind = "Scheduled task" if source.startswith("schedule:") else "Background task"
            title = source.split(":", 2)[2] if source.count(":") >= 2 else kind.lower()
            note = f"[{kind} '{title}' that I ran completed. Result: {_truncate(ex['response'])}]"
            if actions:
                note += f"\n[Actions it took: {_truncate(actions)}]"
            messages.append(Message(role="assistant", content=note))
            continue

        messages.append(Message(role="user", content=_truncate(ex["query"])))
        content = _truncate(ex["response"])
        # Replay not just what aanya SAID but what it actually DID that turn, so
        # a follow-up like "what did you just change?" can be answered from the
        # real tool calls instead of the model guessing about its own past.
        if actions:
            content += f"\n\n[Actions I took this turn: {_truncate(actions)}]"
        messages.append(Message(role="assistant", content=content))
    return messages
