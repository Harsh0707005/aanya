"""Deterministic spoken-length backstop in orchestrator.voice.tts.

voice_addendum.md already asks the model for a short, conversational answer,
but that's a prompt-level request, not a guarantee. `_trim_for_speech` is the
safety net that makes sure whatever actually reaches TTS is never a spoken
monologue, regardless of what the model produced. This only runs on the voice
path (tts.speak) — text mode (cli.py / text_manager_cli.py) never calls it.
"""

from unittest.mock import patch

from orchestrator.voice import tts


def test_short_text_is_untouched():
    text = "It's 72 degrees and sunny."
    assert tts._trim_for_speech(text) == text


def test_text_at_exactly_the_limit_is_untouched():
    text = "a" * tts._MAX_SPOKEN_CHARS
    assert tts._trim_for_speech(text) == text


def test_long_text_is_cut_at_a_sentence_boundary():
    sentence = "This is one short sentence. "
    text = sentence * 40  # far past the default cap
    trimmed = tts._trim_for_speech(text)
    assert len(trimmed) < len(text)
    # Cut right after a real sentence end, then the offer — never mid-word.
    assert trimmed.endswith(tts._TRIM_SUFFIX)
    body = trimmed[: -len(tts._TRIM_SUFFIX)]
    assert body.rstrip().endswith(".")


def test_long_text_with_no_sentence_boundary_falls_back_to_a_word_boundary():
    # One giant run-on with no punctuation anywhere near the cutoff.
    text = " ".join(["word"] * 300)
    trimmed = tts._trim_for_speech(text)
    assert len(trimmed) < len(text)
    assert trimmed.endswith(tts._TRIM_SUFFIX)
    # Never chopped a word in half.
    body = trimmed[: -len(tts._TRIM_SUFFIX)].rstrip(".")
    assert body.split(" ")[-1] == "word"


def test_respects_a_custom_max_chars():
    text = "Short sentence one. Short sentence two. Short sentence three."
    trimmed = tts._trim_for_speech(text, max_chars=25)
    assert len(trimmed) < len(text)


def test_speak_trims_before_playback(monkeypatch):
    """Integration point: speak() must apply the trim, not just have it
    available as a helper nobody calls."""
    captured = {}

    def fake_streaming_create(**kwargs):
        captured["input"] = kwargs["input"]

        class _Ctx:
            def __enter__(self_):
                class _Resp:
                    def iter_bytes(self_, chunk_size=8192):
                        return iter([b"\x00\x00" * 100])

                return _Resp()

            def __exit__(self_, *a):
                return False

        return _Ctx()

    fake_client = type(
        "FakeClient",
        (),
        {"audio": type("A", (), {"speech": type("S", (), {
            "with_streaming_response": type("W", (), {
                "create": staticmethod(fake_streaming_create)
            })()
        })()})()},
    )()

    long_text = "This is one short sentence. " * 40
    with patch.object(tts, "_get_client", return_value=fake_client), \
         patch("subprocess.Popen") as popen:
        popen.return_value.wait.return_value = 0
        popen.return_value.poll.return_value = None
        tts.speak(long_text)

    assert len(captured["input"]) < len(long_text)
    assert captured["input"].endswith(tts._TRIM_SUFFIX)


def test_speak_leaves_a_short_reply_unchanged(monkeypatch):
    captured = {}

    def fake_streaming_create(**kwargs):
        captured["input"] = kwargs["input"]

        class _Ctx:
            def __enter__(self_):
                class _Resp:
                    def iter_bytes(self_, chunk_size=8192):
                        return iter([b"\x00\x00" * 100])

                return _Resp()

            def __exit__(self_, *a):
                return False

        return _Ctx()

    fake_client = type(
        "FakeClient",
        (),
        {"audio": type("A", (), {"speech": type("S", (), {
            "with_streaming_response": type("W", (), {
                "create": staticmethod(fake_streaming_create)
            })()
        })()})()},
    )()

    short_text = "It's 72 degrees and sunny."
    with patch.object(tts, "_get_client", return_value=fake_client), \
         patch("subprocess.Popen") as popen:
        popen.return_value.wait.return_value = 0
        popen.return_value.poll.return_value = None
        tts.speak(short_text)

    assert captured["input"] == short_text
