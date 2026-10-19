"""Transition thinning (dossier §7.7 averageness; §5.7.5 notes 'furthermore'
has no measured detector validity — this is a readability edit, not an
evasion claim). Sentence-initial discourse markers from rules.json: 'delete'
markers are removed and the next word capitalised; 'swap' markers become
their plain contrastive form.

Idempotent by construction. The decision to keep or drain a marker is a pure
function of POSITION: the first ``keep`` transition-bearing sentences keep
their marker; every later one is fully drained (stacked markers and all). So
a second pass keeps exactly the same sentences and drains nothing new — the
output is a fixed point, not something a re-run nibbles further. Level floor:
standard; ``keep_per_1000`` sets how many markers survive."""

from __future__ import annotations

import re

from ..segment import split_sentences, join_sentences
from ..textutil import capitalize_first
from ..changes import Change

_CACHE: dict = {}


def _compiled(rules):
    key = id(rules)
    if key not in _CACHE:
        tr = rules["transitions"]
        dels = sorted(tr["delete"], key=len, reverse=True)
        del_re = re.compile(r"^(\s*)(" + "|".join(re.escape(d) for d in dels) + r")(\s*[,:—\-]?\s+)", re.IGNORECASE)
        swaps = {k.lower(): v for k, v in tr["swap"].items()}
        swap_re = re.compile(r"^(\s*)(" + "|".join(re.escape(s) for s in sorted(swaps, key=len, reverse=True)) + r")(\s*[,:]?\s+)", re.IGNORECASE)
        _CACHE[key] = (del_re, swap_re, swaps)
    return _CACHE[key]


def apply(blocks, ctx):
    del_re, swap_re, swaps = _compiled(ctx.rules)
    abbr = set(ctx.rules["abbreviations"])
    keep = ctx.cap(ctx.param("transitions", "keep_per_1000", 2.0))
    seen = 0  # transition-bearing sentences encountered so far, in reading order

    for b in blocks:
        if b.kind not in ("prose", "list"):
            continue
        sents = split_sentences(b.text, abbr)
        changed = False
        for s in sents:
            # swaps first — they never count against the keep budget
            ms = swap_re.match(s.text)
            if ms:
                repl = swaps[ms.group(2).lower()]
                rest = s.text[ms.end():]
                new = ms.group(1) + capitalize_first(repl + " " + rest)
                ctx.record(Change("transitions", 0, s.text[:50], new[:50], "contrastive marker simplified"))
                s.text = new
                changed = True
                # fall through: a swap may expose a leading generic marker too
            if not del_re.match(s.text):
                continue
            seen += 1
            if seen <= keep:
                continue  # this one keeps its marker (position-based, stable)
            # drain every stacked leading generic marker from this sentence
            while True:
                md = del_re.match(s.text)
                if not md:
                    break
                rest = s.text[md.end():]
                new = md.group(1) + capitalize_first(rest)
                ctx.record(Change("transitions", 0, s.text[:50], new[:50], "generic transition removed"))
                s.text = new
                changed = True
        if changed:
            b.text = join_sentences(sents)
    return blocks
