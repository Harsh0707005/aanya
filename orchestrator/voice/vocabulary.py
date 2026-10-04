"""Vocabulary hints for the transcriber, assembled from aanya's own state.

Speech recognition fails hardest on proper nouns it has never seen — measured
on this setup, "cadsynq" came back as "Biosynth" and "Veloxy" as "Uvara". The
Whisper API accepts a `prompt` that biases decoding toward expected words, and
with these hints both transcribe correctly, at no measurable latency cost.

The terms are pulled from LIVE state rather than a hardcoded list: registered
projects, the current tool set, and entity names/aliases from memory. That means
recognition improves on its own as aanya learns about new things — register a
project or build a tool, and its name starts being heard correctly, with nothing
to maintain by hand.

Two constraints shape the implementation:

  * **Whisper only reads the final 224 tokens of the prompt.** Terms are
    therefore ordered least-valuable first, so that if anything is dropped it's
    the least useful end of the list.
  * **This runs on every utterance**, including wake-word detection, so the
    result is cached briefly rather than re-querying Postgres each time.
"""

import sys
import threading
import time

# Conservative: 224 tokens of comma-separated proper nouns is roughly this many
# characters, and unusual words tokenize badly (several tokens each). Better to
# under-fill than to have the front of the list silently truncated away.
_MAX_CHARS = 600

_CACHE_TTL_SECONDS = 120.0

# The wake word matters most: transcribing it consistently is what lets the
# command be split off cleanly. Always last, so it can never be truncated.
_ALWAYS = ("aanya",)

_lock = threading.Lock()
_cached: dict[str, tuple[float, str]] = {}  # per user: hints contain that user's entity names


def _tool_terms() -> list[str]:
    """Tool names as they'd be SPOKEN — "aws_integration" is said "aws
    integration"."""
    try:
        from ..tools import registry

        return [n.replace("_", " ") for n in sorted(registry.registered_names())]
    except Exception:
        return []


def _project_terms() -> list[str]:
    try:
        from .. import projects

        terms = []
        for p in projects.all_projects():
            terms.append(p["name"])
            terms.extend(p.get("aliases") or [])
        return terms
    except Exception:
        return []


def _memory_terms() -> list[str]:
    try:
        from ..memory import store

        return store.recent_entity_names()
    except Exception:
        return []


def _dedupe(terms) -> list[str]:
    """Case-insensitive dedupe, keeping first occurrence and original casing."""
    seen, out = set(), []
    for t in terms:
        t = (t or "").strip()
        key = t.lower()
        if t and key not in seen:
            seen.add(key)
            out.append(t)
    return out


def build_hint() -> str:
    """Assemble the hint string. Ordered least- to most-valuable, because only
    the tail survives Whisper's 224-token window."""
    # _ALWAYS terms are pinned to the very end so they can never be truncated.
    # They must therefore be stripped from the earlier sources first — otherwise
    # dedupe keeps the earlier copy (memory happens to contain "aanya" as an
    # entity) and the pinned one is dropped, defeating the guarantee.
    always_lower = {t.lower() for t in _ALWAYS}
    ordered = [
        t for t in _dedupe([*_tool_terms(), *_memory_terms(), *_project_terms()])
        if t.lower() not in always_lower
    ]
    ordered.extend(_ALWAYS)

    # Fill from the END (most valuable) backwards until the budget is spent.
    kept: list[str] = []
    used = 0
    for term in reversed(ordered):
        cost = len(term) + 2  # ", "
        if used + cost > _MAX_CHARS:
            break
        kept.append(term)
        used += cost
    kept.reverse()
    return ", ".join(kept)


def hint(force_refresh: bool = False) -> str:
    """Cached hint string. Rebuilt at most every couple of minutes so a newly
    registered project is picked up without a restart, while a burst of
    utterances doesn't hammer the database."""
    from .. import user_scope

    uid = str(user_scope.effective_user_id())
    now = time.monotonic()
    with _lock:
        built_at, value = _cached.get(uid, (0.0, ""))
        if not force_refresh and value and (now - built_at) < _CACHE_TTL_SECONDS:
            return value
    try:
        value = build_hint()
    except Exception as exc:  # hints are an optimisation, never a requirement
        print(f"[voice] could not build vocabulary hints: {exc}", file=sys.stderr, flush=True)
        value = ", ".join(_ALWAYS)
    with _lock:
        if len(_cached) > 512:  # bounded: one entry per recently-active user
            _cached.clear()
        _cached[uid] = (now, value)
    return value
