"""Whether the model should reason silently before it writes, decided per run.

The model aanya runs on thinks before its first word unless told not to.
Measured through the whole brain: with thinking on, the first words of an
ordinary answer came at 3-6 s; with it off, at 1.5-3 s. Thinking earns its
time on multi-step work and wastes it on "explain X" or "what's the status".

Three layers, cheapest first:

1. Fixed cases, no model. A background run (a worker, a schedule, a monitor)
   and a request the person asked to go deep on think. A request the person
   asked to keep short does not.
2. Everything else is one question to the small model: does this message need
   careful multi-step reasoning? The call carries a five-line prompt, the
   message, a reply limit of a few tokens and no thinking of its own, and it
   runs WHILE the run fetches memory and history. The run waits for it until
   one second after asking (it usually answers in 0.6 s). If it is slow or
   fails, the answer is "no": a wrong "no" costs a little care, and
   layer 3 covers that; a hung decision would cost every message.
3. `Escalation`, in the run loop: a run that started without thinking turns
   it on for the rest of the run when a tool call fails or the work runs past
   a few steps. A wrong guess costs some time, not a wrong answer.

`AANYA_THINKING` = auto (default) | on | off pins it for everything.
The decision reaches the model adapter through `providers/hints.py`.
"""
from __future__ import annotations

import os
import re
import threading
import time

ON, OFF = "on", "off"
_DECIDE_TIMEOUT_S = 2.0
_DECIDE_BY_S = 1.0        # the decision is waited for until this long after it was asked
_GRACE_S = 0.25           # ...and at least this long once the run's context is ready
_MAX_MESSAGE_CHARS = 1200
_STEPS_BEFORE_THINKING = 4

_SYSTEM = (
    "Decide how an assistant should handle the user's message. Reply with one word.\n"
    "THINK: it needs careful multi-step reasoning or planning: debugging, building or changing code, "
    "analysis with numbers, a task with several dependent steps, comparing options, anything where a "
    "wrong step is costly.\n"
    "FAST: everything else: chat, a direct question, an explanation, rewriting text, one simple lookup "
    "or action."
)


def mode() -> str:
    v = (os.environ.get("AANYA_THINKING") or "auto").strip().lower()
    return v if v in ("on", "off", "auto") else "auto"


def fixed(level: str, worker: bool) -> tuple[str, str] | None:
    """(decision, why) when no model is needed to decide, else None."""
    m = mode()
    if m in (ON, OFF):
        return m, "pinned"
    if worker:
        return ON, "background work"
    if level == "deep":
        return ON, "asked to go deep"
    if level == "quick":
        return OFF, "asked to keep it short"
    return None


def _message(query: str) -> str:
    """The person's own words: attached-file blocks and the like are dropped,
    and a long message is cut (its opening says what it asks)."""
    text = re.sub(r"\[Attached File:[^\]]*\]\s*```.*?```", " ", query or "", flags=re.S)
    return re.sub(r"\s+", " ", text).strip()[:_MAX_MESSAGE_CHARS]


def ask_small_model(query: str) -> str | None:
    """ON or OFF from the small model, None if it could not say."""
    from .config import provider_for_role
    from .providers import hints
    from .providers.base import Message

    t1 = hints.thinking.set("never")      # this call never thinks, whatever is pinned
    t2 = hints.max_output_tokens.set(6)
    try:
        res = provider_for_role("utility").complete(
            [Message(role="user", content=_message(query) or "(empty)")], system=_SYSTEM)
        word = (res.content or "").strip().upper()
    finally:
        hints.max_output_tokens.reset(t2)
        hints.thinking.reset(t1)
    # The reply is capped at a few tokens, so the word may arrive cut short
    # ("THIN"): its first letter is enough to tell the two apart.
    word = word.lstrip("*\"'` ")
    if word.startswith("T"):
        return ON
    if word.startswith("F"):
        return OFF
    return None


class Decision:
    """Started before the run fetches its context, read after. `result()`
    never waits longer than what is left of the time limit."""

    def __init__(self, query: str, level: str, worker: bool) -> None:
        self._t0 = time.monotonic()
        self._done = threading.Event()
        self.value, self.why, self.ms = OFF, "", 0.0
        known = fixed(level, worker)
        if known is not None:
            self.value, self.why = known
            self._done.set()
            return
        if "PYTEST_CURRENT_TEST" in os.environ and ask_small_model is _ORIGINAL_ASK:
            self.value, self.why = ON, "tests"          # no network from a test unless it stubs the model
            self._done.set()
            return
        threading.Thread(target=self._run, args=(query,), name="thinking-decision", daemon=True).start()

    def _run(self, query: str) -> None:
        try:
            got = ask_small_model(query)
        except Exception:  # noqa: BLE001
            got = None
        if not self._done.is_set():
            self.value, self.why = (got, "small model") if got else (OFF, "small model gave no answer")
            self.ms = (time.monotonic() - self._t0) * 1000
            self._done.set()

    def result(self) -> str:
        """Called when the run's context is ready. The decision is given until
        `_DECIDE_BY_S` after it was asked (it usually answers in 0.6 s), and
        always at least `_GRACE_S` from now. With the context fetch now often
        faster than the decision, a pure "no extra wait" rule made most
        decisions arrive late and default to not thinking, hard requests
        included; a few tenths of a second buys the right answer."""
        left = max(_GRACE_S, _DECIDE_BY_S - (time.monotonic() - self._t0))
        if not self._done.wait(max(0.0, left)):
            self.value, self.why = OFF, "small model too slow"
            self.ms = (time.monotonic() - self._t0) * 1000
            self._done.set()
        return self.value


_ORIGINAL_ASK = ask_small_model


class Escalation:
    """A run that started without thinking turns it on when it proves harder
    than it looked."""

    def __init__(self, started: str) -> None:
        self.active = started == OFF and mode() == "auto"
        self.reason = ""

    def note(self, turn: int, any_tool_failed: bool) -> bool:
        """Called after each step. True the one time thinking is switched on."""
        if not self.active:
            return False
        if any_tool_failed:
            self.reason = "a step failed"
        elif turn >= _STEPS_BEFORE_THINKING:
            self.reason = f"past {_STEPS_BEFORE_THINKING} steps"
        else:
            return False
        self.active = False
        from .providers import hints

        hints.thinking.set(ON)
        return True
