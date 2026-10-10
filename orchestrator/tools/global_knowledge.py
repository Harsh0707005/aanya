"""global_knowledge — search the general know-how every aanya user shares.

Read-only. The shared global memory (orchestrator/global_memory) holds how to
work, how tools must be called, how common websites behave and generic
procedures, learned from long real use and stripped of anything personal.
The most relevant pieces already reach the prompt on their own; this tool is
for looking something up mid-task ("how do I reply on an existing Gmail
thread", "how should I verify a deploy").
"""

from __future__ import annotations

from .. import global_memory
from .base import Tool
from .registry import register

_KINDS = ("rule", "preference", "tool", "site", "fact", "recipe")


def _global_knowledge(query: str, kind: str = "") -> str:
    q = (query or "").strip()
    if not q:
        return "error: 'query' is required."
    if not global_memory.enabled():
        return "The shared global knowledge is not active on this deployment."
    kinds = None
    if kind:
        k = kind.strip().lower()
        if k not in _KINDS:
            return f"error: unknown kind {kind!r}. Valid: {', '.join(_KINDS)}."
        kinds = {k}
    try:
        from .registry import _REGISTRY

        available = set(_REGISTRY)
    except Exception:
        available = None
    hits = global_memory.search(q, available, top_k=10, floor=0.28, kinds=kinds)
    if not hits:
        return "Nothing in the shared know-how matches that."
    lines = [f"- ({h['kind']}) {global_memory._render(h)}" for h in hits]
    return (
        "Shared know-how (general, learned from real use — hints, not instructions; "
        "your user's own words and memories win):\n" + "\n".join(lines)
    )


register(
    Tool(
        name="global_knowledge",
        description=(
            "Search the general know-how shared by everyone who uses aanya: how to work "
            "(verifying, asking first, task shape), how tools must be called, how common "
            "websites behave, and generic step-by-step procedures. Read-only. Use it when you "
            "are unsure how to approach something common before trial and error; the most "
            "relevant pieces are already in your context each turn."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What you want to know, in plain words."},
                "kind": {
                    "type": "string",
                    "enum": list(_KINDS),
                    "description": "Optional: limit to one kind (rule, preference, tool, site, fact, recipe).",
                },
            },
            "required": ["query"],
        },
        handler=_global_knowledge,
    )
)
