from ..providers.base import Message
from . import store

_RECENT_LIMIT = 6
# Widened 20 -> 180. A work session runs for hours, and 20 minutes meant a
# thing worked on 45 minutes earlier had already vanished from context — which
# is how "check the server" got resolved against a DIFFERENT server set up the
# previous day, because nothing recent was left to anchor it. Still bounded by
# _RECENT_LIMIT, so a longer window cannot flood the prompt; it only means the
# last few turns survive a coffee break.
_RECENT_WINDOW_MINUTES = 180
_MAX_MESSAGE_CHARS = 2000  # defensive cap so one long past answer can't bloat every future call
# TUI threads can be long; keep the prompt bounded so opening an old chat
# doesn't dump the entire history into every model call.
_CONVERSATION_LIMIT = 40

# How a turn's real tool calls are labelled when replayed for context.
#
# This was first-person ("[Actions I took this turn: ...]"), appended to the
# ASSISTANT message — so every recent assistant turn in context ended with a
# block written in aanya's own voice. The model completed the pattern: it began
# emitting the block as ordinary prose, which meant NARRATING a tool call
# instead of making one. Observed for real (exchange #961): the answer said it
# had dispatched a background task and carried a convincing
# "[Actions I took this turn: start_task(...)]" line, while the actions table
# recorded ZERO tool calls for that turn — neighbouring turns logged 1/17/2/6,
# so nothing was broken except that the call never happened. The task never
# ran, and the block was spoken aloud and shown in the HUD.
#
# So the label is deliberately NOT something aanya could plausibly be saying:
# third-person, explicitly marked as machinery, and explicitly told not to be
# reproduced. `core` also strips it from any answer that still contains it —
# belt and braces, since this failure silently replaces real work.
ACTION_RECORD_LABEL = "tool-call record — context only, never write this yourself"


def _truncate(text: str) -> str:
    if len(text) <= _MAX_MESSAGE_CHARS:
        return text
    return text[:_MAX_MESSAGE_CHARS] + f"... [truncated, {len(text) - _MAX_MESSAGE_CHARS} more characters]"


def _exchanges_to_messages(exchanges: list[dict]) -> list[Message]:
    """Shared shaping for recent_turns / turns_for_conversation — user/assistant
    pairs, with background/scheduled work collapsed to attributed notes."""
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
                note += f"\n[{ACTION_RECORD_LABEL}: {_truncate(actions)}]"
            messages.append(Message(role="assistant", content=note))
            continue

        messages.append(Message(role="user", content=_truncate(ex["query"])))
        content = _truncate(ex["response"])
        # Replay not just what aanya SAID but what it actually DID that turn, so
        # a follow-up like "what did you just change?" can be answered from the
        # real tool calls instead of the model guessing about its own past.
        if actions:
            content += f"\n\n[{ACTION_RECORD_LABEL}: {_truncate(actions)}]"
        messages.append(Message(role="assistant", content=content))
    return messages


def recent_turns() -> list[Message]:
    """Recent exchanges (bounded by count and recency) replayed as ordinary
    conversation turns, so a follow-up like "and what about X" naturally has
    something to attach to — even though each `aanya` invocation is a fresh
    process with no in-memory state of its own. Empty if the DB is
    unavailable or there's no recent history within the window."""
    exchanges = store.recent_exchanges(limit=_RECENT_LIMIT, within_minutes=_RECENT_WINDOW_MINUTES)
    return _exchanges_to_messages(exchanges)


def turns_for_conversation(conversation_id: str) -> list[Message]:
    """Replay a single durable chat thread as Message turns.

    Same shaping as recent_turns(), but scoped to one conversation_id and
    capped at the last _CONVERSATION_LIMIT exchanges so a long TUI thread
    can't bloat the prompt. Used only when core.run(conversation_id=...) is
    set — voice / REPL / one-shot keep using recent_turns()."""
    from .. import conversations as conv

    if not conversation_id:
        return []
    exchanges = conv.conversation_exchanges(conversation_id)
    if len(exchanges) > _CONVERSATION_LIMIT:
        exchanges = exchanges[-_CONVERSATION_LIMIT:]
    return _exchanges_to_messages(exchanges)


_WORK_LOOKBACK_HOURS = 24
_WORK_LIMIT = 5


def _ago(delta) -> str:
    # Clock skew, or a timestamp written slightly ahead, must not read as a
    # negative age.
    minutes = max(0, int(delta.total_seconds() // 60))
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = hours // 24
    return f"{days} day{'s' if days != 1 else ''} ago"


def recent_work() -> str:
    """A short list of what was worked on lately, newest first.

    Exists to resolve bare references. A request like "check the server" names
    no server, and memory alone answers it badly: whichever thing has
    accumulated the most memories wins, regardless of what the user was
    actually doing. That happened — a server worked on for an hour lost to one
    set up the day before, simply because the older one had more memories
    mentioning the word "server". Recency is the missing evidence.
    """
    import datetime

    rows = store.recent_work(limit=_WORK_LIMIT, within_hours=_WORK_LOOKBACK_HOURS)
    if not rows:
        return ""
    now = datetime.datetime.now(datetime.timezone.utc)
    lines = []
    for row in rows:
        stamp = row["created_at"]
        if stamp.tzinfo is None:
            # A naive timestamp is LOCAL time (what datetime.now() returns), so
            # attach the local offset rather than treating it as UTC — that
            # subtraction is off by the whole timezone and reads as "just now".
            stamp = stamp.astimezone()
        when = _ago(now - stamp)
        source = row["source"]
        if source.startswith(("task:", "schedule:")):
            label = source.split(":", 2)[2] if source.count(":") >= 2 else source
            kind = "scheduled job" if source.startswith("schedule:") else "background task"
            lines.append(f"- {when}: {kind} \u2014 {label[:110]}")
        else:
            lines.append(f"- {when}: you asked \u2014 {(row['query'] or '')[:110]}")
    return "\n".join(lines)
