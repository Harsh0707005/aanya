"""Tricolon / parallel-list reduction (dossier §5.7.4: triadic lists are
plausible but untested, so the default is the meaning-identical move only).
Default action: a comma-serial list of SHORT items 'X, Y and Z' becomes
polysyndeton 'X and Y and Z' — identical meaning, broken parallelism. The
third-item DROP is OFF by default (drop_restated_third); when enabled it
fires only if the third item is a listed restatement of an earlier item in
restatement_pairs, so no distinct claim is ever lost. Level floor: heavy,
capped by keep_per_1000."""

from __future__ import annotations

import re

from ..changes import Change

# X(, )Y(,)? and/or Z — each item up to max_item_words tokens, captured.
def _build_re(max_words):
    item = r"([A-Za-z][\w]*(?:\s+[\w]+){0," + str(max_words - 1) + r"})"
    return re.compile(item + r",\s+" + item + r",?\s+(and|or)\s+" + item, re.IGNORECASE)


def apply(blocks, ctx):
    max_words = ctx.param("tricolon", "max_item_words", 2)
    keep = ctx.cap(ctx.param("tricolon", "keep_per_1000", 1.5))
    drop_third = ctx.param("tricolon", "drop_restated_third", False)
    restate = {k.lower(): set(v) for k, v in ctx.rules["tricolon"]["restatement_pairs"].items()}
    pat = _build_re(max_words)
    # count then reduce down to keep
    total = sum(len(pat.findall(b.text)) for b in blocks if b.kind in ("prose", "list"))

    for b in blocks:
        if b.kind not in ("prose", "list"):
            continue

        def _sub(m):
            nonlocal total
            if total <= keep:
                return m.group(0)
            # Fire ONLY on a standalone three-item list, never a window inside
            # a longer list: a 4+ item comma series ("a, b, c and d") contains
            # overlapping 3-windows, and converting one would create a new
            # "X, Y and Z" adjacency that a second pass re-fires on — not
            # idempotent, and it also mangles the real list. So require the
            # item before X to NOT be another comma-item, and nothing after Z
            # to continue the list.
            left_ctx = m.string[max(0, m.start() - 2):m.start()]
            if left_ctx.endswith(", ") or left_ctx.endswith(","):
                return m.group(0)
            after = m.string[m.end():m.end() + 6]
            if after[:2] == ", " or after.lstrip().startswith(("and ", "or ")):
                return m.group(0)
            x, y, conj, z = m.group(1), m.group(2), m.group(3), m.group(4)
            if drop_third and z.strip().lower() in restate.get(x.strip().lower(), set()) | restate.get(y.strip().lower(), set()):
                total -= 1
                out = f"{x} {conj} {y}"
                ctx.record(Change("tricolon", m.start(), m.group(0)[:50], out[:50], "restated third item dropped (rules.json)"))
                return out
            total -= 1
            out = f"{x} {conj} {y} {conj} {z}"
            ctx.record(Change("tricolon", m.start(), m.group(0)[:50], out[:50], "serial comma list → polysyndeton"))
            return out

        b.text = pat.sub(_sub, b.text)
    return blocks
