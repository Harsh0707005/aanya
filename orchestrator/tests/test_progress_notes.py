"""What aanya writes alongside her tool calls reaches the app as a progress note."""
from orchestrator import core


def test_short_text_is_kept_as_is():
    assert core._progress_note_text("Nothing under £80 on Google Flights. Checking Skyscanner next.") == \
        "Nothing under £80 on Google Flights. Checking Skyscanner next."


def test_empty_or_whitespace_is_no_note():
    assert core._progress_note_text("") == ""
    assert core._progress_note_text(None) == ""
    assert core._progress_note_text("   \n ") == ""


def test_long_thinking_aloud_is_cut_to_a_sentence_or_two():
    text = "Found the pricing page. " + "It lists several plans with long details about each one. " * 20
    out = core._progress_note_text(text)
    assert len(out) <= 281
    assert out.startswith("Found the pricing page.")
    assert out.endswith(".") or out.endswith("…")


def test_a_note_is_published_as_a_note_line(monkeypatch):
    lines = []
    monkeypatch.setattr(core, "_status", lines.append)
    core._share_progress_note("Found her LinkedIn; reading her posts now.")
    core._share_progress_note("")
    assert lines == ["note: Found her LinkedIn. Reading her posts now."]   # tidied like a reply
