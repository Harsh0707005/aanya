"""Typography normalisation (dossier §7.6: interface artefacts).

Straightens curly quotes/apostrophes, normalises exotic spaces to U+0020,
removes zero-width characters, and cleans a few markdown-residue artefacts
(stray mid-line ## headings, unbalanced ** emphasis). Never inside a
protected span — the whole document is masked first, so placeholders carry
no characters this touches. Level floor: light. No cap (byte cleanup).
"""

from __future__ import annotations

import re

_HEADING_HASH_RE = re.compile(r"(?<=\S)[ \t]+#{1,6}(?=[ \t])")


def apply(blocks, ctx):
    tp = ctx.rules["typography"]
    quote_map = tp["quote_map"]
    space_map = tp["space_map"]
    zero_width = tp["zero_width"]
    trans = {ord(k): v for k, v in {**quote_map, **space_map}.items()}
    for z in zero_width:
        trans[ord(z)] = None

    for b in blocks:
        if b.kind == "raw":
            continue
        new = b.text.translate(trans)
        new = _fix_emphasis(new)
        if b.kind != "heading":
            new = _HEADING_HASH_RE.sub("", new)
        if new != b.text:
            from ..changes import Change
            ctx.record(Change("typography", 0, b.text[:60], new[:60],
                              "normalised quotes/spaces/zero-width/markdown residue"))
            b.text = new
    return blocks


def _fix_emphasis(text: str) -> str:
    # Remove an unpaired ** (odd count) by stripping a dangling one at a word
    # boundary; a balanced count is left alone. Conservative: only acts when
    # exactly one ** is unpaired.
    if text.count("**") % 2 == 1:
        # drop the last ** that has no partner
        idx = text.rfind("**")
        text = text[:idx] + text[idx + 2:]
    return text
