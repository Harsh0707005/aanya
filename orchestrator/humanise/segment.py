"""Block and sentence segmentation over MASKED text.

Blocks: the document is split into paragraphs by blank lines, and each
paragraph is classified so structural rules only ever touch prose:

  prose    ordinary paragraph (may contain hard-wrapped lines)
  heading  a markdown heading line — typography/lexicon only
  list     one list item (marker kept as prefix) — word-level rules only
  raw      anything that must not be edited at all: blockquotes, horizontal
           rules, lines that are entirely a protected placeholder (fenced
           code, table rows, front matter), blank runs

``join_blocks(parse_blocks(text)) == text`` byte-for-byte, always.

Sentences: ``split_sentences`` returns (text, separator) pairs whose
concatenation reproduces the input exactly. It never splits inside a
placeholder (placeholders contain no punctuation), treats a known
abbreviation followed by a period as non-terminal, and treats an ellipsis as
a boundary only when what follows starts a new sentence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .textutil import PLACEHOLDER_RE

_HEADING_RE = re.compile(r"^(#{1,6}[ \t]+)(.*)$")
_LIST_RE = re.compile(r"^([ \t]*(?:[-*+]|\d{1,3}[.)])[ \t]+)(.*)$")
_LIST_CONT_RE = re.compile(r"^[ \t]{2,}\S")
_QUOTE_RE = re.compile(r"^[ \t]*>")
_HR_RE = re.compile(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$")
_PLACEHOLDER_LINE_RE = re.compile("^[ \\t]*\ue000\\d+\ue001[ \\t]*$")


@dataclass
class Block:
    kind: str  # prose | heading | list | raw
    prefix: str  # text before the editable part (heading marker, list marker)
    text: str  # the editable part (may contain newlines for prose)
    sep: str  # trailing whitespace/newlines up to the next block


def parse_blocks(text: str, markdown: bool = True) -> list[Block]:
    lines = text.splitlines(keepends=True)
    blocks: list[Block] = []
    i = 0
    n = len(lines)

    def _nl(line: str) -> tuple[str, str]:
        body = line.rstrip("\r\n")
        return body, line[len(body):]

    while i < n:
        body, nl = _nl(lines[i])
        if body.strip() == "":
            # blank run → attach to previous block's sep, or a leading raw block
            if blocks:
                blocks[-1].sep += lines[i]
            else:
                blocks.append(Block("raw", "", "", lines[i]))
            i += 1
            continue
        m = _HEADING_RE.match(body) if markdown else None
        if m:
            blocks.append(Block("heading", m.group(1), m.group(2), nl))
            i += 1
            continue
        if markdown and (_QUOTE_RE.match(body) or _HR_RE.match(body) or _PLACEHOLDER_LINE_RE.match(body)):
            blocks.append(Block("raw", "", body, nl))
            i += 1
            continue
        m = _LIST_RE.match(body) if markdown else None
        if m:
            item_text = m.group(2)
            item_sep = nl
            j = i + 1
            # continuation lines (indented, not a new item, not blank)
            while j < n:
                b2, nl2 = _nl(lines[j])
                if b2.strip() == "" or _LIST_RE.match(b2) or not _LIST_CONT_RE.match(b2):
                    break
                item_text += item_sep + b2
                item_sep = nl2
                j += 1
            blocks.append(Block("list", m.group(1), item_text, item_sep))
            i = j
            continue
        # prose: gather consecutive plain lines
        para = body
        sep = nl
        j = i + 1
        while j < n:
            b2, nl2 = _nl(lines[j])
            structural = markdown and (_HEADING_RE.match(b2) or _LIST_RE.match(b2) or _QUOTE_RE.match(b2)
                                       or _HR_RE.match(b2) or _PLACEHOLDER_LINE_RE.match(b2))
            if b2.strip() == "" or structural:
                break
            para += sep + b2
            sep = nl2
            j += 1
        blocks.append(Block("prose", "", para, sep))
        i = j
    return blocks


def join_blocks(blocks: list[Block]) -> str:
    return "".join(b.prefix + b.text + b.sep for b in blocks)


# ---------------------------------------------------------------------------
# Sentences
# ---------------------------------------------------------------------------

_BOUNDARY_RE = re.compile(r"([.!?\u2026]+[\"'\u2019\u201d)\]]*)(\s+)")


@dataclass
class Sentence:
    text: str
    sep: str


def _last_token(text: str) -> str:
    m = re.search(r"([A-Za-z][A-Za-z.]*)\.?$", text)
    return m.group(1).lower() if m else ""


def split_sentences(text: str, abbreviations: set[str], before_number: set[str] | None = None) -> list[Sentence]:
    if before_number is None:
        from .config import load_rules

        before_number = set(load_rules().get("abbreviations_before_number", {}).get("words", []))
    out: list[Sentence] = []
    start = 0
    for m in _BOUNDARY_RE.finditer(text):
        end_punct = m.group(1)
        after = text[m.end():m.end() + 1]
        if not after:
            continue
        head = text[start:m.start()]
        # ellipsis or period: only a boundary when the next char opens a sentence
        if not (after.isupper() or after in "\"'(\u201c\u2018[*_" or after == "\ue000"):
            continue
        if end_punct.startswith(".") and not end_punct.startswith("..."):
            tok = _last_token(head)
            if tok in abbreviations or re.search(r"\b[A-Za-z]\.[A-Za-z]$", head + "."):
                continue
            # Weekday/month/'No.'/'p.' are abbreviations only before a number
            # (which is a masked placeholder); as plain words they end a
            # sentence ("The cat sat. The dog ran.").
            if (tok in before_number or (len(tok) == 1 and tok.isalpha())) and after == "\ue000":
                continue
        out.append(Sentence(text[start:m.end() - len(m.group(2))], m.group(2)))
        start = m.end()
    if start < len(text) or not out:
        out.append(Sentence(text[start:], ""))
    return out


def join_sentences(sentences: list[Sentence]) -> str:
    return "".join(s.text + s.sep for s in sentences)


def sentence_word_count(sentence_text: str) -> int:
    from .textutil import word_count

    return word_count(sentence_text)


def is_placeholder_only(text: str) -> bool:
    return bool(PLACEHOLDER_RE.fullmatch(text.strip()))
