"""Small, shared text helpers: tokens, case handling, and the deterministic
invariant extractors (entities, numerals, negations) used by the tests, the
metrics, and the Stage 2 verifier. Pure functions, stdlib only."""

from __future__ import annotations

import re

PLACEHOLDER_RE = re.compile("(\\d+)")
# A "word" for counting purposes: a run of letters/digits/apostrophes/hyphens,
# or one protected-span placeholder (which stands for one token).
WORD_RE = re.compile("\\d+|[A-Za-z0-9À-ɏ]+(?:['’\\-][A-Za-z0-9À-ɏ]+)*")
CAP_TOKEN_RE = re.compile(r"\b[A-Z][a-zA-Z0-9\-']*[a-zA-Z0-9]\b|\b[A-Z]\b")
NUMERAL_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
CONTRACTION_RE = re.compile(r"\b[A-Za-z]+(?:'|’)(?:t|s|re|ve|ll|d|m)\b", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def words(text: str) -> list[str]:
    return WORD_RE.findall(text)


def word_count(text: str) -> int:
    return len(WORD_RE.findall(text))


def is_placeholder(token: str) -> bool:
    return bool(PLACEHOLDER_RE.fullmatch(token))


def capitalize_first(text: str) -> str:
    """Upper-case the first letter of ``text`` without touching anything else
    (never a placeholder — those are byte-protected)."""
    for i, ch in enumerate(text):
        if ch == "":
            return text
        if ch.isalpha():
            return text[:i] + ch.upper() + text[i + 1:]
        if not ch.isspace() and ch not in "\"'(*_[":
            return text
    return text


def lowercase_first(text: str) -> str:
    for i, ch in enumerate(text):
        if ch == "":
            return text
        if ch.isalpha():
            return text[:i] + ch.lower() + text[i + 1:]
        if not ch.isspace() and ch not in "\"'(*_[":
            return text
    return text


def match_case(source: str, replacement: str) -> str:
    """Give ``replacement`` the capitalisation shape of ``source``: all-caps
    stays all-caps, an initial capital is kept, otherwise lower-case."""
    if source.isupper() and len(source) > 1:
        return replacement.upper()
    if source[:1].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement


def is_all_caps_token(token: str) -> bool:
    letters = [c for c in token if c.isalpha()]
    return len(letters) >= 2 and all(c.isupper() for c in letters)


def entity_tokens(text: str, stoplist: set[str]) -> list[str]:
    """Capitalised tokens that look like names, lower-cased, in order.

    Position-independent on purpose: a rule that deletes a leading transition
    or splits a sentence moves ordinary words to sentence-initial position,
    and that must not read as a name appearing or vanishing. So instead of
    "non-initial capitalised words" the extractor takes every capitalised
    token and drops those in the stoplist (function words, pronouns,
    transitions, common sentence openers). Placeholders are skipped (their
    contents are protected byte-for-byte anyway)."""
    plain = PLACEHOLDER_RE.sub(" ", text)
    out = []
    for m in CAP_TOKEN_RE.finditer(plain):
        tok = m.group(0)
        # A capitalised word at a SENTENCE START is not, on its own, evidence
        # of a name: rules legitimately move an ordinary word to sentence-
        # initial position (a deleted transition, a sentence split) and
        # capitalise it. Excluding sentence-initial caps on BOTH sides keeps
        # the comparison symmetric, so such a move never reads as a name
        # appearing or vanishing. A genuine name almost always also occurs
        # mid-sentence; if it only ever occurs sentence-initially it is
        # excluded identically before and after, so equality still holds.
        before = plain[:m.start()].rstrip()
        gap = plain[len(before):m.start()]
        if (not before or "\n" in gap or before[-1] in ".!?:" or before[-1] in "—–"
                or before[-1] in ">|*"):
            continue  # sentence-, line- or paragraph-initial: not a name on its own
        low = tok.lower().replace("’", "'")
        if low in stoplist:
            continue
        out.append(low)
    return out


def numeral_tokens(text: str) -> list[str]:
    return NUMERAL_RE.findall(PLACEHOLDER_RE.sub(" ", text))


def negation_count(text: str, negation_words: set[str]) -> int:
    plain = PLACEHOLDER_RE.sub(" ", text).lower().replace("’", "'")
    n = len(re.findall(r"n't\b", plain))
    for tok in re.findall(r"[a-z']+", plain):
        if tok in negation_words:
            n += 1
    return n


def normalise_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


_POSSESSIVE_RE = re.compile(r"(?:'|’)s?$")


def name_sets(text_a: str, text_b: str, stoplist: set[str]) -> tuple[set[str], set[str]]:
    """Position-INDEPENDENT name sets for comparing an original against a free
    rewrite (the Stage-2 verifier). ``entity_tokens`` excludes sentence-initial
    capitals because the deterministic rules only ever move words to a sentence
    start; a language model reorders whole sentences, so that heuristic
    misfires ("psycholinguistics—Snowdon" would hide Snowdon).

    A capitalised token counts as a NAME when, across BOTH texts together:
      - its lower-case form never occurs as an ordinary lower-case word, and
      - it occurs capitalised in a mid-sentence position at least once
        (after anything other than . ! ? or a line start).
    Names ("Snowdon", "Nifty") satisfy both. A verb or noun the model placed at
    a sentence start ("Implementing…", "Being…") fails the second test and is
    ignored. Possessives are folded ("Snowdon's" == "Snowdon"). Sets, not
    multisets: mentioning a name fewer times (a pronoun) is a legitimate edit;
    dropping or inventing one is not. Known limit: a name that appears ONLY at
    sentence starts cannot be told from an ordinary word and is not checked."""
    plain_a = PLACEHOLDER_RE.sub(" ", text_a)
    plain_b = PLACEHOLDER_RE.sub(" ", text_b)
    vocab = {w.lower() for w in WORD_RE.findall(plain_a + " " + plain_b) if w[:1].islower()}

    def _norm(tok: str) -> str:
        return _POSSESSIVE_RE.sub("", tok.lower().replace("’", "'"))

    def _mid_sentence(plain: str, m) -> bool:
        before = plain[:m.start()].rstrip()
        gap = plain[len(before):m.start()]
        return bool(before) and "\n" not in gap and before[-1] not in ".!?"

    mid: set[str] = set()
    for plain in (plain_a, plain_b):
        for m in CAP_TOKEN_RE.finditer(plain):
            if _mid_sentence(plain, m):
                mid.add(_norm(m.group(0)))

    def _names(plain: str) -> set[str]:
        out = set()
        for m in CAP_TOKEN_RE.finditer(plain):
            low = _norm(m.group(0))
            if not low or low in stoplist or low in vocab or low not in mid:
                continue
            out.add(low)
        return out

    return _names(plain_a), _names(plain_b)
