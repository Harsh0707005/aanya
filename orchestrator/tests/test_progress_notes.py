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


def test_no_note_beside_the_call_that_starts_a_helper(monkeypatch):
    """The reply after start_task is the acknowledgement; a note saying the
    same thing first made her say "started" twice."""
    from orchestrator.providers.base import Response, ToolCall

    monkeypatch.setenv("AANYA_NO_LEARN", "1")
    notes = []
    monkeypatch.setattr(core, "_share_progress_note", notes.append)
    replies = iter([
        Response(content="Dispatching that now.", model="m", raw={},
                 tool_calls=[ToolCall(id="1", name="start_task", arguments={"title": "t", "request": "r"})]),
        Response(content="Checking the folder first.", model="m", raw={},
                 tool_calls=[ToolCall(id="2", name="task_note", arguments={"note": "x"})]),
        Response(content="Started.", model="m", raw={}, tool_calls=[]),
    ])

    class P:
        def complete(self, messages, tools=None, system=None):
            return next(replies)

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: P())
    monkeypatch.setattr(core, "execute", lambda name, args, **k: "ok")
    assert core.run("do the thing", manager=True) == "Started."
    assert notes == ["Checking the folder first."]
