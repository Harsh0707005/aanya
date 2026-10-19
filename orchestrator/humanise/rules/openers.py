"""Repeated-opener repair (dossier §5.7.3: GLTR parallelism and repeated
entity naming). Only mechanism beyond what transition-thinning already does:
when a run of >= min_run consecutive sentences in a paragraph open with the
same determiner + common-noun phrase + a number-marking verb, the LATER
sentences in the run have that opener replaced by the matching pronoun (It /
They), chosen by the verb's number. No content is invented. A capitalised
(name-like) head is never touched, so 'Smith is… Smith is…' is left alone —
that is a real repetition the writer may want."""

from __future__ import annotations

import re

from ..segment import split_sentences, join_sentences
from ..textutil import capitalize_first
from ..changes import Change


def apply(blocks, ctx):
    cfg = ctx.rules["openers"]
    dets = cfg["determiners"]
    sing = set(cfg["singular_verbs"])
    plur = set(cfg["plural_verbs"])
    sing_pro = cfg["singular_pronoun"]
    plur_pro = cfg["plural_pronoun"]
    min_run = ctx.param("openers", "min_run", 2)
    det_re = re.compile(r"^(" + "|".join(dets) + r")\s+([a-z][a-z\-]*)\s+(\w+)\b", re.IGNORECASE)
    abbr = set(ctx.rules["abbreviations"])

    for b in blocks:
        if b.kind != "prose":
            continue
        sents = split_sentences(b.text, abbr)
        signatures = []
        for s in sents:
            m = det_re.match(s.text.lstrip())
            if not m:
                signatures.append(None)
                continue
            det, noun, verb = m.group(1).lower(), m.group(2).lower(), m.group(3).lower()
            signatures.append((det, noun, verb, m))
        i = 0
        changed = False
        while i < len(signatures):
            sig = signatures[i]
            if sig is None:
                i += 1
                continue
            # extend the run while the (det, noun) head repeats
            j = i + 1
            while j < len(signatures) and signatures[j] is not None and signatures[j][:2] == sig[:2]:
                j += 1
            if j - i >= min_run:
                for k in range(i + 1, j):
                    det, noun, verb, m = signatures[k]
                    pro = plur_pro if verb in plur else sing_pro if verb in sing else None
                    if pro is None:
                        continue
                    s = sents[k]
                    lead = s.text[: len(s.text) - len(s.text.lstrip())]
                    rest = s.text.lstrip()[m.end():]
                    new = lead + pro + " " + m.group(3) + rest
                    ctx.record(Change("openers", 0, s.text[:40], new[:40], "repeated opener → pronoun"))
                    s.text = new
                    changed = True
            i = j
        if changed:
            b.text = join_sentences(sents)
    return blocks
