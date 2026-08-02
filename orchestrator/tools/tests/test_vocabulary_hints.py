"""Tests for transcription vocabulary hints and language pinning.

Hints are assembled from live state (projects, tools, memory entities), so the
properties worth guarding are the ones that keep that safe and bounded: the wake
word always survives, the prompt never overruns Whisper's window, and a
database outage degrades instead of breaking speech recognition entirely.
"""

import types

from orchestrator.voice import vocabulary


def _patch_sources(monkeypatch, tools=(), memory=(), projects=()):
    monkeypatch.setattr(vocabulary, "_tool_terms", lambda: list(tools))
    monkeypatch.setattr(vocabulary, "_memory_terms", lambda: list(memory))
    monkeypatch.setattr(vocabulary, "_project_terms", lambda: list(projects))


def test_wake_word_is_pinned_last(monkeypatch):
    """Only the tail of the prompt is read by Whisper, so the wake word — the
    one term the command-splitting depends on — must never be truncated."""
    _patch_sources(monkeypatch, tools=["run shell"], projects=["cadsynq"])
    assert vocabulary.build_hint().endswith("aanya")


def test_wake_word_not_duplicated_earlier(monkeypatch):
    """Memory genuinely contains 'aanya' as an entity; a naive dedupe keeps that
    earlier copy and drops the pinned one, silently breaking the guarantee."""
    _patch_sources(monkeypatch, memory=["aanya", "Aanya"], projects=["bistro"])
    hint = vocabulary.build_hint()
    assert hint.endswith("aanya")
    assert hint.lower().count("aanya") == 1


def test_most_valuable_terms_survive_truncation(monkeypatch):
    """Projects are more useful than tool names, so when the budget is blown it
    must be the tool end of the list that's dropped."""
    _patch_sources(
        monkeypatch,
        tools=[f"tool number {i} with a long name" for i in range(200)],
        projects=["cadsynq", "fleetline"],
    )
    hint = vocabulary.build_hint()
    assert len(hint) <= vocabulary._MAX_CHARS
    assert "cadsynq" in hint and "fleetline" in hint
    assert hint.endswith("aanya")


def test_case_insensitive_dedupe(monkeypatch):
    _patch_sources(monkeypatch, memory=["Cadsynq", "cadsynq", "CADSYNQ"])
    hint = vocabulary.build_hint()
    assert hint.lower().count("cadsynq") == 1


def test_blank_and_empty_terms_are_dropped(monkeypatch):
    _patch_sources(monkeypatch, memory=["", "   ", None, "real"])
    hint = vocabulary.build_hint()
    assert "real" in hint
    assert ", ," not in hint


def test_sources_that_fail_do_not_break_hints(monkeypatch):
    """A DB outage must cost accuracy, not speech recognition itself."""

    def boom():
        raise RuntimeError("database down")

    monkeypatch.setattr(vocabulary, "_memory_terms", boom)
    monkeypatch.setattr(vocabulary, "_tool_terms", lambda: ["run shell"])
    monkeypatch.setattr(vocabulary, "_project_terms", lambda: [])
    # build_hint propagates, but hint() is the guarded entry point callers use.
    monkeypatch.setattr(vocabulary, "_cached", (0.0, ""))
    assert "aanya" in vocabulary.hint(force_refresh=True)


def test_hint_is_cached(monkeypatch):
    calls = []

    def counted():
        calls.append(1)
        return ["thing"]

    _patch_sources(monkeypatch, memory=[])
    monkeypatch.setattr(vocabulary, "_project_terms", counted)
    monkeypatch.setattr(vocabulary, "_cached", (0.0, ""))

    first = vocabulary.hint(force_refresh=True)
    second = vocabulary.hint()
    assert first == second
    assert len(calls) == 1, "second call should come from cache, not re-query the DB"


# ---------------- stt wiring ----------------

def _fake_result(text="hello"):
    seg = types.SimpleNamespace(no_speech_prob=0.01)
    return types.SimpleNamespace(text=text, segments=[seg])


def test_transcribe_sends_prompt_and_language(monkeypatch):
    from orchestrator.voice import stt

    captured = {}

    class _Client:
        class audio:
            class transcriptions:
                @staticmethod
                def create(**kw):
                    captured.update(kw)
                    return _fake_result()

    monkeypatch.setattr(stt, "_get_client", lambda: _Client)
    monkeypatch.setattr(stt.vocabulary, "hint", lambda: "cadsynq, aanya")
    monkeypatch.delenv("VOICE_STT_LANGUAGE", raising=False)

    assert stt.transcribe_pcm16(b"\x00\x01" * 100) == "hello"
    assert captured["prompt"] == "cadsynq, aanya"
    assert captured["language"] == "en"
    assert captured["response_format"] == "verbose_json"


def test_language_can_be_overridden_or_disabled(monkeypatch):
    from orchestrator.voice import stt

    captured = {}

    class _Client:
        class audio:
            class transcriptions:
                @staticmethod
                def create(**kw):
                    captured.clear()
                    captured.update(kw)
                    return _fake_result()

    monkeypatch.setattr(stt, "_get_client", lambda: _Client)
    monkeypatch.setattr(stt.vocabulary, "hint", lambda: "")

    monkeypatch.setenv("VOICE_STT_LANGUAGE", "hi")
    stt.transcribe_pcm16(b"\x00\x01" * 100)
    assert captured["language"] == "hi"

    # Empty means auto-detect: the parameter must be omitted entirely.
    monkeypatch.setenv("VOICE_STT_LANGUAGE", "")
    stt.transcribe_pcm16(b"\x00\x01" * 100)
    assert "language" not in captured
    assert "prompt" not in captured, "an empty hint must not be sent"


def test_non_speech_filter_still_applies(monkeypatch):
    """Hints must not weaken the hallucination guard — a prompt makes Whisper
    MORE willing to emit those words, so this needs to keep holding."""
    from orchestrator.voice import stt

    class _Client:
        class audio:
            class transcriptions:
                @staticmethod
                def create(**kw):
                    seg = types.SimpleNamespace(no_speech_prob=0.95)
                    return types.SimpleNamespace(text="aanya", segments=[seg])

    monkeypatch.setattr(stt, "_get_client", lambda: _Client)
    monkeypatch.setattr(stt.vocabulary, "hint", lambda: "aanya")
    assert stt.transcribe_pcm16(b"\x00\x01" * 100) == ""
