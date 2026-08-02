"""Tests for the shared markdown parser.

One grammar serves two consumers: the HUD renders the structure, the speech
layer strips it. So the properties that matter are that formatting NEVER
survives into what gets spoken, and that content never gets lost in either
direction.
"""

from orchestrator.markdown_lite import BOLD, CODE, ITALIC, parse, to_plain_text


def _styles(block):
    return {s for run in block.runs for s in run.styles}


def _text(block):
    return "".join(run.text for run in block.runs)


# ---------------- inline styles ----------------

def test_bold_italic_and_code_are_recognised():
    (block,) = parse("All **17 regions**, one *running*, id `i-042`.")
    assert BOLD in _styles(block)
    assert ITALIC in _styles(block)
    assert CODE in _styles(block)
    assert _text(block) == "All 17 regions, one running, id i-042."


def test_double_asterisks_are_not_read_as_two_italics():
    (block,) = parse("**aanya-server**")
    assert _styles(block) == {BOLD}
    assert _text(block) == "aanya-server"


def test_underscore_forms_supported():
    (block,) = parse("__bold__ and _italic_")
    assert BOLD in _styles(block) and ITALIC in _styles(block)
    assert _text(block) == "bold and italic"


def test_link_shows_words_not_url():
    """A glanceable panel shouldn't be dumping URLs, and TTS must never read
    one aloud."""
    (block,) = parse("see [the dashboard](https://example.com/very/long/path)")
    assert "example.com" not in _text(block)
    assert "the dashboard" in _text(block)


def test_plain_text_passes_through_untouched():
    (block,) = parse("nothing special here at all")
    assert _text(block) == "nothing special here at all"
    assert _styles(block) == set()


def test_stray_asterisk_is_literal():
    """Half-formed markdown must not eat the text around it."""
    (block,) = parse("2 * 3 is six")
    assert _text(block) == "2 * 3 is six"


# ---------------- block structure ----------------

def test_bullets_and_numbers():
    blocks = parse("- first\n- second\n1. one\n2. two")
    assert [b.kind for b in blocks] == ["bullet", "bullet", "number", "number"]
    assert blocks[0].marker == "•"
    assert blocks[2].marker == "1."
    assert _text(blocks[3]) == "two"


def test_headings():
    blocks = parse("# Big\n### Smaller")
    assert [b.kind for b in blocks] == ["heading", "heading"]
    assert blocks[0].level == 1 and blocks[1].level == 3


def test_fenced_code_block_kept_whole():
    blocks = parse("run this:\n```\naws ec2 describe-instances\nsecond line\n```")
    kinds = [b.kind for b in blocks]
    assert "code" in kinds
    code = blocks[kinds.index("code")]
    assert "aws ec2 describe-instances" in _text(code)
    assert "second line" in _text(code)


def test_unterminated_fence_keeps_its_content():
    """Dropping text because a model forgot a closing fence would silently lose
    the answer."""
    blocks = parse("here:\n```\nimportant content")
    assert any("important content" in _text(b) for b in blocks)


def test_blank_lines_do_not_create_empty_blocks():
    blocks = parse("one\n\n\ntwo")
    assert [_text(b) for b in blocks] == ["one", "two"]


def test_empty_input_is_safe():
    assert parse("") == []
    assert parse(None) == []
    assert to_plain_text("") == ""


# ---------------- what actually gets spoken ----------------

def test_spoken_form_has_no_markdown_syntax():
    """The whole reason this is shared: TTS must never pronounce formatting."""
    spoken = to_plain_text(
        "All checked — **17 regions**.\n"
        "- t3.micro on `ap-south-1`\n"
        "- *running*\n"
        "```\nsudo systemctl restart aanya\n```"
    )
    for token in ("**", "`", "- ", "#"):
        assert token not in spoken, f"{token!r} would be read aloud"


def test_spoken_form_keeps_the_words():
    spoken = to_plain_text("**aanya-server** in Mumbai, ip `203.0.113.12`")
    assert "aanya-server" in spoken
    assert "203.0.113.12" in spoken


def test_spoken_form_of_plain_text_is_unchanged():
    plain = "Just an ordinary sentence with nothing special."
    assert to_plain_text(plain) == plain
