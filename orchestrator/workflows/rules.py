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
