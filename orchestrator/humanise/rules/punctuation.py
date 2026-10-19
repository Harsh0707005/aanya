"""Em-dash and semicolon reduction (dossier §7.6 'genuine stylistic habits';
§5.7.5 is explicit that em-dash-as-tell is 'folklore with a plausible
mechanism and zero published validity', so this is CAPPED, not maximised —
it leaves keep_*_per_1000 of each in place). A dash or semicolon joining two
independent, sentence-like clauses becomes a full stop (second clause
capitalised); a dash whose right side is a dependent phrase becomes a comma.
Level floor: standard."""

from __future__ import annotations

import re

from ..textutil import capitalize_first, word_count
from ..changes import Change

_DASH_RE = re.compile(r"[—–]|(?<=\s)-(?=\s)")
_SEMI_RE = re.compile(r";")
_SUBJECT_HINT = re.compile(
    r"^[\"'“‘(]*(?:[Tt]he|[Tt]his|[Tt]hat|[Tt]hese|[Tt]hose|[Ii]t|[Ii]ts|[Tt]hey|[Ww]e|[Ii]|[Yy]ou|[Hh]e|[Ss]he|"
    r"[Tt]here|[Aa]n?|[Oo]ur|[Yy]our|[Mm]y|[Hh]is|[Hh]er|[Tt]heir|[Hh]ere|[Nn]ow||[A-Z])"
)


def _independent(clause: str) -> bool:
    c = clause.strip()
    return bool(c) and bool(_SUBJECT_HINT.match(c)) and word_count(c) >= 3


def apply(blocks, ctx):
    keep_dash = ctx.cap(ctx.param("punctuation", "keep_dashes_per_1000", 1.0))
    keep_semi = ctx.cap(ctx.param("punctuation", "keep_semicolons_per_1000", 1.0))
    dashes = sum(len(_DASH_RE.findall(b.text)) for b in blocks if b.kind in ("prose", "list"))
    semis = sum(len(_SEMI_RE.findall(b.text)) for b in blocks if b.kind in ("prose", "list"))

    for b in blocks:
        if b.kind not in ("prose", "list"):
            continue
        b.text, semis = _reduce_semicolons(b.text, semis, keep_semi, ctx)
        b.text, dashes = _reduce_dashes(b.text, dashes, keep_dash, ctx)
    return blocks


def _reduce_semicolons(text, count, keep, ctx):
    parked: list[str] = []
    while count > keep:
        m = _SEMI_RE.search(text)
        if not m:
            break
        left, right = text[:m.start()], text[m.start() + 1:]
        # the clause to the left is since the previous sentence end
        left_tail = re.split(r"(?<=[.!?])\s", left)[-1]
        if word_count(left_tail) >= 3 and _independent(right.lstrip()):
            text = left.rstrip() + ". " + capitalize_first(right.lstrip())
            ctx.record(Change("punctuation", m.start(), ";", ".",
                              "semicolon between independent clauses \u2192 full stop"))
            count -= 1
        else:
            # Park it so the loop advances; restored afterwards. The sentinel
            # must NOT contain the matched character — an earlier version put
            # the ';' back inside the marker and the loop found it forever (a
            # real hang on live LLM output).
            text = left + "\x00" + right
            parked.append(";")
    return _unpark(text, parked), count


def _reduce_dashes(text, count, keep, ctx):
    parked: list[str] = []
    while count > keep:
        m = _DASH_RE.search(text)
        if not m:
            break
        left, right = text[:m.start()], text[m.end():]
        left_tail = re.split(r"(?<=[.!?])\s", left)[-1]
        rstr = right.lstrip()
        if word_count(left_tail) >= 3 and _independent(rstr):
            text = left.rstrip() + ". " + capitalize_first(rstr)
            ctx.record(Change("punctuation", m.start(), "\u2014", ".",
                              "dash between independent clauses \u2192 full stop"))
            count -= 1
        elif word_count(left_tail) >= 3 and word_count(re.split(r"(?<=[.!?])\s", rstr)[0]) >= 2:
            text = left.rstrip() + ", " + rstr
            ctx.record(Change("punctuation", m.start(), "\u2014", ",", "dash \u2192 comma"))
            count -= 1
        else:
            # Park the EXACT original character (em dash, en dash or hyphen)
            # so it is restored byte-identically, never normalised.
            text = left + "\x00" + right
            parked.append(m.group(0))
    return _unpark(text, parked), count


def _unpark(text, parked):
    """Put each parked punctuation mark back, in order, where its NUL sentinel
    is. NUL is never matched by the dash/semicolon regexes, so the reduction
    loop always advances, and each mark returns as its original character."""
    it = iter(parked)
    return re.sub("\x00", lambda _m: next(it), text)
