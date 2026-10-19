"""Sentence-length variance injection (dossier §7.2: variance within a
document is the human signal; the feature is directly controllable, so this
is a readability edit, not an evasion claim). Two moves, both grammar-safe
and both seeded so variance is injected deliberately rather than everywhere
at once:

  SPLIT a long sentence (>= split_min_words) at a coordinating ' and/but/so '
  or ', which/who ' boundary, but ONLY when the right side is independently
  grammatical — an explicit subject after a coordinator, or a relative
  pronoun with a single unambiguous antecedent and number agreement. The
  coordinator is dropped on a clean clause split; the relative pronoun
  becomes the antecedent's pronoun.

  JOIN two adjacent very short sentences (both < join_max_words) when the
  second opens with a pronoun/'It', into one comma-joined sentence.

Level floor: heavy. Capped by split_max_per_1000 / join_max_per_1000, and the
seeded RNG is used to pick WHICH eligible boundaries fire so the resulting
spread approaches target_stdev instead of flattening the other way."""

from __future__ import annotations

import re

from ..segment import split_sentences, join_sentences, Sentence
import hashlib

from ..textutil import capitalize_first, lowercase_first, word_count
from ..changes import Change

# Comma REQUIRED before the coordinator: ", and"/", but"/", so" marks clause
# coordination, whereas a bare "X and Y" is usually phrase coordination with
# a SHARED verb ("a build chain and a JS framework would've been overhead")
# that a split would corrupt. Requiring the comma protects meaning.
_COORD_RE = re.compile(r",\s+(and|but|so)\s+(?=\S)")
_SUBJECT_RE = re.compile(
    r"^(?:the|this|that|these|those|it|its|they|we|i|you|he|she|there|an?|our|your|my|his|her|their||[A-Z])\b",
    re.IGNORECASE,
)


def _right_independent(right: str) -> bool:
    return bool(_SUBJECT_RE.match(right.strip())) and word_count(right) >= 4


_VERB_HINT = None


def _has_finite_verb(clause: str) -> bool:
    """True when the clause contains a finite-verb marker, so the LEFT side of
    a coordinator split is itself a complete clause and not a dangling noun
    phrase. Uses the shared verb_markers list from rules.json via the ctx-free
    cache set in apply()."""
    toks = {w.lower() for w in re.findall(r"[A-Za-z']+", clause)}
    return bool(_VERB_HINT and (toks & _VERB_HINT))


def apply(blocks, ctx):
    global _VERB_HINT
    _VERB_HINT = set(ctx.rules["verb_markers"])
    abbr = set(ctx.rules["abbreviations"])
    split_min = ctx.param("sentences", "split_min_words", 24)
    join_max = ctx.param("sentences", "join_max_words", 10)
    split_cap = ctx.cap(ctx.param("sentences", "split_max_per_1000", 6.0))
    join_cap = ctx.cap(ctx.param("sentences", "join_max_per_1000", 3.0))
    splits = joins = 0

    for b in blocks:
        if b.kind != "prose":
            continue
        sents = split_sentences(b.text, abbr)

        # SPLIT pass
        new_sents = []
        for s in sents:
            if splits < split_cap and word_count(s.text) >= split_min:
                done = _try_split(s, ctx)
                if done:
                    splits += 1
                    new_sents.extend(done)
                    continue
            new_sents.append(s)
        sents = new_sents

        # JOIN pass (seeded choice among eligible adjacent pairs)
        if joins < join_cap:
            i = 0
            out = []
            while i < len(sents):
                # Both halves short, AND the merged sentence at least join_max
                # words — so the result is no longer a join candidate and a
                # second pass cannot chain it onto the next short sentence.
                if (joins < join_cap and i + 1 < len(sents)
                        and word_count(sents[i].text) < join_max
                        and word_count(sents[i + 1].text) < join_max
                        and word_count(sents[i].text) + word_count(sents[i + 1].text) >= join_max
                        and sents[i].sep.strip() == ""
                        and _SUBJECT_RE.match(sents[i + 1].text.strip())
                        and _join_choice(sents[i].text, sents[i + 1].text)):
                    merged = _join(sents[i], sents[i + 1], ctx)
                    out.append(merged)
                    joins += 1
                    i += 2
                    continue
                out.append(sents[i])
                i += 1
            sents = out

        b.text = join_sentences(sents)
    return blocks


def _join_choice(a: str, b: str) -> bool:
    """Deterministic, pass-stable decision to join a short pair. A plain
    sequential RNG is NOT pass-stable here: the pipeline re-seeds from the
    text, so pass 1 and pass 2 see different RNG streams and disagree, which
    breaks idempotency. Hashing the pair's own content instead means the same
    pair always gets the same verdict; a pair left unjoined stays unjoined on
    re-run, and a joined pair no longer matches, so the rule is a fixed point.
    ~55%% of eligible pairs fire."""
    h = hashlib.sha256((a + "\x00" + b).encode("utf-8")).digest()[0]
    return h < 140


def _try_split(s: Sentence, ctx):
    text = s.text
    lead = text[: len(text) - len(text.lstrip())]
    body = text.lstrip()
    # prefer a coordinator split; collect candidate boundaries
    # Coordinator splits only. Relative-clause splitting ("X, which …") was
    # DELIBERATELY DROPPED: pronominalising the antecedent cannot be done
    # safely in general ("first, who are the typical subjects" has no nominal
    # antecedent), and getting it wrong rewrites meaning — the one thing this
    # pass must never do. See docs/humanise.md.
    cands = [(m.start(), m.end(), "coord", m.group(1)) for m in _COORD_RE.finditer(body)]
    cands.sort()
    for start, end, kind, word in cands:
        left = body[:start].rstrip()
        right = body[end:]
        if word_count(left) < 6 or word_count(right) < 4:
            continue
        if kind == "coord" and _right_independent(right) and _has_finite_verb(left):
            first = Sentence(lead + left + ".", " ")
            second = Sentence(capitalize_first(right), s.sep)
            ctx.record(Change("sentences", 0, s.text[:50], (first.text + " " + second.text)[:60],
                              f"split at coordinator '{word}'"))
            return [first, second]
    return None




def _join(a: Sentence, b: Sentence, ctx):
    left = a.text.rstrip()
    left = re.sub(r"[.;]$", "", left)
    right = lowercase_first(b.text.strip()) if not b.text.strip().startswith("I ") else b.text.strip()
    merged = Sentence(left + ", " + right, b.sep)
    ctx.record(Change("sentences", 0, (a.text + " " + b.text)[:50], merged.text[:60], "joined short adjacent sentences"))
    return merged
