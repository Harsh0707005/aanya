"""Protected-span masking.

Runs BEFORE every rule and is undone byte-exactly AFTER them. Anything whose
bytes carry meaning that no rule may touch — code, URLs, paths, numbers,
dates, currency, percentages, quoted material, citation markers, HTML,
front-matter, link destinations, table rows — is replaced by an opaque
placeholder token (private-use characters around an index) that no rule
pattern can match, and that the sentence splitter and word counter treat as
one word. ``Masked.restore()`` puts the original bytes back.

The same mask is what lets Stage 2 (the optional LLM pass) hand the model a
text in which every protected span is already a token it must echo verbatim,
so "did the model change a number" becomes a multiset comparison of
placeholders instead of an opinion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"

# Order matters: outer/larger structures first so inner content is swallowed
# whole (a URL inside a fenced block is part of the block, not a second span).
_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("front_matter", re.compile(r"\A---[ \t]*\n.*?\n---[ \t]*(?:\n|\Z)", re.DOTALL)),
    ("fence", re.compile(r"^(```|~~~)[^\n]*\n.*?^\1[ \t]*$", re.DOTALL | re.MULTILINE)),
    ("html_comment", re.compile(r"<!--.*?-->", re.DOTALL)),
    ("html_tag", re.compile(r"</?[A-Za-z][A-Za-z0-9\-]*(?:\s[^<>]*)?/?>")),
    ("table_row", re.compile(r"^[ \t]*\|[^\n]*$", re.MULTILINE)),
    ("inline_code", re.compile(r"`[^`\n]+`")),
    ("link_dest", re.compile(r"\]\([^)\n]*\)")),
    ("url", re.compile(r"(?:https?://|ftp://|www\.)[^\s<>()\[\]\"']+")),
    ("email", re.compile(r"\b[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+\b")),
    ("handle", re.compile(r"(?<![\w])@[A-Za-z0-9_.]{2,}")),
    ("doi", re.compile(r"(?:doi:\s*)?\b10\.\d{4,9}/[^\s\"<>]+", re.IGNORECASE)),
    ("arxiv", re.compile(r"\barXiv:\s*\d{4}\.\d{4,5}(?:v\d+)?\b", re.IGNORECASE)),
    ("citation_num", re.compile(r"\[\d+(?:\s*[,–\-]\s*\d+)*\]")),
    ("citation_author", re.compile(
        r"\((?:[A-Z][A-Za-z\-']+(?:\s(?:and|&)\s[A-Z][A-Za-z\-']+)?(?:\set\sal\.?)?,?\s(?:19|20)\d{2}[a-z]?"
        r"(?:[;,]\s*[A-Z][A-Za-z\-']+(?:\s(?:and|&)\s[A-Z][A-Za-z\-']+)?(?:\set\sal\.?)?,?\s(?:19|20)\d{2}[a-z]?)*)\)")),
    ("path_win", re.compile(r"\b[A-Za-z]:\\[^\s\"'<>|]+")),
    ("path", re.compile(r"(?<![\w/])(?:~|\.{1,2})?/(?:[\w.\-]+/)*[\w.\-]+(?:/)?(?![\w/])")),
    ("path_rel", re.compile(r"\b[\w.\-]+(?:/[\w.\-]+)+\b")),
    ("quote", re.compile(r"\"[^\"\n]{2,}\"|“[^”\n]{2,}”")),
    ("datetime_iso", re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+\-]\d{2}:?\d{2})?)?\b")),
    ("date_dmy", re.compile(r"\b\d{1,2}(?:st|nd|rd|th)?\s+" + _MONTH + r",?\s+\d{4}\b")),
    ("date_mdy", re.compile(r"\b" + _MONTH + r"\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b")),
    ("date_my", re.compile(r"\b" + _MONTH + r"\s+\d{4}\b")),
    ("date_slash", re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b")),
    ("time", re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?[aApP]\.?[mM]\.?)?\b")),
    ("currency", re.compile(
        r"(?:[$₹€£¥]|\b(?:USD|EUR|GBP|INR|Rs\.?)\s?)\s?\d[\d,]*(?:\.\d+)?"
        r"(?:\s?(?:lakh|crore|k|K|m|M|bn|million|billion|thousand))?\b")),
    ("number_unit", re.compile(
        r"\b\d[\d,]*(?:\.\d+)?\s?(?:%|percent|per cent|lakh|crore|million|billion|thousand|x|×|k|K|M|GB|MB|KB|TB|ms|s|sec|secs|seconds?"
        r"|min|mins|minutes?|h|hr|hrs|hours?|days?|weeks?|months?|years?|kg|g|km|cm|mm|m|mi|px|pt|fps|rpm|mph|kmh|°[CF]?)(?![\w])")),
    ("version", re.compile(r"\bv?\d+(?:\.\d+){1,3}\b")),
    ("number", re.compile(r"(?<![\w.])\d(?:[\d,]*\d)?(?:\.\d+)?(?:st|nd|rd|th)?(?![\w.,])")),
    ("number_tail", re.compile(r"\b\d+(?:\.\d+)?\b")),
]

PLACEHOLDER_RE = re.compile("(\\d+)")


def placeholder(index: int) -> str:
    return f"{index}"


@dataclass
class Masked:
    text: str
    spans: list[str] = field(default_factory=list)
    kinds: list[str] = field(default_factory=list)

    def restore(self, text: str | None = None) -> str:
        src = self.text if text is None else text
        spans = self.spans

        def _sub(m: re.Match) -> str:
            i = int(m.group(1))
            return spans[i] if 0 <= i < len(spans) else m.group(0)

        return PLACEHOLDER_RE.sub(_sub, src)

    def multiset(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for s in self.spans:
            out[s] = out.get(s, 0) + 1
        return out


_MARKDOWN_ONLY_KINDS = {"front_matter", "fence", "table_row", "link_dest"}


def mask(text: str, markdown: bool = True) -> Masked:
    """Replace every protected span in ``text`` with a placeholder."""
    spans: list[str] = []
    kinds: list[str] = []
    work = text

    for kind, pattern in _PATTERNS:
        if not markdown and kind in _MARKDOWN_ONLY_KINDS:
            continue
        def _sub(m: re.Match, kind=kind) -> str:
            s = m.group(0)
            # The digits of an existing placeholder are not a number.
            if m.start() > 0 and m.string[m.start() - 1] == "" and m.end() < len(m.string) and m.string[m.end()] == "":
                return s
            if "" in s:
                # Never nest: a match that already swallowed a placeholder
                # (e.g. a quote around a masked number) is still protected as
                # a whole, but we keep the earlier span tokens intact by
                # restoring them inside the stored span.
                s = Masked(s, spans).restore()
            spans.append(s)
            kinds.append(kind)
            return placeholder(len(spans) - 1)

        work = pattern.sub(_sub, work)

    masked = Masked(work, spans, kinds)
    assert masked.restore() == text, "mask/restore must be byte-exact"
    return masked


def placeholders_in(text: str) -> list[int]:
    return [int(m.group(1)) for m in PLACEHOLDER_RE.finditer(text)]


def placeholder_multiset(text: str) -> dict[int, int]:
    out: dict[int, int] = {}
    for i in placeholders_in(text):
        out[i] = out.get(i, 0) + 1
    return out
