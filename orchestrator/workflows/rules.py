"""Validation and mode-classification shared by BOTH ways a workflow gets
captured — the explicit `save_workflow` tool (tools/workflow_manage.py) and
the autonomous background capture process (workflows/capture.py). Lives here,
not in either caller, specifically so the two can never drift apart on what
counts as a valid step or a safe-to-run-directly one.

No tool-registration side effects in this module (unlike workflow_manage.py),
so workflows/capture.py can import it without creating a package-layering
cycle (tools/ -> workflows/ is fine; workflows/ -> tools/ would not be).
"""

import json
import re

from ..memory import redact

_MODES = {"guided", "direct"}
_PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")


def cosine(a, b) -> float:
    import numpy as np

    av, bv = np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)
    # Different embedding dimensions can't be compared — mirrors the memory
    # layer's own dimension-mismatch guard. Treat as "not similar" rather than
    # crashing the save (e.g. a leftover vector from a different model).
    if av.shape != bv.shape:
        return 0.0
    an, bn = float(np.linalg.norm(av)), float(np.linalg.norm(bv))
    if an == 0 or bn == 0:
        return 0.0
    return float(np.dot(av, bv) / (an * bn))


def validate_steps(steps, params) -> str | None:
    """None if valid, else a corrective error string."""
    if not isinstance(steps, list) or not steps:
        return "error: 'steps' must be a non-empty list of {tool, arguments}"
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or "tool" not in step or "arguments" not in step:
            return f"error: step {i} must be an object with 'tool' and 'arguments'"
        if not isinstance(step.get("arguments"), dict):
            return f"error: step {i}'s 'arguments' must be an object"

    declared = {p.get("name") for p in (params or []) if isinstance(p, dict) and p.get("name")}
    used = set()
    for step in steps:
        used |= set(_PLACEHOLDER_RE.findall(json.dumps(step["arguments"])))

    unknown = used - declared
    if unknown:
        return (
            f"error: step(s) use placeholder(s) {{{', '.join(sorted(unknown))}}} not declared "
            "in 'params' — every {{name}} used in steps needs a matching params entry"
        )
    unused = declared - used
    if unused:
        return f"error: params declared but never used in any step: {', '.join(sorted(unused))}"
    return None


def classify_mode(requested_mode: str, steps: list) -> tuple[str, str]:
    """Never trusts a 'direct' claim blindly. If any step's arguments — with
    placeholders stripped out, since those are resolved fresh per use and
    aren't a captured stale value — look volatile (an IP, a live status,
    anything redact.looks_volatile() already refuses to keep in long-term
    memory for the same reason), downgrade to 'guided' in CODE. This mirrors
    the durable-only rule already enforced (not just prompted) for
    remember/lessons elsewhere in this project."""
    mode = requested_mode if requested_mode in _MODES else "guided"
    if mode != "direct":
        return mode, ""
    for step in steps:
        blob = _PLACEHOLDER_RE.sub("", json.dumps(step.get("arguments", {})))
        if redact.looks_volatile(blob):
            return "guided", (
                "Downgraded to 'guided': a step's arguments look like they reference "
                "something that can change (an address, a live status, ...), so this "
                "workflow is replayed with reasoning at each step rather than run blindly."
            )
    return mode, ""


# ── Consolidation: one procedure per target, newest teaching wins ────────
#
# A workflow fragments badly without this: one taught demonstration can yield
# several overlapping workflows, and re-teaching/correcting the same procedure
# adds yet another instead of updating the one that's there. A plain cosine
# cutoff can't fix it — the memory layer already learned that "no single cosine
# cutoff catches semantic duplicates" (two real dups scored 0.7475), and solved
# it by LOWERING the bar when a shared entity is present (0.90 -> 0.84). We
# mirror that precedent: when a new workflow names the same target SITE/APP as
# an existing one, the bar to treat them as the same procedure drops a lot, so
# "claim a task" and "run a task in the taught order" on taskboard.examplelab.ai
# consolidate instead of coexisting.

_PLAIN_DEDUP = 0.88          # same procedure with no shared-target signal
_SAME_TARGET_DEDUP = 0.60    # same procedure when both name the same site/app

# hostnames (foo.bar.ai[:port]) and 'app'-style names in quotes/backticks
_HOST_RE = re.compile(r"\b([a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)+)(?::\d+)?\b")
_QUOTED_RE = re.compile(r"[\"'`]([^\"'`]{2,40})[\"'`]")
# common English words that look host/token-ish but aren't a real target
_STOP = {"e.g", "i.e", "etc", "vs"}


def target_tokens(*texts: str) -> set[str]:
    """The site hosts and app names a workflow is about, pulled from its title
    and description — the 'entity' a shared-target check keys on. Lowercased,
    host 'www.' stripped so www and bare forms match."""
    toks: set[str] = set()
    blob = " ".join(t for t in texts if t)
    low = blob.lower()
    for h in _HOST_RE.findall(low):
        h = h.removeprefix("www.")
        if h not in _STOP and "." in h:
            toks.add(h)
    for q in _QUOTED_RE.findall(blob):
        q = q.strip().lower()
        if q and not _HOST_RE.fullmatch(q):  # already captured as a host
            toks.add(q)
    return toks


def redundant_workflow(new_emb, new_text: str, existing: list[dict],
                       *, exclude_source_exchange_id: int | None = None) -> dict | None:
    """The single existing workflow a new one should REPLACE (newest teaching
    wins), or None. Shared target site/app lowers the bar, per the memory-layer
    precedent above. Never matches a workflow saved from the same source
    exchange, so several procedures captured from ONE demonstration don't
    cannibalise each other."""
    if not new_emb:
        return None
    new_targets = target_tokens(new_text)
    best, best_score = None, 0.0
    for ex in existing:
        ex_emb = ex.get("description_embedding")
        if not ex_emb:
            continue
        if (exclude_source_exchange_id is not None
                and ex.get("source_exchange_id") == exclude_source_exchange_id):
            continue
        score = cosine(new_emb, ex_emb)
        shared = bool(new_targets & target_tokens(ex.get("title", ""), ex.get("description", "")))
        bar = _SAME_TARGET_DEDUP if shared else _PLAIN_DEDUP
        if score >= bar and score > best_score:
            best, best_score = ex, score
    return best
