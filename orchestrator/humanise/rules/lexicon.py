"""AI-lexicon substitution (dossier §5.7.2 Kobak excess vocabulary; §5.7.3
flags the observation-compiled items). Exact, case-insensitive,
word-boundary phrase swaps from rules.json only — never a swap invented in
code. Values never contain keys, so a second pass cannot re-fire. Level
floor: light. Applies in prose, headings and list items (word-level, safe
everywhere); never inside placeholders.
"""

from __future__ import annotations

import re

from ..textutil import match_case
from ..changes import Change

_CACHE: dict = {}


def _compiled(rules):
    key = id(rules)
    if key not in _CACHE:
        lex = {k: v for k, v in rules["lexicon"].items() if not k.startswith("_")}
        # longest key first so multi-word phrases win over their prefixes
        keys = sorted(lex, key=len, reverse=True)
        pattern = re.compile(r"\b(" + "|".join(re.escape(k) for k in keys) + r")\b", re.IGNORECASE)
        _CACHE[key] = (pattern, {k.lower(): v for k, v in lex.items()})
    return _CACHE[key]


def apply(blocks, ctx):
    pattern, lex = _compiled(ctx.rules)

    for b in blocks:
        if b.kind == "raw":
            continue

        def _sub(m):
            src = m.group(0)
            repl = lex.get(src.lower())
            if repl is None:
                return src
            out = match_case(src, repl)
            ctx.record(Change("lexicon", m.start(), src, out, "AI-lexicon swap (rules.json)"))
            return out

        b.text = pattern.sub(_sub, b.text)
    return blocks
