"""The reviewer sub-agent: an independent, unbiased pass over a completed
task's result to catch hallucinations / failures before it's reported.

Deliberately a FRESH provider call with only the reviewer prompt — no aanya
persona, no memory, no tools — so it reviews with genuinely independent eyes
rather than the worker rationalizing its own output. Best-effort: any failure
here returns "ok" and never blocks the task.
"""

import sys
from pathlib import Path

_REVIEWER_PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "reviewer.md"
_MAX_CHARS = 6000  # cap what we feed the reviewer so a huge result stays cheap


def _clip(text: str) -> str:
    text = text or ""
    return text if len(text) <= _MAX_CHARS else text[:_MAX_CHARS] + "\n...[truncated]"


def review(request: str, result: str) -> tuple[str, str]:
    """Return (verdict, note): verdict is 'ok' or 'concerns'; note is a short
    reason when there are concerns (empty otherwise)."""
    try:
        from ..config import load_provider
        from ..providers.base import Message

        system = _REVIEWER_PROMPT_PATH.read_text().strip()
        content = (
            f"REQUEST GIVEN TO THE WORKER:\n{_clip(request)}\n\n"
            f"RESULT THE WORKER PRODUCED:\n{_clip(result)}\n\nReview it."
        )
        response = load_provider().complete([Message(role="user", content=content)], system=system)
        text = (response.content or "").strip()
        if text.upper().startswith("CONCERNS"):
            note = text.split(":", 1)[1].strip() if ":" in text else text
            return "concerns", note
        return "ok", ""
    except Exception as exc:
        print(f"[review] warning: review pass failed: {exc}", file=sys.stderr)
        return "ok", ""
