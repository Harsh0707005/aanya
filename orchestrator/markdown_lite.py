"""A small markdown parser for aanya's replies.

Serves two consumers with one grammar, which is the point — the on-screen HUD
renders the structure, and the speech layer strips it, so a single reply can be
correctly formatted when read and clean when heard. Keeping one parser means
those two can't drift into disagreeing about what a reply contains.

Deliberately NOT a full markdown implementation. It covers what a spoken-style
assistant reply actually contains — emphasis, inline code, fenced code, bullets,
numbered lists, short headers — and treats anything else as literal text. A full
CommonMark parser would be a dependency and a lot of surface area for a panel
that displays a few sentences.

Output is plain data (`Block`/`Run`), with no AppKit involved, so the parsing is
testable on its own and the rendering stays a thin translation step.
"""

import re
from dataclasses import dataclass, field

# Style flags a run of text can carry. Combinable: "**`x`**" is bold + code.
BOLD = "bold"
ITALIC = "italic"
CODE = "code"


@dataclass
class Run:
    """A stretch of text sharing one set of styles."""

    text: str
    styles: frozenset = field(default_factory=frozenset)


@dataclass
class Block:
    """One line-level element.

    kind: "para" | "bullet" | "number" | "heading" | "code"
    marker: the bullet/number prefix to draw, if any.
    """

    kind: str
    runs: list
    marker: str = ""
    level: int = 0


_FENCE = re.compile(r"^\s*```")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NUMBER = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")

# Inline spans, longest-delimiter first so "**" is never mistaken for two "*".
_INLINE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<bold>\*\*[^*\n]+\*\*|__[^_\n]+__)"
    r"|(?P<italic>\*[^*\n]+\*|_[^_\n]+_)"
    r"|(?P<link>\[[^\]\n]+\]\([^)\n]+\))"
)

_LINK_TEXT = re.compile(r"\[([^\]\n]+)\]\(([^)\n]+)\)")


def _inline_runs(text: str) -> list:
    """Split one line into styled runs."""
    runs, pos = [], 0
    for match in _INLINE.finditer(text):
        if match.start() > pos:
            runs.append(Run(text[pos:match.start()]))
        raw = match.group(0)
        if match.group("code"):
            runs.append(Run(raw[1:-1], frozenset({CODE})))
        elif match.group("bold"):
            runs.append(Run(raw[2:-2], frozenset({BOLD})))
        elif match.group("italic"):
            runs.append(Run(raw[1:-1], frozenset({ITALIC})))
        else:
            # Show the link's words, not its URL — a spoken-style assistant
            # shouldn't be dumping URLs into a glanceable panel.
            runs.append(Run(_LINK_TEXT.sub(r"\1", raw)))
        pos = match.end()
    if pos < len(text):
        runs.append(Run(text[pos:]))
    return runs or [Run("")]


def parse(text: str) -> list:
    """Parse a reply into display blocks."""
    blocks: list = []
    in_fence = False
    fenced: list = []

    for line in (text or "").splitlines():
        if _FENCE.match(line):
            if in_fence:
                blocks.append(Block("code", [Run("\n".join(fenced), frozenset({CODE}))]))
                fenced = []
            in_fence = not in_fence
            continue
        if in_fence:
            fenced.append(line)
            continue

        if not line.strip():
            continue  # blank lines become spacing between blocks, not content

        heading = _HEADING.match(line)
        if heading:
            blocks.append(Block("heading", _inline_runs(heading.group(2)),
                                level=len(heading.group(1))))
            continue

        bullet = _BULLET.match(line)
        if bullet:
            blocks.append(Block("bullet", _inline_runs(bullet.group(2)),
                                marker="•", level=len(bullet.group(1)) // 2))
            continue

        number = _NUMBER.match(line)
        if number:
            blocks.append(Block("number", _inline_runs(number.group(3)),
                                marker=f"{number.group(2)}.", level=len(number.group(1)) // 2))
            continue

        blocks.append(Block("para", _inline_runs(line)))

    if in_fence and fenced:  # unterminated fence — keep the content rather than drop it
        blocks.append(Block("code", [Run("\n".join(fenced), frozenset({CODE}))]))
    return blocks


def to_plain_text(text: str) -> str:
    """Markdown stripped down to what should actually be SPOKEN.

    Without this, TTS reads formatting out loud — "star star aanya server star
    star" — or mangles it. Bullets become plain lines, since a spoken list
    doesn't need a symbol announced before each item.
    """
    parts = []
    for block in parse(text):
        body = "".join(run.text for run in block.runs)
        if block.kind in ("bullet", "number"):
            parts.append(body)
        elif block.kind == "code":
            parts.append(body)
        else:
            parts.append(body)
    return "\n".join(p for p in parts if p.strip()).strip()
