"""Contraction insertion (dossier §7.6/§7.7: register marker, not a validated
detector feature). Prose only. Skips any block/paragraph that shows a formal
legal/contract signal. At light level the rule does not run (floor standard);
'require_existing_contraction_below' names the level below which the
paragraph must already contain a contraction before we add more, so we never
flip a deliberately formal register. Capped implicitly: each mapped phrase is
replaced once per occurrence but the output contains no mapped key, so a
second pass is a no-op."""

from __future__ import annotations

import re

from ..textutil import match_case, CONTRACTION_RE
from ..config import level_index
from ..changes import Change

_CACHE: dict = {}


def _compiled(rules):
    key = id(rules)
    if key not in _CACHE:
        mp = rules["contractions"]["map"]
        keys = sorted(mp, key=len, reverse=True)
        pat = re.compile(r"\b(" + "|".join(re.escape(k) for k in keys) + r")\b", re.IGNORECASE)
        _CACHE[key] = (pat, {k.lower(): v for k, v in mp.items()})
    return _CACHE[key]


def apply(blocks, ctx):
    pat, mp = _compiled(ctx.rules)
    formal = [s.lower() for s in ctx.rules["contractions"]["formal_signals"]]
    require_below = ctx.param("contractions", "require_existing_contraction_below", "heavy")
    need_existing = level_index(ctx.level) < level_index(require_below)

    for b in blocks:
        if b.kind != "prose":
            continue
        low = b.text.lower()
        if any(sig in low for sig in formal):
            continue
        if need_existing and not CONTRACTION_RE.search(b.text):
            continue

        def _sub(m):
            src = m.group(0)
            repl = mp.get(src.lower())
            if repl is None:
                return src
            out = match_case(src, repl)
            ctx.record(Change("contractions", m.start(), src, out, "contraction (rules.json)"))
            return out

        b.text = pat.sub(_sub, b.text)
    return blocks
