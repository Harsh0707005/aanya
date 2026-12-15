"""The automatic cleanup pass: what aanya writes is tidied before it is shown
or sent, with no model call.

This is the conservative subset of Stage 1 (see docs/humanise.md). It runs on
every final reply and on prose that leaves through a tool (an email body, a
post, a document), so it only uses rules that cannot change what a sentence
says:

  typography    curly quotes -> straight, odd spaces -> plain, zero-width removed
  lexicon       the stock words and phrases, minus the ones that are also
                technical terms ("robust regression", "pivotal trial")
  punctuation   em/en dashes and semicolons thinned to a low density
  transitions   sentence-opening "Moreover," / "Furthermore," thinned

Left to the prompt and to the explicit `humanise` tool, on purpose: dropping
whole sentences (boilerplate), replacing a repeated name with a pronoun
(openers), contractions (the rule turned "Can we have a call" into "Can
we've a call" on a real email), and every restructuring rule. Those can go wrong in ways a silent
pass must not.

Protected spans (code, URLs, numbers, dates, quotes, names, tables, HTML tags)
come back byte for byte; that is the masking layer's guarantee, tested in
tools/tests/test_humanise.py.

`AANYA_HUMANISE_OUTPUT`: `all` (default) | `replies` | `off`.
It fails open: any error returns the text unchanged.
"""

from __future__ import annotations

import copy
import os
import re
from functools import lru_cache

_ENV = "AANYA_HUMANISE_OUTPUT"
_RULES_ON = {"typography", "lexicon", "punctuation", "transitions"}

# Stock words that are also terms of art. A silent pass must not turn "robust
# standard errors" into "reliable standard errors".
_AMBIGUOUS = re.compile(
    r"^(robust|seamless(ly)?|intricate|intricacies|pivotal|paramount|crucial|myriad|"
    r"bolster(s|ed|ing)?|harness(es|ing)? the)$",
    re.IGNORECASE,
)

# Argument names that hold prose written for a person to read.
_PROSE_KEYS = {
    "body", "text", "message", "content", "html", "html_body", "message_body",
    "caption", "comment", "description", "note", "reply", "summary", "bio",
    "email_body", "plain_body",
}
# Short one-line fields: only cleaned when they carry a dash or a curly quote.
_LINE_KEYS = {"subject", "title", "headline"}
_MIN_CHARS = 60
_MIN_WORDS = 10
_MAX_CHARS = 60_000


def mode() -> str:
    raw = (os.environ.get(_ENV) or "all").strip().lower()
    if raw in ("0", "off", "false", "no", "none"):
        return "off"
    if raw in ("replies", "reply"):
        return "replies"
    return "all"


@lru_cache(maxsize=1)
def _rules() -> dict:
    from . import config as _cfg

    rules = copy.deepcopy(_cfg.load_rules())
    rules["lexicon"] = {k: v for k, v in rules["lexicon"].items() if not _AMBIGUOUS.match(k)}
    # No dashes at all here: a short message would otherwise keep its one.
    rules["rules"]["punctuation"]["keep_dashes_per_1000"] = 0.0
    return rules


_RANGE = re.compile(
    r"([\d%](?:\s?(?:am|pm|AM|PM))?)\s?[\u2013\u2014]\s?(?=[$\u20b9\u20ac\u00a3]?\d)"
)


def polish(text: str) -> str:
    """The cleaned text, or `text` itself when there is nothing to do or
    anything goes wrong."""
    if not isinstance(text, str) or len(text) < 2 or len(text) > _MAX_CHARS:
        return text
    try:
        from .pipeline import _run_stage1

        # A range of numbers, amounts or times keeps its meaning only as a
        # range. Done first: the dash rules below treated "$270-280" written
        # with a long dash as a sentence break and produced "$270. 280".
        parts = _KEEP.split(text)            # code, links and table rows are left as written
        for i in range(0, len(parts), 2):
            if parts[i]:
                parts[i] = _SPAN.sub(r"\1\2-", _RANGE.sub(r"\1-", parts[i]))
        text = "".join(p for p in parts if p is not None)
        out, _ctx, _masked = _run_stage1(text, "standard", 0, _RULES_ON, _rules(), True)
    except Exception:
        return text
    if not isinstance(out, str) or not out.strip():
        return text
    try:
        return _sweep_dashes(out)
    except Exception:
        return out


# Stage 1 thins dashes to a density, which always leaves one in a short text.
# This removes the rest. Code, links and table rows are left alone.
_KEEP = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]*`|https?://\S+|^[ \t]*\|[^\n]*$)", re.DOTALL | re.MULTILINE)
_NUM_RANGE = re.compile(r"(?<=\d)\s?[\u2013\u2014]\s?(?=\d)")
_DASH = re.compile(r"\s*[\u2014\u2013]\s*|\s+--\s+")


# "Mon - Fri", "Jan - Dec 2026", "9am - 5pm": a span, not a pause.
_SPAN_WORD = (r"(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun|jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
              r"|\d{1,2}(?::\d{2})?\s?[ap]\.?m\.?|\d{1,2}(?:st|nd|rd|th)?\s[a-z]{3,9}|[a-z]")
_SPAN = re.compile(rf"\b({_SPAN_WORD})((?:\s\d{{1,4}})?)\s?[\u2013\u2014]\s?(?=(?:{_SPAN_WORD})\b)", re.IGNORECASE)


def _sweep_line(line: str, after_kept: bool = False) -> str:
    """`after_kept`: this text continues a line right after a link or code
    span, so a dash at its very start joins two parts of one sentence."""
    line = _SPAN.sub(r"\1\2-", _NUM_RANGE.sub("-", line))
    out, pos = [], 0
    for m in _DASH.finditer(line):
        before, after = line[pos:m.start()], line[m.end():]
        out.append(before)
        head = (line[:m.start()]).lstrip(" \t-*+>#0123456789.)")
        if after_kept and pos == 0 and not before.strip() and after.strip():
            sep = ", "            # "see https://x.y — it is live"
        elif not before.strip() or not after.strip():
            sep = "," if before.strip() else ""   # "Thanks -" at a line end
        elif len(head.split()) <= 4 and not re.search(r"[,.;:!?]", head):
            sep = ": "            # a short label: "Step two: restart"
        else:
            sep = ", "
        out.append(sep)
        pos = m.end()
    out.append(line[pos:])
    return "".join(out)


# "**Done:** the client is live" -> "Done: the client is live". A bold label
# opening a paragraph or list item is the most report-like habit in a reply;
# the words stay, the emphasis goes. Bold inside a sentence is left alone.
_BOLD_LEADIN = re.compile(r"^([ \t]*(?:[-*+]|\d+[.)])?[ \t]*)\*\*([^*\n]{1,60}?)(:?)\*\*(:?)(?=\s)", re.MULTILINE)


def _debold(m: "re.Match") -> str:
    if not (m.group(3) or m.group(4)):          # only labels: bold text that ends in a colon
        return m.group(0)
    return f"{m.group(1)}{m.group(2)}:"


def _sweep_dashes(text: str) -> str:
    dashes = "\u2014" in text or "\u2013" in text or " -- " in text
    if not dashes and "**" not in text:
        return text
    parts = _KEEP.split(text)
    for i in range(0, len(parts), 2):          # odd indexes are protected spans
        if parts[i] is None:
            continue
        if dashes:
            lines = parts[i].split("\n")
            parts[i] = "\n".join(_sweep_line(ln, after_kept=(i > 0 and n == 0)) for n, ln in enumerate(lines))
        if "**" in parts[i]:
            parts[i] = _BOLD_LEADIN.sub(_debold, parts[i])
            if len(parts) == 1:                # no code or links: a lone mark has no partner anywhere
                parts[i] = "\n".join("".join(ln.rsplit("**", 1)) if ln.count("**") == 1 else ln for ln in parts[i].split("\n"))
    return "".join(p for p in parts if p is not None)


def polish_reply(text: str) -> str:
    """A final answer on its way to the person."""
    if mode() == "off":
        return text
    return polish(text)


def polish_short(text):
    """Any other words of hers the person reads: a progress note beside a
    step, a helper's update, a question card and its options, a task's title.
    The same cleanup as a reply (straight quotes, no dashes, stock words
    out). These are a line or two, so without it they were the last place her
    text still read as machine-written. Anything that is not a non-empty
    string comes back unchanged."""
    if not isinstance(text, str) or not text.strip() or mode() == "off":
        return text
    lead = text[: len(text) - len(text.lstrip())]
    tail = text[len(text.rstrip()):]
    out = polish(text.strip())
    if not isinstance(out, str) or not out.strip():
        return text
    try:
        out = _sweep_short(out)
    except Exception:
        pass
    return lead + out.strip() + tail


_CURLY = {"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'", "\u2026": "..."}
_SEMI = re.compile(r";\s+([a-zA-Z])")


def _sweep_short(text: str) -> str:
    """What the density-based rules leave behind in a line or two: curly
    quotes, the ellipsis character, and a semicolon joining two clauses
    (made two sentences). Code and links are left alone."""
    parts = _KEEP.split(text)
    for i in range(0, len(parts), 2):          # even slots are prose, odd are kept spans
        chunk = parts[i]
        for bad, good in _CURLY.items():
            chunk = chunk.replace(bad, good)
        chunk = _SEMI.sub(lambda m: ". " + m.group(1).upper(), chunk)
        parts[i] = chunk
    return "".join(parts)


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def _is_prose(value: str) -> bool:
    if len(value) < _MIN_CHARS or len(value) > _MAX_CHARS:
        return False
    return len(value.split()) >= _MIN_WORDS


def polish_outgoing(args, request: str | None = None):
    """Clean the prose inside a tool call's arguments (an email body, a post,
    a document) and return the arguments, changed in place where needed.

    Words the person gave themselves are never touched: a string that appears
    in the run's own request is left exactly as it is."""
    if mode() != "all":
        return args
    asked = _squash(request or "")

    def fix(value: str) -> str:
        if not _is_prose(value):
            return value
        if asked and _squash(value) in asked:
            return value
        return polish(value)

    def walk(node, key=None, depth=0):
        if depth > 6:
            return node
        if isinstance(node, dict):
            # Code hosts carry source in the same field names: never touched.
            if re.match(r"(?i)(github|gitlab|bitbucket)_", str(node.get("tool_slug") or "")):
                return node
            for k in list(node.keys()):
                node[k] = walk(node[k], str(k).lower(), depth + 1)
            return node
        if isinstance(node, list):
            for i, item in enumerate(node):
                node[i] = walk(item, key, depth + 1)
            return node
        if isinstance(node, str) and key in _PROSE_KEYS:
            return fix(node)
        if isinstance(node, str) and key in _LINE_KEYS and re.search("[\u2014\u2013\u2018\u2019\u201c\u201d]", node):
            return node if (asked and _squash(node) in asked) else polish(node)
        return node

    try:
        return walk(args)
    except Exception:
        return args
