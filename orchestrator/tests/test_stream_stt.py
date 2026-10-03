"""Streaming whisper-1 transcription: chunk ownership, stitch, no-speech guard.

The OpenAI client is injected by monkeypatching ``stt._get_client``, the same
seam ``transcribe_pcm16`` already uses. No network, no microphone.
"""

from __future__ import annotations

import io
import threading
import wave

from orchestrator.voice import stt

_HINT = "cadsynq, aanya"


class _Word:
    def __init__(self, word: str, start: float):
        self.word = word
        self.start = start
        self.end = start + 0.2


class _Seg:
    def __init__(self, prob: float, avg_logprob: float | None = None):
        self.no_speech_prob = prob
        if avg_logprob is not None:
            self.avg_logprob = avg_logprob


def _speech(text: str, words: list[_Word], prob: float = 0.02, logprob: float | None = None):
    return type(
        "T", (), {"text": text, "words": words, "segments": [_Seg(prob, logprob)]}
    )()


def _nframes(file_arg) -> int:
    _name, data, _mime = file_arg
    with wave.open(io.BytesIO(data), "rb") as wf:
        return wf.getnframes()


def _pcm(samples: int) -> bytes:
    return b"\x01\x00" * samples


class _Transcriptions:
    def __init__(self, by_frames: dict, default=None):
        self.by_frames = by_frames
        self.default = default if default is not None else _speech("", [])
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def create(self, **kwargs):
        with self._lock:
            self.calls.append(kwargs)
        spec = self.by_frames.get(_nframes(kwargs["file"]), self.default)
        if isinstance(spec, BaseException):
            raise spec
        return spec


class _Client:
    def __init__(self, transcriptions: _Transcriptions):
        self.audio = type("A", (), {"transcriptions": transcriptions})()


def _install(monkeypatch, by_frames: dict, default=None) -> _Transcriptions:
    transcriptions = _Transcriptions(by_frames, default=default)
    monkeypatch.setattr(stt, "_get_client", lambda: _Client(transcriptions))
    monkeypatch.setattr(stt.vocabulary, "hint", lambda: _HINT)
    monkeypatch.setenv("VOICE_STT_LANGUAGE", "en")
    return transcriptions


def _run(pcm: bytes, transcriptions_holder: dict, monkeypatch, by_frames, default=None):
    transcriptions_holder["t"] = _install(monkeypatch, by_frames, default=default)
    partials: list[str] = []
    ready = threading.Event()

    def on_partial(text: str) -> None:
        partials.append(text)
        ready.set()

    transcriber = stt.StreamingTranscriber(on_partial=on_partial)
    try:
        transcriber.feed(pcm)
    except Exception:
        transcriber.abort()
        raise
    return transcriber, partials, ready


def test_chunk0_partial_arrives_before_finish(monkeypatch):
    chunk = stt._CHUNK_SAMPLES
    remainder = chunk - stt._HOP_SAMPLES
    by = {
        chunk: _speech("hello", [_Word("hello", 0.40)]),
        remainder: _speech("", []),
    }
    holder: dict = {}
    transcriber, partials, ready = _run(_pcm(chunk), holder, monkeypatch, by)
    try:
        assert ready.wait(2), "no partial before finish()"
        assert partials, "feed of one full chunk must emit a partial"
        assert any("hello" in text for text in partials)
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == "hello"
    assert non_speech is False


def test_word_straddling_boundary_is_emitted_once(monkeypatch):
    """A word whose start falls in chunk 0 is kept there; the next chunk's
    copy (negative relative start) and chunk 0's invented tail are dropped."""
    samples = int(2.5 * stt.SAMPLE_RATE)
    chunk = stt._CHUNK_SAMPLES
    final = samples - stt._HOP_SAMPLES
    by = {
        chunk: _speech(
            "boundary what's",
            [_Word("boundary", 1.20), _Word("what's", 1.90)],
        ),
        final: _speech(
            "boundary next",
            [_Word("boundary", -0.30), _Word("next", 0.25)],
        ),
    }
    transcriber, _partials, _ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == "boundary next"
    assert text.split().count("boundary") == 1
    assert "what's" not in text
    assert non_speech is False


def test_overlap_word_is_not_doubled(monkeypatch):
    samples = int(2.5 * stt.SAMPLE_RATE)
    chunk = stt._CHUNK_SAMPLES
    final = samples - stt._HOP_SAMPLES
    by = {
        chunk: _speech(
            "alpha check",
            [_Word("alpha", 0.30), _Word("check", 1.48)],
        ),
        # g = 1.5 + 0.02 = 1.52, 0.04s from the previous "check" — jitter, not a repeat.
        final: _speech(
            "check beta",
            [_Word("check", 0.02), _Word("beta", 0.40)],
        ),
    }
    transcriber, _partials, _ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        text, _non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == "alpha check beta"
    assert text.split().count("check") == 1


def test_genuine_repeat_in_the_same_chunk_survives(monkeypatch):
    samples = int(1.2 * stt.SAMPLE_RATE)
    by = {
        samples: _speech(
            "very very",
            [_Word("very", 0.10), _Word("very", 0.55)],
        ),
    }
    transcriber, _partials, _ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == "very very"
    assert non_speech is False


def test_cross_chunk_duplicate_further_than_old_window_is_deduped(monkeypatch):
    """Same word 0.40s apart — past the old 0.15s jitter window, inside the
    0.5s overlap — is one word when the copies come from different chunks."""
    samples = int(2.5 * stt.SAMPLE_RATE)
    chunk = stt._CHUNK_SAMPLES
    final = samples - stt._HOP_SAMPLES
    by = {
        chunk: _speech("same", [_Word("same", 1.20)]),
        final: _speech(
            "same tail",
            [_Word("same", 0.10), _Word("tail", 0.50)],
        ),
    }
    transcriber, _partials, _ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        text, _non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == "same tail"
    assert text.split().count("same") == 1


def test_non_speech_chunk_is_dropped_among_speech(monkeypatch):
    samples = int(2.5 * stt.SAMPLE_RATE)
    chunk = stt._CHUNK_SAMPLES
    final = samples - stt._HOP_SAMPLES
    by = {
        chunk: _speech(
            "hello there",
            [_Word("hello", 0.30), _Word("there", 0.80)],
            prob=0.05,
        ),
        final: _speech(
            "test test",
            [_Word("test", 0.10), _Word("test", 0.40)],
            prob=0.90,
        ),
    }
    transcriber, partials, _ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == "hello there"
    assert "test" not in text
    assert non_speech is False
    assert all("test" not in part for part in partials)


def test_all_non_speech_returns_empty_and_emits_no_hallucination(monkeypatch):
    samples = int(1.0 * stt.SAMPLE_RATE)
    by = {
        samples: _speech(
            "test test",
            [_Word("test", 0.20), _Word("test", 0.50)],
            prob=0.85,
        ),
    }
    transcriber, partials, ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        # Give a hallucination a chance to leak into a partial before finish.
        ready.wait(0.3)
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == ""
    assert non_speech is True
    assert partials == []


def test_failed_chunk_does_not_drop_the_rest(monkeypatch):
    samples = int(2.5 * stt.SAMPLE_RATE)
    chunk = stt._CHUNK_SAMPLES
    final = samples - stt._HOP_SAMPLES
    by = {
        chunk: RuntimeError("network down"),
        final: _speech("survived", [_Word(" survived", 0.20)]),
    }
    transcriber, _partials, _ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == "survived"
    assert non_speech is False


def test_every_chunk_call_uses_whisper1_and_shared_options(monkeypatch):
    samples = int(2.5 * stt.SAMPLE_RATE)
    chunk = stt._CHUNK_SAMPLES
    final = samples - stt._HOP_SAMPLES
    by = {
        chunk: _speech("hello", [_Word("hello", 0.40)]),
        final: _speech("there", [_Word("there", 0.20)]),
    }
    holder: dict = {}
    transcriber, _partials, _ready = _run(_pcm(samples), holder, monkeypatch, by)
    try:
        transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    calls = holder["t"].calls
    assert len(calls) >= 2
    for call in calls:
        assert call["model"] == "whisper-1"
        assert call["prompt"] == _HINT
        assert call["language"] == "en"
        assert call["response_format"] == "verbose_json"
        assert call["timestamp_granularities"] == ["segment", "word"]


def test_short_window_above_threshold_kept_when_decode_is_confident(monkeypatch):
    """Measured: a 2s slice scores no_speech ~0.79 with logprob ~-0.74 and
    the words are the real transcript. The batch threshold stays 0.6."""
    samples = int(1.2 * stt.SAMPLE_RATE)
    by = {
        samples: _speech(
            "Please check the",
            [_Word("Please", 0.0), _Word("check", 0.82), _Word("the", 1.10)],
            prob=0.79,
            logprob=-0.74,
        ),
    }
    transcriber, _partials, _ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == "Please check the"
    assert non_speech is False


def test_high_no_speech_poor_logprob_is_still_dropped(monkeypatch):
    samples = int(1.0 * stt.SAMPLE_RATE)
    by = {
        samples: _speech(
            "test test",
            [_Word("test", 0.0), _Word("test", 0.80)],
            prob=0.85,
            logprob=-1.4,
        ),
    }
    transcriber, partials, _ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == ""
    assert non_speech is True
    assert partials == []


def test_empty_decode_is_non_speech(monkeypatch):
    """2s of digital zeros returns no segments and no text. That must not
    flip non_speech to False just because the score field is absent."""
    samples = int(1.0 * stt.SAMPLE_RATE)
    empty = type("T", (), {"text": "", "words": [], "segments": []})()
    transcriber, partials, _ready = _run(
        _pcm(samples), {}, monkeypatch, {samples: empty}
    )
    try:
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == ""
    assert non_speech is True
    assert partials == []


def test_piled_timestamp_words_are_not_emitted(monkeypatch):
    samples = int(1.2 * stt.SAMPLE_RATE)
    by = {
        samples: _speech(
            "healthy sprint aanya evaluation",
            [
                _Word("healthy", 0.40),
                _Word("sprint", 1.00),
                _Word("aanya", 1.00),
                _Word("evaluation", 1.00),
            ],
            prob=0.08,
        ),
    }
    transcriber, _partials, _ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == "healthy"
    assert non_speech is False


def test_low_no_speech_but_unconfident_decode_is_dropped(monkeypatch):
    """A hallucinated tail can score no_speech_prob well under 0.6. avg_logprob
    at or below the floor is what drops it, and it must not count as speech."""
    samples = int(1.0 * stt.SAMPLE_RATE)
    by = {
        samples: _speech(
            "2.0.4.3.0.",
            [_Word("2", 0.0)],
            prob=0.23,
            logprob=-1.75,
        ),
    }
    transcriber, partials, ready = _run(_pcm(samples), {}, monkeypatch, by)
    try:
        ready.wait(0.3)
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text == ""
    assert non_speech is True
    assert partials == []


def test_text_without_word_timestamps_is_not_lost(monkeypatch):
    """A chunk with text and no word list still stitches from segment text."""
    samples = int(1.0 * stt.SAMPLE_RATE)
    spec = _speech("hello there", [], prob=0.05)
    spec.segments = [
        type(
            "S",
            (),
            {"no_speech_prob": 0.05, "text": "hello there", "start": 0.10},
        )()
    ]
    transcriber, _partials, _ready = _run(
        _pcm(samples), {}, monkeypatch, {samples: spec}
    )
    try:
        text, non_speech = transcriber.finish()
    except Exception:
        transcriber.abort()
        raise
    assert text
    assert "hello" in text
    assert "there" in text
    assert non_speech is False


def test_abort_joins_without_leaking(monkeypatch):
    _install(monkeypatch, {})
    transcriber = stt.StreamingTranscriber(on_partial=None)
    transcriber.feed(_pcm(100))
    transcriber.abort()
    transcriber.abort()
    assert not transcriber._merger.is_alive()
