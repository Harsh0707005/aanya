"""Per-run hints a provider adapter may read — things the core knows about
the run (how much thinking the request deserves) that the fixed
``ModelProvider.complete(messages, tools, system)`` signature does not carry.

A ContextVar, so a hint set in core.run reaches the adapter on that thread
and in the tool pool threads it spawns (they copy the context), and never
leaks into another run.

The only hint today is ``reasoning_effort``. Measured on gpt-5 with the real
~41k-token prompt: the API default spent 790-1,380 output tokens thinking and
took 12-19 s for ordinary turns; ``low`` halved that (7-9 s) and still chose
a tool where one was needed; ``minimal`` was faster again but guessed the
time in Tokyo instead of checking, so it is not used. A person waiting on a
reply gets ``low``; a deep request, a background worker, the reviewer and the
supervisor keep the API default. ``OPENAI_REASONING_EFFORT`` in the
environment overrides the hint everywhere.
"""

from __future__ import annotations

import contextvars

reasoning_effort: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "aanya_reasoning_effort", default=None
)


def set_reasoning_effort(value: str | None) -> contextvars.Token:
    return reasoning_effort.set(value)


def reset_reasoning_effort(token: contextvars.Token) -> None:
    try:
        reasoning_effort.reset(token)
    except ValueError:
        reasoning_effort.set(None)


# Seconds a single provider request may take before it is abandoned. None = the
# SDK default (minutes). Short calls that are normally a few seconds (looking at
# an image) set this so one stalled request is retried instead of holding up a
# whole task.
request_timeout: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "aanya_request_timeout", default=None
)


def effort_for_run(level: str, worker: bool) -> str | None:
    """The reasoning effort a run should ask for: 'low' for a quick or
    standard turn someone is waiting on; None (the API default) for a deep
    request or any background run."""
    if worker or level == "deep":
        return None
    return "low"


# ── Thinking, and a cap on the reply ────────────────────────────────────────
# ``thinking``: "off" asks a model that reasons silently before it writes to
# skip that and start writing; "on"/None leaves the API default. Decided per
# run by orchestrator/thinking.py. ``max_output_tokens`` caps one call's reply
# (the one-word decision call uses it). An adapter that has no such switch
# ignores them.
thinking: contextvars.ContextVar[str | None] = contextvars.ContextVar("aanya_thinking", default=None)
max_output_tokens: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "aanya_max_output_tokens", default=None
)


# ── Reply text as it is written ─────────────────────────────────────────────
# When a caller wants to show the reply while the model is still writing it,
# core.run puts a sink here for the length of the run. An adapter that can
# stream then asks the API for a stream, hands each piece of text to
# ``sink.write`` as it arrives, and still returns the same whole Response it
# always did. No sink (every background run, every test) means the plain
# non-streaming call, unchanged.

class TextSink:
    """What an adapter writes reply text into. ``begin`` marks the start of a
    model call (earlier text from this run was a step, not the answer)."""

    def __init__(self, on_event) -> None:
        self._on_event = on_event

    def begin(self) -> None:
        self._emit({"type": "reply_start"})

    def write(self, text: str) -> None:
        if text:
            self._emit({"type": "reply_delta", "text": text})

    def preparing(self, filename: str) -> None:
        """She has begun writing a file into a tool call. That can take half a
        minute with no reply text to show, so the apps say what is being made."""
        self._emit({"type": "preparing", "text": f"Writing {filename}"})

    def _emit(self, event: dict) -> None:
        try:
            self._on_event(event)
        except Exception:  # noqa: BLE001 - showing text early must never break a call
            pass


# Two variables on purpose. ``run_sink`` is the run's sink, set by core.run for
# the whole run. ``text_sink`` is what an adapter reads, and core sets it only
# around the run's OWN model call: a tool that calls a model itself during the
# run (looking at a picture, a second opinion, a review) must not have its
# output shown as the reply.
run_sink: contextvars.ContextVar["TextSink | None"] = contextvars.ContextVar(
    "aanya_run_sink", default=None
)
text_sink: contextvars.ContextVar["TextSink | None"] = contextvars.ContextVar(
    "aanya_text_sink", default=None
)


def current_sink() -> "TextSink | None":
    try:
        return text_sink.get()
    except Exception:  # noqa: BLE001
        return None
