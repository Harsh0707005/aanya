"""Condense a finished task's written result into something worth saying aloud.

Why this exists as a separate provider call rather than more prompt guidance:
`voice_addendum.md` already says, at length and explicitly, to give 2-4
sentences and never read out file paths. It holds for ordinary replies (a real
voice answer measured 626 chars) but not for a big code task, which ends with a
genuine deliverable — commit, migration, env var, deploy steps — that the model
wants to report in full. Two earlier attempts failed: a hard character trim
(removed, because truncating cuts mid-thought) and prompt guidance alone.

The difference here is context, not wording. The worker's brevity instruction
competes with ~24 other directive paragraphs in a 35k-char system prompt; this
call has one job, one short prompt, and nothing to compete with — the same
reason `review.py` runs as an independent pass instead of asking the worker to
grade itself.

Summarising, NOT truncating: nothing is cut mid-sentence, and the full result is
untouched everywhere it matters — the terminal banner still prints it, and it is
stored on the task and logged to `exchanges`, so "give me the full breakdown"
still works.

Best-effort: any failure returns the original text, so a summariser outage can
never lose a result.
"""

import sys
from pathlib import Path

_PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "spoken_summary.md"

# Below this, a result is already about the length a person would say, so it is
# spoken unchanged — no cost, no latency, no risk of a summariser rewording
# something that was already fine.
_MIN_CHARS_TO_SUMMARISE = 400
_MAX_CHARS = 6000  # cap what we feed the summariser so a huge result stays cheap


def for_speech(text: str) -> str:
    """Return `text` shortened to what a person would say out loud.

    Returns the input unchanged if it is already short, or if anything at all
    goes wrong — losing the result entirely would be far worse than speaking a
    long one.
    """
    if not text or len(text) <= _MIN_CHARS_TO_SUMMARISE:
        return text
    try:
        from ..config import load_provider
        from ..providers.base import Message

        clipped = text if len(text) <= _MAX_CHARS else text[:_MAX_CHARS] + "\n...[truncated]"
        response = load_provider().complete(
            [Message(role="user", content=f"THE WRITTEN RESULT:\n{clipped}\n\nSay it out loud.")],
            system=_PROMPT_PATH.read_text().strip(),
        )
        spoken = (response.content or "").strip()
        # A summariser that returns nothing must not silently swallow the
        # result; and one that returns something LONGER has clearly not done
        # its job, so prefer the original in both cases.
        if not spoken or len(spoken) >= len(text):
            return text
        return spoken
    except Exception as exc:  # never lose a result to a summariser failure
        print(f"[summarize] warning: spoken summary failed: {exc}", file=sys.stderr)
        return text
