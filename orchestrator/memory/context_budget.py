"""Structured, token-budgeted assembly of the per-turn memory context block.

Before this, `retrieval.relevant_memories()` concatenated whatever
`retrieve()`/`relevant_episodes()` returned with no size accounting — fine at
a few hundred memories, but with thousands of rows a handful of long hits (or
one heavily-linked entity) could quietly swallow an outsized share of the
prompt with no visibility into cost and no way to reason about it. This gives
context assembly an explicit, readable budget instead of inline string
sprawl in `retrieval.py`.

Not a real tokenizer — a chars/4 heuristic, the same order of accuracy other
lightweight token-budget guards in this codebase use, and cheap enough to run
on every turn with no new dependency.
"""

from datetime import datetime, timezone

from .freshness import is_time_sensitive

_DEFAULT_TOKEN_BUDGET = 2600
_CHARS_PER_TOKEN = 4
# How many memories one single entity may contribute to the block — without
# this, a heavily-linked entity (lots of attached facts) could consume the
# whole budget itself and crowd out everything else the query touches.
_MAX_PER_ENTITY = 3


def _approx_tokens(text: str) -> int:
    return max(1, (len(text) + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN)


class _Budget:
    """Tracks token usage and per-entity contribution caps for one block."""

    def __init__(self, max_tokens: int):
        self.max_tokens = max_tokens
        self.used = 0
        self.lines: list[str] = []
        self._entity_counts: dict[int, int] = {}

    def remaining(self) -> int:
        return self.max_tokens - self.used

    def add(self, line: str, entity_ids: list[int] | None = None) -> bool:
        """Try to add `line`. Refuses if every one of its entities is already
        at the per-entity cap (dedup-by-entity — a heavily-linked thing can't
        drown out the rest), or if it would blow the remaining budget (the
        very first line is always let through even if it alone exceeds the
        budget, so a single oversized hit doesn't silently produce an empty
        block)."""
        if entity_ids and all(self._entity_counts.get(e, 0) >= _MAX_PER_ENTITY for e in entity_ids):
            return False
        cost = _approx_tokens(line)
        if self.lines and cost > self.remaining():
            return False
        self.lines.append(line)
        self.used += cost
        for e in entity_ids or []:
            self._entity_counts[e] = self._entity_counts.get(e, 0) + 1
        return True

    def render(self) -> str:
        return "\n".join(self.lines)


def _similar(a: str, b: str, threshold: float = 0.72) -> bool:
    """Cheap paraphrase check for entity summaries (word-set overlap, no
    embeddings): the same paragraph reworded shares most of its words."""
    import re as _re

    wa = set(_re.findall(r"[a-z0-9]+", a.lower()))
    wb = set(_re.findall(r"[a-z0-9]+", b.lower()))
    if len(wa) < 8 or len(wb) < 8:
        return a.strip().lower() == b.strip().lower()
    return len(wa & wb) / len(wa | wb) >= threshold


# A recalled fact carries its age once it is this old, so the model can tell
# yesterday's note from one written months ago and check the old ones.
_SHOW_AGE_AFTER_DAYS = 14


def _age_days(ts) -> int | None:
    if ts is None:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts)
        except ValueError:
            return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - ts).total_seconds() // 86400))


def assemble(
    entity_summaries: list[dict],
    hits: list[dict],
    episodes: list[dict],
    max_tokens: int = _DEFAULT_TOKEN_BUDGET,
) -> str:
    """Build the formatted memory-context block within a fixed token budget.

    Priority order, matching how a person would recall things under a time
    limit: entity summaries first (a cheap "what is this" gestalt), then the
    highest-scoring task-relevant memories — `hits` is already ranked by the
    hybrid retrieval, which bakes recency/usage/confidence/type into the
    score, so this section is already "recent/working memories first,
    reference-type last" by construction rather than needing a second sort
    here — then episodic narratives last (the most expensive per-line, and
    the least often load-bearing for a single turn). Active memories are all
    `hits` ever contains: superseded/archived rows are excluded upstream in
    `retrieve()` unless a caller explicitly asked to see history, so "prefer
    active over superseded" is enforced before this function ever sees them.
    """
    budget = _Budget(max_tokens)

    # Two entities that are really one thing under two names carry near-
    # identical summaries; showing both spends ~200-400 tokens saying the same
    # thing twice (seen live: "Ishita Master" and "Ishita Rohit Master",
    # the same paragraph). Entity merging fixes the graph over time; this keeps
    # the prompt clean meanwhile.
    shown: list[str] = []
    for e in entity_summaries:
        text = (e.get("summary") or "").strip()
        if any(_similar(text, prev) for prev in shown):
            continue
        shown.append(text)
        budget.add(f"- [{e['type']}] {e['name']}: {e['summary']}", entity_ids=[e["id"]])

    for m in hits:
        conf = m.get("confidence") or 0.7
        tags = [m["type"]] if conf >= 0.85 else [m["type"], "unconfirmed"]
        age = _age_days(m.get("created_at"))
        if age is not None and age >= _SHOW_AGE_AFTER_DAYS:
            tags.append(f"noted {age} days ago")
        if is_time_sensitive(m.get("content") or ""):
            tags.append("may have changed")
        budget.add(f"- ({', '.join(tags)}) {m['content']}", entity_ids=m.get("entity_ids") or [])

    if episodes:
        lines = ["", "Relevant past episodes (things we did together):"]
        for ep in episodes:
            outcome = f" Outcome: {ep['outcome']}" if ep.get("outcome") else ""
            lines.append(f"- {ep['title']}: {ep['narrative']}{outcome}")
        block = "\n".join(lines)
        # Added as one unit — a narrative without its outcome reads as broken
        # if trimmed mid-way — rather than line-by-line like the other
        # sections. Still respects the budget: skipped entirely if it doesn't
        # fit and something else has already been included.
        if not budget.lines or _approx_tokens(block) <= budget.remaining():
            budget.lines.append(block)
            budget.used += _approx_tokens(block)

    return budget.render()
