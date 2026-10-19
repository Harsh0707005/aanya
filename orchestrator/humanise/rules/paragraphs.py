"""Paragraph-length variance (dossier §5.7.4: paragraph symmetry is plausible
but untested — a readability edit). SPLIT a long uniform prose paragraph
(>= long_sentences sentences AND >= long_words words) at the sentence
boundary nearest its midpoint. MERGE is handled by the sentences rule's join
pass at heavy; here, at standard, we only split. Level floor: standard,
capped by the split being structural (one split per oversized paragraph)."""

from __future__ import annotations

from ..segment import split_sentences, join_sentences, Block
from ..textutil import word_count
from ..changes import Change


def apply(blocks, ctx):
    long_sent = ctx.param("paragraphs", "long_sentences", 6)
    long_words = ctx.param("paragraphs", "long_words", 150)
    abbr = set(ctx.rules["abbreviations"])
    out = []
    for b in blocks:
        if b.kind != "prose":
            out.append(b)
            continue
        sents = split_sentences(b.text, abbr)
        if len(sents) >= long_sent and word_count(b.text) >= long_words:
            mid = _midpoint_index(sents)
            if 0 < mid < len(sents):
                first_text = join_sentences(sents[:mid]).rstrip()
                second_text = join_sentences(sents[mid:])
                # newline style: reuse the paragraph's own trailing sep for the gap
                gap = "\n\n" if "\n" in b.sep or b.sep == "" else b.sep
                out.append(Block("prose", b.prefix, first_text, "\n\n"))
                out.append(Block("prose", "", second_text.rstrip(), b.sep))
                ctx.record(Change("paragraphs", 0, b.text[:40], "(split into two paragraphs)", "long uniform paragraph split"))
                continue
        out.append(b)
    return out


def _midpoint_index(sents):
    total = sum(word_count(s.text) for s in sents)
    half = total / 2
    acc = 0
    for i, s in enumerate(sents):
        acc += word_count(s.text)
        if acc >= half:
            return max(1, min(i + 1, len(sents) - 1))
    return len(sents) // 2
