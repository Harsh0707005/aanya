"""Nominalisation → verb (dossier §7.5: verb-led clauses over noun stacks).
Closed, safe patterns from rules.json, explicit inflections. Level floor:
heavy. Capped by max_per_1000.
"""

from __future__ import annotations

import re

from ..textutil import match_case
from ..changes import Change

_CACHE: dict = {}


def _compiled(rules):
    key = id(rules)
    if key not in _CACHE:
        nm = rules["nominalisation"]["map"]
        keys = sorted(nm, key=len, reverse=True)
        pattern = re.compile(r"\b(" + "|".join(re.escape(k) for k in keys) + r")\b", re.IGNORECASE)
        _CACHE[key] = (pattern, {k.lower(): v for k, v in nm.items()})
    return _CACHE[key]


def apply(blocks, ctx):
    pattern, nm = _compiled(ctx.rules)
    cap = ctx.cap(ctx.param("nominalisation", "max_per_1000", 4.0))
    done = 0

    for b in blocks:
        if b.kind == "raw":
            continue

        def _sub(m):
            nonlocal done
            if done >= cap:
                return m.group(0)
            src = m.group(0)
            repl = nm.get(src.lower())
            if repl is None:
                return src
            done += 1
            out = match_case(src, repl)
            ctx.record(Change("nominalisation", m.start(), src, out, "nominalisation→verb (rules.json)"))
            return out

        b.text = pattern.sub(_sub, b.text)
    return blocks
