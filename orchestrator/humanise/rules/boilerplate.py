"""Boilerplate removal (dossier §5.7.4: 'Conclusion restatement' is
plausible/untested — justified here only because every template is
content-free by construction). Two safe operations, both from rules.json:

  strip_prefixes  a formulaic sentence-opening FRAME that ends at a clause
                  boundary ("In today's fast-paced world, X") — the frame is
                  removed and the remaining clause X kept (capitalised). The
                  trailing clause is never dropped, so a real claim ("...,
                  our churn fell to single digits") survives even with no
                  number to protect it.
  drop_sentences  whole sentences that carry no fact (greetings, contentless
                  closers). Deleted ONLY when the sentence matches a template
                  entirely, has no protected placeholder, and no capitalised
                  token past its first word — so removing it provably loses
                  nothing.

Level floor: standard."""

from __future__ import annotations

import re

from ..segment import split_sentences, join_sentences
from ..textutil import CAP_TOKEN_RE, PLACEHOLDER_RE, capitalize_first, word_count
from ..changes import Change

_CACHE: dict = {}


def _compiled(rules):
    key = id(rules)
    if key not in _CACHE:
        bp = rules["boilerplate"]
        prefixes = [re.compile(r"^(\s*)(?:" + t + r")", re.IGNORECASE) for t in bp["strip_prefixes"]]
        drops = [re.compile(r"^\s*(?:" + t + r")\s*[.!?]*\s*$", re.IGNORECASE) for t in bp["drop_sentences"]]
        _CACHE[key] = (prefixes, drops)
    return _CACHE[key]


def _safe_to_drop(sentence_text: str) -> bool:
    if PLACEHOLDER_RE.search(sentence_text):
        return False
    for m in CAP_TOKEN_RE.finditer(sentence_text.strip()):
        if m.start() != 0:
            return False
    return True


def apply(blocks, ctx):
    prefixes, drops = _compiled(ctx.rules)
    abbr = set(ctx.rules["abbreviations"])

    for b in blocks:
        if b.kind != "prose":
            continue
        sents = split_sentences(b.text, abbr)
        keep = []
        changed = False
        for s in sents:
            if any(p.match(s.text) for p in drops) and _safe_to_drop(s.text):
                ctx.record(Change("boilerplate", 0, s.text[:60], "", "content-free sentence removed"))
                changed = True
                continue
            stripped = _strip_prefix(s.text, prefixes)
            if stripped is not None and word_count(stripped) >= 2:
                ctx.record(Change("boilerplate", 0, s.text[:50], stripped[:50], "formulaic opener frame removed"))
                s.text = stripped
                changed = True
            keep.append(s)
        if changed:
            if keep:
                keep[0].text = keep[0].text.lstrip()
                # A sentence dropped from the end leaves its predecessor's
                # separator dangling; trim trailing spaces/tabs (never the
                # block's own newline sep, which lives in b.sep).
                b.text = join_sentences(keep).rstrip(" \t")
            else:
                b.text = ""

    out = []
    for b in blocks:
        if b.kind == "prose" and b.text.strip() == "" and out:
            out[-1].sep += b.sep
            continue
        out.append(b)
    return out


def _strip_prefix(text: str, prefixes):
    for p in prefixes:
        m = p.match(text)
        if m:
            lead = m.group(1)
            rest = text[m.end():]
            if rest.strip():
                return lead + capitalize_first(rest.lstrip())
    return None
