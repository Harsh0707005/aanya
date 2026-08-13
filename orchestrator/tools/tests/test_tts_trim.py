"""No hard truncation in orchestrator.voice.tts.

Conversational brevity in voice mode comes entirely from prompt-level
guidance (voice_addendum.md) instructing the model to speak short and to the
point — not from a deterministic post-processing cut. tts.speak() must pass
the model's output through to TTS unmodified (after markdown stripping),
however long it is: a hard character-count trim can cut a reply mid-thought,
which is worse than a reply that runs a bit long.
"""

from unittest.mock import patch

from orchestrator.voice import tts


def _fake_client(captured):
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

    return type(
        "FakeClient",
        (),
        {"audio": type("A", (), {"speech": type("S", (), {
            "with_streaming_response": type("W", (), {
                "create": staticmethod(fake_streaming_create)
            })()
        })()})()},
    )()


def test_no_trim_helper_or_char_cap_exists():
    """The hard-trim mechanism (49e7d53) was removed outright, not just
    disabled — no leftover knob or helper should remain to be re-wired in."""
    assert not hasattr(tts, "_trim_for_speech")
    assert not hasattr(tts, "_MAX_SPOKEN_CHARS")
    assert not hasattr(tts, "_TRIM_SUFFIX")


def test_speak_passes_a_long_reply_through_unmodified(monkeypatch):
    captured = {}
    long_text = "This is one short sentence. " * 60  # far past the old 600-char cap

    with patch.object(tts, "_get_client", return_value=_fake_client(captured)), \
         patch("subprocess.Popen") as popen:
        popen.return_value.wait.return_value = 0
        popen.return_value.poll.return_value = None
        tts.speak(long_text)

    assert captured["input"] == long_text.strip()


def test_speak_leaves_a_short_reply_unchanged(monkeypatch):
    captured = {}
    short_text = "It's 72 degrees and sunny."

    with patch.object(tts, "_get_client", return_value=_fake_client(captured)), \
         patch("subprocess.Popen") as popen:
        popen.return_value.wait.return_value = 0
        popen.return_value.poll.return_value = None
        tts.speak(short_text)

    assert captured["input"] == short_text
