"""Equal-shaped-paragraph breaking (dossier §5.7.4: structural convergence
under RLHF, Cohen's d ≈ 1.01; §7.2 variance-within-document). When a document
has >= min_paragraphs prose paragraphs whose lengths are suspiciously uniform
(coefficient of variation < uniform_cv_below), split the longest one at its
midpoint to introduce length variance. Level floor: heavy. This is the
only rule that looks across paragraphs; it fires at most once per document."""

from __future__ import annotations

import math

from ..segment import split_sentences, join_sentences, Block
from ..textutil import word_count
from ..changes import Change
from . import paragraphs as _paragraphs


def apply(blocks, ctx):
    min_p = ctx.param("shapes", "min_paragraphs", 3)
    cv_below = ctx.param("shapes", "uniform_cv_below", 0.12)
    prose_idx = [i for i, b in enumerate(blocks) if b.kind == "prose" and word_count(b.text) > 0]
    if len(prose_idx) < min_p:
        return blocks
    lengths = [word_count(blocks[i].text) for i in prose_idx]
    mean = sum(lengths) / len(lengths)
    if mean <= 0:
        return blocks
    sd = math.sqrt(sum((x - mean) ** 2 for x in lengths) / (len(lengths) - 1)) if len(lengths) > 1 else 0.0
    cv = sd / mean
    if cv >= cv_below:
        return blocks  # already varied enough

    # split the longest paragraph that has >= 2 sentences
    abbr = set(ctx.rules["abbreviations"])
    order = sorted(prose_idx, key=lambda i: word_count(blocks[i].text), reverse=True)
    for i in order:
        b = blocks[i]
        sents = split_sentences(b.text, abbr)
        if len(sents) < 2:
            continue
        mid = _paragraphs._midpoint_index(sents)
        if not (0 < mid < len(sents)):
            continue
        first_text = join_sentences(sents[:mid]).rstrip()
        second_text = join_sentences(sents[mid:]).rstrip()
        new = blocks[:i] + [Block("prose", b.prefix, first_text, "\n\n"), Block("prose", "", second_text, b.sep)] + blocks[i + 1:]
        ctx.record(Change("shapes", 0, b.text[:40], "(uniform paragraph split)", "uniform paragraph shape broken"))
        return new
    return blocks
