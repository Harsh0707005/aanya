"""The reviewer sub-agent + the developer-style adjudication loop.

review(): an independent, unbiased pass over ANY completed task's result (a
fresh provider call with only the reviewer prompt — no aanya persona, memory,
or tools) to catch hallucinations, failures, and — the point of running it on
every task — a success claimed without the real effect being verified. Uses
the cheap model (like the spoken-summary pass) so one call per task stays
cheap. Returns (verdict, severity, note).

adjudicate(): when the reviewer raises a SEVERE concern, this hands the result
back to aanya — like a developer responding to a code review — to decide
whether the concern is valid and FIX the result, or push back if the reviewer
is wrong. It's a full worker pass (has tools) so it can actually re-verify/redo
the real state the cheap text-only reviewer couldn't check itself.

record_outcome_lesson(): on a flagged outcome, store a durable feedback memory
so the mistake compounds into future behaviour, the way a failed tool call
already writes a tool lesson.

All are best-effort: any failure degrades gracefully and never blocks a task.
"""

import re
import sys
from pathlib import Path

_REVIEWER_PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "reviewer.md"
_MAX_CHARS = 6000  # cap what we feed the reviewer so a huge result stays cheap

# Severities that are "severe" enough to hand back to aanya to adjudicate.
SEVERE = {"major", "critical"}
_SEVERITY_RE = re.compile(r"\[\s*(minor|major|critical)\s*\]", re.IGNORECASE)


def _clip(text: str) -> str:
    text = text or ""
    return text if len(text) <= _MAX_CHARS else text[:_MAX_CHARS] + "\n...[truncated]"


def _cheap_provider():
    """The cheap 'utility' model (config.provider_for_role), so running the
    reviewer on every task is affordable. Falls back to the default provider."""
    try:
        from ..config import provider_for_role

        return provider_for_role("utility")
    except Exception:
        from ..config import load_provider

        return load_provider()


def review(request: str, result: str) -> tuple[str, str, str]:
    """Return (verdict, severity, note): verdict is 'ok' or 'concerns';
    severity is '', 'minor', 'major', or 'critical'; note is a short reason.

    Real incident: this calls the provider DIRECTLY, not through core.run() —
    so it was invisible to busy_marker (the reload-defer signal), even though
    it's genuine in-flight work on a task that isn't finished yet. A restart
    landed exactly here (right as "reviewing" started, after core.run() had
    already returned and released busy_marker), killing the task mid-review.
    Wrapped in busy_marker.busy() so the reloader can see this as busy too."""
    try:
        from .. import busy_marker
        from ..providers.base import Message

        system = _REVIEWER_PROMPT_PATH.read_text().strip()
        content = (
            f"REQUEST GIVEN TO THE WORKER:\n{_clip(request)}\n\n"
            f"RESULT THE WORKER PRODUCED:\n{_clip(result)}\n\nReview it."
        )
        from ..providers import hints as _hints

        _think = _hints.thinking.set("never")   # a short verdict: the silent thinking phase only adds seconds
        try:
            with busy_marker.busy():
                response = _cheap_provider().complete([Message(role="user", content=content)], system=system)
        finally:
            _hints.thinking.reset(_think)
        text = (response.content or "").strip()
        if not text.upper().startswith("CONCERNS"):
            return "ok", "", ""
        match = _SEVERITY_RE.search(text)
        severity = match.group(1).lower() if match else "major"  # unlabeled concern -> treat as major
        note = text.split(":", 1)[1].strip() if ":" in text else text
        return "concerns", severity, note
    except Exception as exc:
        print(f"[review] warning: review pass failed: {exc}", file=sys.stderr)
        return "ok", "", ""


def _keep_report(answer: str, result: str) -> str:
    """The recheck is asked for the full final answer, but often replies only
    about the concern. A reply much shorter than the original is that note:
    show it, then the original result, so the work isn't lost."""
    answer = (answer or "").strip()
    if not answer or answer == "(cancelled)":
        return result
    original = (result or "").strip()
    if original and len(answer) < 0.5 * len(original):
        return f"{answer}\n\n---\n\n{original}"
    return answer


_FINAL_MARKER = re.compile(r"\**\s*final answer\s*:?\s*\**\s*:?[ \t]*\n?", re.I)


def final_answer_for_user(text: str) -> str:
    """Keep only what follows the last FINAL ANSWER: marker (the part written to
    the person); a reply without the marker is returned as is."""
    if not text:
        return text
    hits = list(_FINAL_MARKER.finditer(text))
    if not hits:
        return text
    tail = text[hits[-1].end():].strip()
    return tail or text


def adjudicate(
    request: str,
    result: str,
    concern: str,
    source: str | None = None,
    conversation_id: str | None = None,
) -> str:
    """Hand a severely-flagged result back to aanya to resolve, developer-vs-
    reviewer style. Returns the final result (corrected, or the original
    defended with a brief justification). Falls back to the original result on
    any failure."""
    try:
        from ..core import run as core_run
        from .runner import MANAGER_ONLY_TOOLS

        prompt = (
            "You completed a task and an independent reviewer flagged a concern with your result. "
            "Respond the way a good developer responds to a code review: take it seriously, but judge "
            "it on the merits — neither defensively dismissing it nor blindly accepting it.\n\n"
            f"THE TASK:\n{_clip(request)}\n\n"
            f"YOUR RESULT:\n{_clip(result)}\n\n"
            f'THE REVIEWER\'S CONCERN:\n"{concern}"\n\n'
            "Decide: is the concern valid? Treat YOUR RESULT above as already-established work — "
            "do NOT redo the whole investigation from scratch or re-run every tool call you already "
            "made to get here. If the concern is valid, do the MINIMUM additional work needed to "
            "address that SPECIFIC issue (e.g. re-check just the one fact in question, or fetch just "
            "the one piece of evidence the reviewer says is missing), then produce a corrected result. "
            "If the reviewer is WRONG, keep your result and briefly say why the concern doesn't apply — "
            "that case needs no extra tool calls at all.\n\n"
            "FORMAT OF YOUR REPLY: the person who asked for this task will read your reply AS the task's "
            "result, in their chat, and they never see the reviewer or this exchange. So end your reply with a "
            "line that says exactly FINAL ANSWER: and, after it, the complete report for the person — written to "
            "THEM (what was done, where it is, any real caveat), never to the reviewer: no 'fair catch', no "
            "'the reviewer is right', no 'my last message was wrong'. Anything before that line is discarded."
        )
        run_kwargs = {
            "voice": True,
            "source": source,
            "exclude_tools": MANAGER_ONLY_TOOLS,
        }
        if conversation_id is not None:
            run_kwargs["conversation_id"] = conversation_id
        answer = core_run(
            prompt,
            **run_kwargs,
        )
        answer = final_answer_for_user(answer)
        return _keep_report(answer, result)
    except Exception as exc:
        print(f"[review] warning: adjudication failed: {exc}", file=sys.stderr)
        return result


def record_outcome_lesson(request: str, note: str) -> None:
    """Store a durable feedback memory from a flagged task outcome, so the same
    mistake compounds into future behaviour the way a failed tool call writes a
    tool lesson. Deduped by the memory store (a repeat of the same lesson is a
    no-op), best-effort, and never blocks the task. Only called on a real
    concern, which is the minority of tasks, so it stays cheap."""
    note = (note or "").strip()
    if not note:
        return
    try:
        from ..memory import consolidate, store

        ask = " ".join((request or "").split())[:160]
        content = (
            f"On a task to “{ask}” a review flagged: {note}. "
            "When a task's job is to achieve or change something, verify the real "
            "effect before reporting success."
        )
        consolidate._store_fact(
            None,  # nearest-memories dedup via the vector index
            {"type": "feedback", "content": content, "confidence": 0.9},
        )
    except Exception as exc:  # learning must never break a task
        print(f"[review] warning: failed to record outcome lesson: {exc}", file=sys.stderr)
