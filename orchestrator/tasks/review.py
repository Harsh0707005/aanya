"""The reviewer sub-agent + the developer-style adjudication loop.

review(): an independent, unbiased pass over a completed task's result (a fresh
provider call with only the reviewer prompt — no aanya persona, memory, or
tools) to catch hallucinations/failures. Returns (verdict, severity, note).

adjudicate(): when the reviewer raises a SEVERE concern, this hands the result
back to aanya — like a developer responding to a code review — to decide
whether the concern is valid and FIX the result, or push back if the reviewer
is wrong. It's a full worker pass (has tools) so it can actually re-verify/redo.

Both are best-effort: any failure degrades gracefully and never blocks a task.
"""

import re
import sys
from pathlib import Path

_REVIEWER_PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "reviewer.md"
# Appended only when the result will be spoken. Without it the reviewer judges a
# spoken answer by written-document standards: observed for real, a worker
# produced the correct 626-char voice answer ("...Want the full file-level
# breakdown?"), the reviewer called that `major` incompleteness for "omitting
# per-event template names and file/function references", and adjudication
# replaced it with a 2278-char file-referenced report — which is what got read
# aloud. The conciseness work was fine; the review loop was undoing it.
_REVIEWER_VOICE_ADDENDUM_PATH = (
    Path(__file__).resolve().parents[1] / "prompts" / "reviewer_voice_addendum.md"
)
_MAX_CHARS = 6000  # cap what we feed the reviewer so a huge result stays cheap

# Severities that are "severe" enough to hand back to aanya to adjudicate.
SEVERE = {"major", "critical"}
_SEVERITY_RE = re.compile(r"\[\s*(minor|major|critical)\s*\]", re.IGNORECASE)


def _clip(text: str) -> str:
    text = text or ""
    return text if len(text) <= _MAX_CHARS else text[:_MAX_CHARS] + "\n...[truncated]"


def review(request: str, result: str, voice: bool = False) -> tuple[str, str, str]:
    """Return (verdict, severity, note): verdict is 'ok' or 'concerns';
    severity is '', 'minor', 'major', or 'critical'; note is a short reason.

    `voice` tells the reviewer the result will be SPOKEN, so that a brief answer
    which offers the detail is judged correct rather than incomplete. Same
    shape as load_system_prompt(voice=True) appending voice_addendum.md.
    """
    try:
        from ..config import load_provider
        from ..providers.base import Message

        system = _REVIEWER_PROMPT_PATH.read_text().strip()
        if voice:
            system += "\n\n" + _REVIEWER_VOICE_ADDENDUM_PATH.read_text().strip()
        content = (
            f"REQUEST GIVEN TO THE WORKER:\n{_clip(request)}\n\n"
            f"RESULT THE WORKER PRODUCED:\n{_clip(result)}\n\nReview it."
        )
        response = load_provider().complete([Message(role="user", content=content)], system=system)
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


def adjudicate(
    request: str,
    result: str,
    concern: str,
    source: str | None = None,
    voice: bool = True,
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
            "that case needs no extra tool calls at all. Then give ONLY your final answer for the user "
            "(corrected or defended) — not a meta-discussion of the review."
        )
        if voice:
            # Addressing a concern must not turn a spoken reply into a report.
            # The adjudicated result REPLACES the original, so without this a
            # single flag converts a correct short answer into a long one that
            # then gets read aloud in full.
            prompt += (
                "\n\nYour answer will be SPOKEN ALOUD, so keep it conversational and "
                "short — a few sentences. Fix the substance of the concern, but do NOT "
                "expand into a written report: no file paths, line numbers, tables or "
                "long lists. If there is supporting detail, offer it instead of reciting it."
            )
        return core_run(
            prompt,
            voice=voice,
            source=source,
            exclude_tools=MANAGER_ONLY_TOOLS,
        )
    except Exception as exc:
        print(f"[review] warning: adjudication failed: {exc}", file=sys.stderr)
        return result
