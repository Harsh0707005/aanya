"""Distills recent exchanges into durable long-term memory entries.

Not run inline with a normal aanya call — see trigger_background_consolidation().
Can also be run directly: `python -m orchestrator.memory.consolidate`.
"""

import json
import subprocess
import sys
from pathlib import Path

from ..config import load_provider
from ..providers.base import Message
from . import store
from .embeddings import embed

_CONSOLIDATION_THRESHOLD = 5
_MEMORY_TYPES = {"user", "project", "feedback", "reference"}
_REPO_ROOT = Path(__file__).resolve().parents[2]

_EXTRACTION_SYSTEM_PROMPT = """\
You review a batch of recent question/answer exchanges between a user and their personal assistant, and extract any durable, worth-remembering facts from them — the way a human assistant would jot notes about someone they're getting to know, not a transcript of what was said.

Extract entries of these types only:
- "user": facts about who the user is, their role, preferences, how they like to work.
- "project": ongoing work, goals, decisions, or context that isn't obvious from the exchange alone and would help interpret a FUTURE request.
- "feedback": corrections the user gave, or an approach that was confirmed as correct — durable guidance for how to work with them going forward.
- "reference": pointers to where the user said other information lives (e.g. "bugs are tracked in X").

Do NOT extract:
- One-off answers to factual questions (e.g. "user asked what 5*5 is") — not durable, not about the user.
- Anything already obvious from general knowledge or easily re-derived by running a tool again.
- Ephemeral task state (something being "in progress" right now, with no lasting relevance).
- Live inventories from integrations: lists of linked/configured accounts, boards, calendars, auth/login status, or "what's currently connected" for Google/Outlook/Trello/etc. Those change when accounts are added or delinked and must be re-fetched via the tool's list_accounts / list_boards (or equivalent) action — never stored as memory.
- Anything you'd already reasonably expect to be captured by an existing, similar memory.

If nothing in this batch is worth remembering, return an empty list — that is the common case, don't force an entry that isn't there.

Respond with ONLY a JSON array, no other text before or after it. Each element: {"type": "user"|"project"|"feedback"|"reference", "content": "the memory, written as a standalone fact that makes sense without this conversation for context"}.
"""


def _build_extraction_prompt(exchanges: list[dict]) -> str:
    parts = []
    for i, ex in enumerate(exchanges, 1):
        parts.append(f"{i}. User asked: {ex['query']}\n   Assistant answered: {ex['response']}")
    return "Recent exchanges:\n\n" + "\n\n".join(parts)


def _parse_json_array(text: str) -> list:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start, end = text.find("["), text.rfind("]")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    return []


def should_consolidate() -> bool:
    exchanges, _max_id = store.exchanges_since_marker()
    return len(exchanges) >= _CONSOLIDATION_THRESHOLD


def trigger_background_consolidation() -> None:
    """Spawns a fully detached background process to do the actual
    consolidation, so the current call is never delayed by it."""
    try:
        subprocess.Popen(
            [sys.executable, "-m", "orchestrator.memory.consolidate"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            cwd=str(_REPO_ROOT),
        )
    except Exception as exc:
        print(f"[memory] warning: failed to start background consolidation: {exc}", file=sys.stderr)


def main() -> None:
    exchanges, max_id = store.exchanges_since_marker()
    if not exchanges:
        return

    try:
        provider = load_provider()
        response = provider.complete(
            messages=[Message(role="user", content=_build_extraction_prompt(exchanges))],
            system=_EXTRACTION_SYSTEM_PROMPT,
        )
    except Exception as exc:
        print(f"[memory] consolidation LLM call failed: {exc}", file=sys.stderr)
        return

    entries = _parse_json_array(response.content)
    saved = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        type_ = entry.get("type")
        content = entry.get("content")
        if type_ not in _MEMORY_TYPES or not content:
            continue
        embedding = embed(content)
        if embedding is None:
            continue
        store.insert_memory(type_, content, embedding)
        saved += 1

    store.advance_consolidation_marker(max_id)
    print(f"[memory] consolidated {len(exchanges)} exchange(s) into {saved} memor{'y' if saved == 1 else 'ies'}", file=sys.stderr)


if __name__ == "__main__":
    main()
