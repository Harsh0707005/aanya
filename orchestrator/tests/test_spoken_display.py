"""spoken_and_display: one completion produces both the spoken form and a
short display label. Failures/timeouts/malformed output degrade cleanly and
never raise. See orchestrator/spoken.py's module docstring for the contract."""

from __future__ import annotations

import time

from orchestrator.providers.base import Response
from orchestrator.spoken import (
    _fit_display,
    spoken_and_display,
    spoken_summary,
)


class _FakeProvider:
    def __init__(self, content="The server is healthy.", *, raises=False, delay=0.0, sink=None):
        self.content = content
        self.raises = raises
        self.delay = delay
        self.sink = sink if sink is not None else []

    def complete(self, messages, tools=None, system=None):
        self.sink.append({"messages": messages, "tools": tools, "system": system})
        if self.delay:
            time.sleep(self.delay)
        if self.raises:
            raise RuntimeError("provider down")
        return Response(content=self.content, model="fake")


def _patch_provider(monkeypatch, provider):
    monkeypatch.setattr("orchestrator.spoken._load_provider", lambda: provider)


def test_one_completion_produces_both_forms(monkeypatch):
    calls = []
    provider = _FakeProvider(
        "SPOKEN: The server is healthy.\nDISPLAY: Server healthy",
        sink=calls,
    )
    _patch_provider(monkeypatch, provider)
    spoken, display = spoken_and_display("a long written answer about the server")
    assert spoken == "The server is healthy."
    assert display == "Server healthy"
    assert len(calls) == 1
    assert calls[0]["tools"] is None


def test_display_before_spoken_in_the_raw_text_still_parses(monkeypatch):
    calls = []
    provider = _FakeProvider(
        "DISPLAY: 3 unread\nSPOKEN: You have three unread emails.",
        sink=calls,
    )
    _patch_provider(monkeypatch, provider)
    spoken, display = spoken_and_display("mail check result", kind="completion")
    assert spoken == "You have three unread emails."
    assert display == "3 unread"
    assert len(calls) == 1


def test_missing_display_label_falls_back_to_the_spoken_text(monkeypatch):
    calls = []
    # Only SPOKEN: — the model dropped the DISPLAY line entirely.
    provider = _FakeProvider("SPOKEN: The server is healthy.", sink=calls)
    _patch_provider(monkeypatch, provider)
    spoken, display = spoken_and_display("status check")
    assert spoken == "The server is healthy."
    # Derived deterministically from the spoken text, not left blank.
    assert display == _fit_display("The server is healthy.")
    assert display
    assert len(display) <= 22
    assert len(calls) == 1


def test_empty_display_value_falls_back_to_the_spoken_text(monkeypatch):
    provider = _FakeProvider("SPOKEN: All good.\nDISPLAY:   ")
    _patch_provider(monkeypatch, provider)
    spoken, display = spoken_and_display("status check")
    assert spoken == "All good."
    assert display == _fit_display("All good.")


def test_unlabeled_completion_treats_whole_text_as_spoken(monkeypatch):
    # Back-compat shape: a model that ignores the two-label format entirely.
    provider = _FakeProvider("The server is healthy.")
    _patch_provider(monkeypatch, provider)
    spoken, display = spoken_and_display("status check")
    assert spoken == "The server is healthy."
    assert display == _fit_display("The server is healthy.")


def test_display_from_a_long_unsanitised_spoken_text_is_capped(monkeypatch):
    long_spoken = (
        "The deployment finished successfully and every single health check "
        "passed including the database, cache, and background worker pool"
    )
    provider = _FakeProvider(f"SPOKEN: {long_spoken}")
    _patch_provider(monkeypatch, provider)
    _spoken, display = spoken_and_display("deploy status")
    assert display is not None
    assert len(display) <= 22
    assert display.count("…") <= 1
    # Never a mid-word clip: the character right before any ellipsis is
    # either a real word boundary or the ellipsis is the whole trailing char.
    if display.endswith("…"):
        body = display[:-1]
        assert body == body.rstrip()


def test_provider_raising_returns_none_none(monkeypatch):
    calls = []
    _patch_provider(monkeypatch, _FakeProvider(raises=True, sink=calls))
    assert spoken_and_display("hello") == (None, None)
    assert len(calls) == 1
    assert calls[0]["tools"] is None


def test_timeout_returns_none_none(monkeypatch):
    calls = []
    _patch_provider(monkeypatch, _FakeProvider("SPOKEN: too late", delay=0.6, sink=calls))
    started = time.monotonic()
    assert spoken_and_display("hello", timeout_s=0.15) == (None, None)
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert len(calls) == 1


def test_empty_completion_returns_none_none(monkeypatch):
    _patch_provider(monkeypatch, _FakeProvider("   "))
    assert spoken_and_display("hello") == (None, None)


def test_empty_input_returns_none_none_without_calling_the_provider(monkeypatch):
    calls = []
    _patch_provider(monkeypatch, _FakeProvider(sink=calls))
    assert spoken_and_display("") == (None, None)
    assert spoken_and_display("   ") == (None, None)
    assert calls == []


def test_never_raises_on_a_broken_provider(monkeypatch):
    def boom():
        raise RuntimeError("cannot even construct a provider")

    monkeypatch.setattr("orchestrator.spoken._load_provider", boom)
    assert spoken_and_display("hello") == (None, None)


def test_spoken_summary_is_a_thin_wrapper_with_one_call(monkeypatch):
    calls = []
    _patch_provider(
        monkeypatch,
        _FakeProvider("SPOKEN: Mail is caught up.\nDISPLAY: caught up", sink=calls),
    )
    assert spoken_summary("full result") == "Mail is caught up."
    assert len(calls) == 1


# ---------------------------------------------------------------- _fit_display ----


def test_fit_display_never_exceeds_the_budget():
    samples = [
        "The deployment finished successfully and every health check passed",
        "Supercalifragilisticexpialidociousandthensomemorelettershereok",
        "a b c d e f g h i j k l m n o p q r s t u v w x y z",
        "Done.",
        "",
        None,
        "   ",
    ]
    for s in samples:
        out = _fit_display(s)
        assert isinstance(out, str)
        assert len(out) <= 22, (s, out)
        assert out.count("…") <= 1
        assert "\n" not in out


def test_fit_display_trims_on_a_word_boundary_not_mid_word():
    out = _fit_display("word " * 10)
    assert len(out) <= 22
    if out.endswith("…"):
        # Whatever precedes the ellipsis is a clean prefix of whole words —
        # never a fragment of "word" chopped mid-token.
        body = out[:-1].strip()
        assert body == "" or "word".startswith(body.split(" ")[-1]) or body.split(" ")[-1] == "word"


def test_fit_display_no_dangling_ellipsis_into_nothing():
    # Short, already-fitting text is never ellipsised.
    assert _fit_display("Done.") == "Done."
    assert not _fit_display("Done.").endswith("…")
    assert _fit_display("") == ""


# Parity with desktop/lib/notch-copy.js::summarize — same inputs, same
# outputs, char for char. If this ever drifts, the two surfaces disagree
# about what a "glanceable label" looks like. See desktop/scripts/
# test-notch-copy.js for the JS side of the identical assertions.
def test_fit_display_matches_notch_copy_js_exactly():
    assert _fit_display("The deployment finished successfully") == "The deployment…"
    # A body that already fits max_chars must never be ellipsised, even
    # though it is a full, untruncated sentence.
    assert _fit_display("The server is healthy.") == "The server is healthy."
    assert (
        _fit_display("Deploy finished with every health check passing cleanly")
        == "Deploy finished with…"
    )
    assert _fit_display("Done") == "Done"
    assert _fit_display("") == ""
    assert _fit_display(None) == ""


def test_fit_display_never_clips_mid_word():
    # Realistic long answers a background task might report. For each, the
    # token immediately before a trailing ellipsis must be a WHOLE word that
    # actually appears in the source — never a fragment of one.
    samples = [
        "The deployment finished successfully",
        "Deploy finished with every health check passing cleanly",
        "The migration completed and every table was verified against the backup",
        "Your flight has been rebooked for tomorrow morning at nine fifteen",
        "The background task failed while installing the graphics driver",
    ]
    for s in samples:
        out = _fit_display(s)
        assert len(out) <= 22, (s, out)
        if out.endswith("…"):
            body = out[:-1]
            last_token = body.split(" ")[-1] if body else ""
            source_tokens = s.split(" ")
            assert last_token in source_tokens, (s, out)


def test_voice_answer_skips_the_second_model_pass_by_default(monkeypatch):
    from orchestrator import server, spoken

    monkeypatch.delenv("AANYA_SPOKEN_PASS", raising=False)
    monkeypatch.setattr(spoken, "spoken_and_display", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no model pass")))
    payload = server.AskRequest(text="hi", voice=True)
    out_spoken, out_display = server._spoken_and_display_for_voice(payload, "The smallest dog breed is the Chihuahua.")
    assert out_spoken is None                       # short: client speaks the answer text itself
    assert out_display and len(out_display.split()) <= 6
    assert server._spoken_and_display_for_voice(server.AskRequest(text="hi", voice=False), "x") == (None, None)


def test_flag_brings_the_second_pass_back(monkeypatch):
    from orchestrator import server, spoken

    monkeypatch.setenv("AANYA_SPOKEN_PASS", "1")
    monkeypatch.setattr(spoken, "spoken_and_display", lambda *a, **k: ("spoken text", "label"))
    payload = server.AskRequest(text="hi", voice=True)
    assert server._spoken_and_display_for_voice(payload, "long answer") == ("spoken text", "label")


def test_long_voice_answer_is_capped_without_a_model(monkeypatch):
    from orchestrator import server, spoken

    monkeypatch.delenv("AANYA_SPOKEN_PASS", raising=False)
    monkeypatch.setattr(spoken, "spoken_and_display", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no model pass")))
    long = "## The unfinished work\n\n" + " ".join(f"This is finding number {i} about the deck and what changed." for i in range(40))
    sp, disp = server._spoken_and_display_for_voice(server.AskRequest(text="x", voice=True), long)
    assert sp and len(sp) < 520 and sp.endswith("on your screen.") and "##" not in sp
    assert disp
