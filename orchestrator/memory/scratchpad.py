"""Per-task working memory — a scratchpad the agent keeps for the duration of a
single task/run, separate from long-term memory.

Why it exists: a long worker grinding through many tool turns (fixing a
scraper, multi-source research) accumulates verbose tool output that buries the
few things it actually needs to hold onto — which approaches it already tried
and why they failed, a value it derived early and needs later, the plan it's
working. Rather than hope those stay salient in a growing message history, the
agent jots them as short notes; every task_note call returns the whole pad, so
the latest notes are always in recent context. (They used to be re-rendered
into the system prompt each turn — that rewrote the cached prompt prefix on
every note, so it was moved out; see core.run's prompt-layout comment.) It's deliberately ephemeral: scoped to one run, wiped when the run ends —
durable facts belong in long-term memory (the `remember` tool), not here.

In-process only (a dict keyed by run), and thread-scoped via a ContextVar so a
tool call knows which run's pad to write to — background workers each run in
their own thread with their own current key.
"""

import contextvars

# run key -> ordered list of note strings. In-memory; never persisted.
_PADS: dict[str, list[str]] = {}

# The scratchpad key for the run executing in THIS thread, so the task_note
# tool can append without being handed the key explicitly.
_current_key: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "scratchpad_current_key", default=None
)


def set_current(key: str | None) -> None:
    _current_key.set(key)


def add_note(note: str) -> bool:
    """Append a working note to the current run's scratchpad. Returns False if
    there's no active run (nothing to attach it to) or the note is empty."""
    key = _current_key.get()
    note = (note or "").strip()
    if key is None or not note:
        return False
    _PADS.setdefault(key, []).append(note)
    return True


def notes(key: str | None = None) -> list[str]:
    if key is None:
        key = _current_key.get()
    if key is None:
        return []
    return list(_PADS.get(key, []))


def render(key: str | None = None) -> str:
    """The scratchpad as a compact block for the prompt, or '' if empty."""
    ns = notes(key)
    if not ns:
        return ""
    return "\n".join(f"- {n}" for n in ns)


def clear(key: str) -> None:
    _PADS.pop(key, None)
