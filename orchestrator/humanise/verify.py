"""Deterministic Stage-2 verification. Given the Stage-1 text (authoritative
content) and an LLM rewrite of it, decide mechanically whether the rewrite
preserved meaning well enough to use. NOT a second model's opinion — a
multiset comparison of the things that carry fact:

  protected spans   every code/inline-code/fenced/URL/path/number/date/
                    currency/percent/quote/citation/HTML span (from the same
                    mask used everywhere) must appear with the SAME multiset.
                    A dropped number, a changed URL, an altered quote, an
                    invented citation — all are caught here.
  names             the SET of name-like capitalised tokens must match — a
                    capitalised token whose lower-case form never occurs as an
                    ordinary word in either text (position-independent, since
                    the model reorders sentences; possessives folded). No name
                    added or dropped; fewer mentions (a pronoun) is allowed.
  negations         the count of negation markers must match: the model may
                    not silently flip a claim's polarity.

Returns (ok, reasons). ``ok`` is False if ANY check fails; the caller then
falls back to the Stage-1 text and records the reasons.
"""

from __future__ import annotations

import collections

from . import masking
from . import config as _cfg
from . import textutil as tu


def verify(stage1_text: str, llm_text: str) -> tuple[bool, list[str]]:
    rules = _cfg.load_rules()
    stop = set(rules["entity_stoplist"]["words"])
    neg = set(rules["negation_words"])
    reasons: list[str] = []

    m1, m2 = masking.mask(stage1_text), masking.mask(llm_text)

    # 1. protected spans — exact multiset
    s1 = collections.Counter(m1.spans)
    s2 = collections.Counter(m2.spans)
    if s1 != s2:
        lost = list((s1 - s2).elements())
        added = list((s2 - s1).elements())
        if lost:
            reasons.append(f"protected spans dropped/changed: {lost[:6]}")
        if added:
            reasons.append(f"protected spans invented/changed: {added[:6]}")

    # 2. names — position-independent (the model reorders sentences freely)
    n1, n2 = tu.name_sets(m1.text, m2.text, stop)
    if n1 != n2:
        dropped = sorted(n1 - n2)
        invented = sorted(n2 - n1)
        if dropped:
            reasons.append(f"names dropped: {dropped[:6]}")
        if invented:
            reasons.append(f"names invented: {invented[:6]}")

    # 3. negations — polarity preserved
    n1 = tu.negation_count(m1.text, neg)
    n2 = tu.negation_count(m2.text, neg)
    if n1 != n2:
        reasons.append(f"negation count changed {n1}->{n2} (a claim may have been flipped)")

    return (not reasons), reasons
