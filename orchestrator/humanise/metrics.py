"""Before/after metrics over MASKED text, with byte-exact masking so a
number or URL counts as one token and is never split. Everything here is a
pure function of the input string. See docs/humanise.md for which signals
the dossier supports strongly vs weakly.

Reported signals:
  sentence-length mean/stdev and burstiness (mean |Δ| of consecutive
    sentence lengths) — dossier §7.2, flagged there as a weak isolated
    feature; reported for transparency, never as a detector.
  length histogram in 5-word buckets.
  paragraph-length variance (coefficient of variation).
  AI-lexicon density /1000 words — §5.7.2.
  generic-transition density /1000 — §7.7.
  em-dash + semicolon density /1000 — §7.6.
  contraction rate per 1000 words — §7.6/§7.7.
  repeated sentence-opener rate (share of adjacent sentence pairs sharing
    their first two words) — §5.7.3.
  triadic-list rate /1000.
  TTR and MTLD — §7.3: TTR is length-dependent, MTLD is its length-robust
    companion, so both are reported.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from . import masking
from .segment import parse_blocks, split_sentences
from . import config as _cfg
from .textutil import words, word_count, CONTRACTION_RE

_DASH_RE = re.compile(r"[—–]|(?<=\s)-(?=\s)")
_SEMI_RE = re.compile(r";")
_TRICOLON_RE = re.compile(
    r"\b[\w]+(?:\s+[\w]+){0,2},\s+[\w]+(?:\s+[\w]+){0,2},?\s+(?:and|or)\s+[\w]+",
    re.IGNORECASE,
)


@dataclass
class Metrics:
    word_count: int = 0
    sentence_count: int = 0
    sentence_mean: float = 0.0
    sentence_stdev: float = 0.0
    burstiness: float = 0.0
    length_histogram: dict = field(default_factory=dict)
    paragraph_count: int = 0
    paragraph_mean: float = 0.0
    paragraph_cv: float = 0.0
    ai_lexicon_per_1000: float = 0.0
    transition_per_1000: float = 0.0
    dash_semicolon_per_1000: float = 0.0
    contraction_per_1000: float = 0.0
    repeated_opener_rate: float = 0.0
    triadic_per_1000: float = 0.0
    ttr: float = 0.0
    mtld: float = 0.0

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def _per_1000(n, total):
    return round(n * 1000.0 / total, 3) if total else 0.0


def _sentence_lengths(masked_text, abbr, _MD=True):
    lengths = []
    for b in parse_blocks(masked_text, _MD):
        if b.kind not in ("prose", "list", "heading"):
            continue
        for s in split_sentences(b.text, abbr):
            wc = word_count(s.text)
            if wc:
                lengths.append(wc)
    return lengths


def _sentence_first_bigrams(masked_text, abbr, _MD=True):
    out = []
    for b in parse_blocks(masked_text, _MD):
        if b.kind not in ("prose", "list"):
            continue
        for s in split_sentences(b.text, abbr):
            toks = [w.lower() for w in words(s.text)[:2]]
            if len(toks) == 2:
                out.append(tuple(toks))
    return out


def _mtld(tokens, threshold=0.72):
    """McCarthy & Jarvis MTLD, length-robust lexical diversity. Mean of the
    forward and backward factor passes."""
    if len(tokens) < 10:
        return 0.0

    def _pass(seq):
        factors = 0.0
        types = set()
        count = 0
        for t in seq:
            count += 1
            types.add(t)
            ttr = len(types) / count
            if ttr <= threshold:
                factors += 1
                types = set()
                count = 0
        if count > 0:
            ttr = len(types) / count
            if (1 - threshold) != 0:
                factors += (1 - ttr) / (1 - threshold)
        return len(seq) / factors if factors else len(seq)

    low = [t.lower() for t in tokens]
    return round((_pass(low) + _pass(low[::-1])) / 2.0, 2)


def analyse(text: str, markdown: bool = True) -> Metrics:
    rules = _cfg.load_rules()
    abbr = set(rules["abbreviations"])
    masked = masking.mask(text, markdown=markdown)
    mt = masked.text
    _MD = markdown

    toks = words(mt)
    wc = len(toks)
    m = Metrics(word_count=wc)
    if wc == 0:
        return m

    lengths = _sentence_lengths(mt, abbr, markdown)
    m.sentence_count = len(lengths)
    if lengths:
        m.sentence_mean = round(sum(lengths) / len(lengths), 2)
        if len(lengths) > 1:
            var = sum((x - m.sentence_mean) ** 2 for x in lengths) / (len(lengths) - 1)
            m.sentence_stdev = round(math.sqrt(var), 2)
            diffs = [abs(lengths[i + 1] - lengths[i]) for i in range(len(lengths) - 1)]
            m.burstiness = round(sum(diffs) / len(diffs), 2)
        hist = {}
        for x in lengths:
            bucket = (x // 5) * 5
            key = f"{bucket}-{bucket+4}"
            hist[key] = hist.get(key, 0) + 1
        m.length_histogram = dict(sorted(hist.items(), key=lambda kv: int(kv[0].split("-")[0])))

    para_lengths = [word_count(b.text) for b in parse_blocks(mt, _MD) if b.kind == "prose" and word_count(b.text)]
    m.paragraph_count = len(para_lengths)
    if para_lengths:
        m.paragraph_mean = round(sum(para_lengths) / len(para_lengths), 2)
        if len(para_lengths) > 1 and m.paragraph_mean:
            pvar = sum((x - m.paragraph_mean) ** 2 for x in para_lengths) / (len(para_lengths) - 1)
            m.paragraph_cv = round(math.sqrt(pvar) / m.paragraph_mean, 3)

    # lexicon density: count phrase matches on the masked text
    from .rules.lexicon import _compiled as _lex_compiled

    lex_pat, _ = _lex_compiled(rules)
    m.ai_lexicon_per_1000 = _per_1000(len(lex_pat.findall(mt)), wc)

    # transitions: sentence-initial generic markers
    from .rules.transitions import _compiled as _tr_compiled

    del_re, _swap_re, _swaps = _tr_compiled(rules)
    tr_count = 0
    for b in parse_blocks(mt, _MD):
        if b.kind in ("prose", "list"):
            for s in split_sentences(b.text, abbr):
                if del_re.match(s.text):
                    tr_count += 1
    m.transition_per_1000 = _per_1000(tr_count, wc)

    m.dash_semicolon_per_1000 = _per_1000(len(_DASH_RE.findall(mt)) + len(_SEMI_RE.findall(mt)), wc)
    m.contraction_per_1000 = _per_1000(len(CONTRACTION_RE.findall(mt)), wc)
    m.triadic_per_1000 = _per_1000(len(_TRICOLON_RE.findall(mt)), wc)

    bigrams = _sentence_first_bigrams(mt, abbr, markdown)
    if len(bigrams) > 1:
        reps = sum(1 for i in range(len(bigrams) - 1) if bigrams[i] == bigrams[i + 1])
        m.repeated_opener_rate = round(reps / (len(bigrams) - 1), 3)

    m.ttr = round(len(set(t.lower() for t in toks)) / wc, 3)
    m.mtld = _mtld(toks)
    return m
