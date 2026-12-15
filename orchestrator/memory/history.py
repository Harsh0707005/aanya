from ..providers.base import Message
import re
from . import store

_RECENT_LIMIT = 6
# Widened 20 -> 180. A work session runs for hours, and 20 minutes meant a
# thing worked on 45 minutes earlier had already vanished from context — which
# is how "check the server" got resolved against a DIFFERENT server set up the
# previous day, because nothing recent was left to anchor it. Still bounded by
# _RECENT_LIMIT, so a longer window cannot flood the prompt; it only means the
# last few turns survive a coffee break.
_RECENT_WINDOW_MINUTES = 180
# Chat threads can be long; keep the prompt bounded so opening an old chat
# doesn't dump the entire history into every model call.
_CONVERSATION_LIMIT = 40

# ---- Cache-stable replay windows ---------------------------------------------
# A "newest N" window slides by one exchange on EVERY run, so the first replayed
# message changes each time and the provider's prompt cache breaks right after
# the system prompt and tools (measured: 60.7k of 65.1k tokens cached across
# runs instead of ~65k). Instead the window is ANCHORED: it starts at a fixed
# exchange and only grows at the end (append-only, cache-friendly) until it
# exceeds a high-water mark, then it is trimmed back to the normal size and
# re-anchored — so the prefix breaks once every few runs, not every run.
# Anchors are in-process state (the long-lived server / voice / desktop
# processes are where this matters); a one-shot CLI call behaves as before.
_ANCHORS: dict[str, int] = {}
_HIGH_WATER_FACTOR = 2


def _stable_window(key: str, exchanges: list[dict], keep: int) -> list[dict]:
    """`exchanges` oldest→newest, each with an `id`; returns the slice to
    replay. Without ids (hermetic callers), falls back to the plain tail."""
    if not exchanges or any(e.get("id") is None for e in exchanges):
        return exchanges[-keep:] if keep else exchanges
    high_water = keep * _HIGH_WATER_FACTOR
    # Anchors are per user: one shared "recent" slot made concurrent users
    # re-anchor each other's window on every request (the replay stayed
    # correctly scoped, but the cache-stable prefix never held).
    from .. import user_scope

    key = f"{user_scope.effective_user_id()}:{key}"
    if len(_ANCHORS) > 2048:
        _ANCHORS.clear()
    anchor = _ANCHORS.get(key)
    if anchor is not None:
        window = [e for e in exchanges if e["id"] >= anchor]
        # Only trust the anchor while the exchange it points at is still
        # inside what was fetched; otherwise the fetch itself moved on.
        if window and window[0]["id"] == anchor and len(window) <= high_water:
            return window
    window = exchanges[-keep:]
    _ANCHORS[key] = window[0]["id"]
    return window


def reset_windows() -> None:
    """Drop every replay anchor (tests)."""
    _ANCHORS.clear()


def _exchanges_to_messages(exchanges: list[dict]) -> list[Message]:
    """Shared shaping for recent_turns / turns_for_conversation — user/assistant
    pairs, with background/scheduled work collapsed to attributed notes.

    Every message is replayed whole. An earlier 2,000-character cut meant
    aanya could not see the end of her own long replies: she marked a
    person's answers against quiz questions that had been cut off her copy.
    The number of turns replayed is what bounds the prompt, not their length."""
    messages: list[Message] = []
    for ex in exchanges:
        actions = ex.get("actions")
        source = ex.get("source") or ""

        if source == "aanya:initiative":
            # A note she sent on her own (orchestrator/initiative.py): there is
            # no user turn behind it, so it replays as her message alone.
            messages.append(Message(role="assistant", content=(
                "[I sent this to them on my own initiative, without being asked]\n" + (ex["response"] or ""))))
            continue
        if source.startswith("initiative:"):
            continue   # her own background look-up; what she told them is the note above
        if source.startswith(("task:", "schedule:", "watcher:")):
            # A background worker, a scheduled job, or a fired watcher ran
            # this — it was NOT something the user said in conversation, so
            # replay it as a single attributed assistant note (not a user/
            # assistant pair), so aanya can correctly say "that ran as a
            # scheduled/background/watcher-triggered task" later.
            if source.startswith("schedule:"):
                kind = "Scheduled task"
            elif source.startswith("watcher:"):
                kind = "Watcher-triggered task"
            else:
                kind = "Background task"
            title = source.split(":", 2)[2] if source.count(":") >= 2 else kind.lower()
            note = f"[{kind} '{title}' that I ran completed. Result: {ex['response']}]"
            messages.append(Message(role="assistant", content=note))
            if actions:
                messages.append(_record(actions, "that task"))
            continue

        messages.append(Message(role="user", content=ex["query"]))
        content = strip_action_footer(ex["response"])
        # Replay not just what aanya SAID but what it actually DID that turn, so
        # a follow-up like "what did you just change?" can be answered from the
        # real tool calls instead of the model guessing about its own past.
        messages.append(Message(role="assistant", content=content))
        if actions:
            messages.append(_record(actions, "the turn above"))
    return messages


def _record(actions: str, of: str) -> Message:
    """What really ran, told to her by the system rather than in her own voice.
    It used to end her replayed reply as "[Actions I took this turn: ...]", and
    she learned to write that line INSTEAD of making the call: the person read
    "checking now, back in a moment" and nothing had been started."""
    return Message(role="user", content=f"[System log of {of}, not a message from the person. Tools that really ran: {actions}]")


_FOOTER_RE = re.compile(r"\n*\[(?:Actions (?:I took(?: this turn)?|it took)|System log of [^\]:]{0,60}|Tools that really ran)\b.*\Z", re.S)


def strip_action_footer(text: str) -> str:
    """Remove a replay-style "[Actions I took this turn: ...]" footer. That
    footer is written by the system from real tool calls; the model must never
    author one (it copied the format and claimed actions it never ran)."""
    return _FOOTER_RE.sub("", text or "").rstrip()


# For text a person reads. Unlike strip_action_footer (which trusts that the
# footer is the end of a reply), this removes only the note itself, wherever it
# sits, and keeps anything written after it: the note runs to the end of its
# paragraph. Replies saved before the model was stopped from copying the note
# still contain it.
_NOTE_RE = re.compile(r"\n*\[Actions (?:I took(?: this turn)?|it took):.*?(?=\n[ \t]*\n|\Z)", re.S)


def hide_action_notes(text: str) -> str:
    if not text or "[Actions " not in text:
        return text or ""
    return _NOTE_RE.sub("", text).strip()


def recent_turns() -> list[Message]:
    """Recent exchanges (bounded by count and recency) replayed as ordinary
    conversation turns, so a follow-up like "and what about X" naturally has
    something to attach to — even though each `aanya` invocation is a fresh
    process with no in-memory state of its own. Empty if the DB is
    unavailable or there's no recent history within the window."""
    exchanges = store.recent_exchanges(
        limit=_RECENT_LIMIT * _HIGH_WATER_FACTOR, within_minutes=_RECENT_WINDOW_MINUTES
    )
    return _exchanges_to_messages(_stable_window("recent", exchanges, _RECENT_LIMIT))


def turns_for_conversation(conversation_id: str) -> list[Message]:
    """Replay a single durable chat thread as Message turns.

    Same shaping as recent_turns(), but scoped to one conversation_id and
    capped at the last _CONVERSATION_LIMIT exchanges so a long chat thread
    can't bloat the prompt. Used only when core.run(conversation_id=...) is
    set — voice / REPL / one-shot keep using recent_turns()."""
    from .. import conversations as conv

    if not conversation_id:
        return []
    exchanges = conv.conversation_exchanges(conversation_id)
    return _exchanges_to_messages(
        _stable_window(f"conv:{conversation_id}", exchanges, _CONVERSATION_LIMIT)
    )


def user_messages_since(conversation_id: str | None, since: float = 0.0, limit: int = 10) -> list[str]:
    """What the person themselves said in a conversation after `since`
    (epoch seconds), oldest first, newest `limit` kept. Background-task and
    schedule rows are left out: those are aanya's own work, not the person.
    Used to carry standing instructions given mid-work ("I'm away, decide
    yourself", "delete that server") to workers, reviewers and the supervisor."""
    if not conversation_id:
        return []
    from .. import conversations as conv

    out = []
    for ex in conv.conversation_exchanges(conversation_id):
        src = str(ex.get("source") or "")
        if src.split(":", 1)[0] in ("task", "schedule", "watcher", "ephemeral", "initiative", "aanya"):
            continue
        created = ex.get("created_at")
        try:
            ts = created.timestamp() if created is not None else 0.0
        except Exception:
            ts = 0.0
        if ts <= since:
            continue
        q = (ex.get("query") or "").strip()
        if q:
            out.append(q)
    return out[-limit:]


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
        if source.startswith(("initiative:", "aanya:")):
            continue   # her own unasked look-ups are not "what they were working on"
        if source.startswith(("task:", "schedule:", "watcher:")):
            label = source.split(":", 2)[2] if source.count(":") >= 2 else source
            if source.startswith("schedule:"):
                kind = "scheduled job"
            elif source.startswith("watcher:"):
                kind = "watcher-triggered task"
            else:
                kind = "background task"
            lines.append(f"- {when}: {kind} \u2014 {label[:110]}")
        else:
            lines.append(f"- {when}: you asked \u2014 {(row['query'] or '')[:110]}")
    return "\n".join(lines)
