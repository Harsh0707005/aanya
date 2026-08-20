"""Hermetic tests for audio_transcribe (OpenAI + ffmpeg mocked; no live network)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools.audio_transcribe import (
    _VALID_ACTIONS,
    _audio_transcribe,
    _clean_repetition_loops,
    _plan_chunk_windows,
    _stitch_transcripts,
    main,
)


def _parse(raw: str) -> dict:
    assert not raw.startswith("error:"), raw
    return json.loads(raw)


def _touch_audio(folder: Path, name: str, content: bytes = b"fake-audio") -> Path:
    p = folder / name
    p.write_bytes(content)
    return p


class _FakeTranscription:
    def __init__(self, text: str, language: str = "en", duration: float = 12.5):
        self.text = text
        self.language = language
        self.duration = duration

    def model_dump(self) -> dict:
        return {"text": self.text, "language": self.language, "duration": self.duration}


@pytest.fixture
def outdir(tmp_path: Path) -> Path:
    d = tmp_path / "Transcripts"
    d.mkdir()
    return d


@pytest.fixture
def isolated(monkeypatch, outdir: Path, tmp_path: Path):
    """No ffmpeg, no network; deterministic timestamps; tiny fake files transcribe."""

    def fake_transcribe(path, *, model, language=None, prompt=None):
        return {
            "text": f"transcript of {Path(path).name}",
            "language": language or "en",
            "duration": 12.5,
        }

    def fake_translate(path, *, prompt=None):
        return {
            "text": f"english translation of {Path(path).name}",
            "language": "en",
            "duration": 9.0,
        }

    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._call_openai_transcription",
        fake_transcribe,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._call_openai_translation",
        fake_translate,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._maybe_normalize",
        lambda src, dest, cancel_event=None: src,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._probe_duration",
        lambda path, cancel_event=None: 12.5,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._timestamp",
        lambda: "20260101_120000",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    return {"outdir": outdir, "tmp": tmp_path}


# ---------------------------------------------------------------------------
# Concrete requests
# ---------------------------------------------------------------------------


def test_transcribe_new_recording_14_m4a(isolated, tmp_path, outdir):
    """Concrete request 1: Transcribe /Users/harshmaster/Downloads/New Recording 14.m4a"""
    audio = _touch_audio(tmp_path, "New Recording 14.m4a")
    raw = _audio_transcribe(
        action="transcribe_file",
        path=str(audio),
        output_dir=str(outdir),
    )
    data = _parse(raw)
    assert "transcript of New Recording 14.m4a" in data["transcript"]
    assert data["duration_seconds"] == 12.5
    assert data["language"] == "en"
    saved = Path(data["saved_to"])
    assert saved.is_file()
    assert saved.parent == outdir
    assert "New_Recording_14" in saved.name or "New Recording 14" in saved.stem or "New_Recording" in saved.name
    assert saved.read_text(encoding="utf-8").startswith("transcript of New Recording 14.m4a")


def test_transcribe_meeting_mp3_with_summarize(isolated, tmp_path, outdir, monkeypatch):
    """Concrete request 2: Transcribe /path/to/meeting.mp3 with summarize=true"""

    class FakeResponse:
        content = (
            "The meeting covered Q2 goals and hiring.\n"
            "Key points:\n- Hire two engineers\n- Ship the beta in May"
        )
        model = "fake"
        tool_calls = []
        raw = {}

    class FakeProvider:
        def complete(self, messages, tools=None, system=None):
            assert system
            assert "Transcript:" in messages[0].content
            return FakeResponse()

    monkeypatch.setattr(
        "orchestrator.config.load_provider",
        lambda: FakeProvider(),
    )

    audio = _touch_audio(tmp_path, "meeting.mp3")
    raw = _audio_transcribe(
        action="transcribe_file",
        path=str(audio),
        summarize=True,
        output_dir=str(outdir),
    )
    data = _parse(raw)
    assert "transcript of meeting.mp3" in data["transcript"]
    assert "Q2 goals" in data["summary"]
    assert "Key points" in data["summary"]
    saved_text = Path(data["saved_to"]).read_text(encoding="utf-8")
    assert "--- summary ---" in saved_text
    assert "Q2 goals" in saved_text


def test_transcribe_files_two_recordings(isolated, tmp_path, outdir):
    """Concrete request 3: transcribe_files(paths=['audio1.wav', 'audio2.m4a'])"""
    a = _touch_audio(tmp_path, "audio1.wav")
    b = _touch_audio(tmp_path, "audio2.m4a")
    raw = _audio_transcribe(
        action="transcribe_files",
        paths=[str(a), str(b)],
        output_dir=str(outdir),
    )
    data = _parse(raw)
    assert data["count"] == 2
    sources = {item["source"] for item in data["results"]}
    assert str(a.resolve()) in sources
    assert str(b.resolve()) in sources
    texts = [item["transcript"] for item in data["results"]]
    assert any("audio1.wav" in t for t in texts)
    assert any("audio2.m4a" in t for t in texts)
    for item in data["results"]:
        assert Path(item["saved_to"]).is_file()
        assert "error" not in item


# ---------------------------------------------------------------------------
# Additional actions (comprehensive OpenAI audio + local store coverage)
# ---------------------------------------------------------------------------


def test_translate_file(isolated, tmp_path, outdir):
    audio = _touch_audio(tmp_path, "spanish_meeting.mp3")
    raw = _audio_transcribe(
        action="translate_file",
        path=str(audio),
        output_dir=str(outdir),
    )
    data = _parse(raw)
    assert data["translated_to_english"] is True
    assert data["language"] == "en"
    assert "english translation of spanish_meeting.mp3" in data["transcript"]
    assert data["model"] == "whisper-1"
    assert Path(data["saved_to"]).is_file()


def test_list_models_falls_back_to_known_set(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    class Boom:
        def models(self):  # pragma: no cover
            raise AssertionError("should be accessed as .models.list")

    def boom_client():
        client = MagicMock()
        client.models.list.side_effect = RuntimeError("network down")
        return client

    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._openai_client", boom_client,
    )
    raw = _audio_transcribe(action="list_models")
    data = _parse(raw)
    assert "whisper-1" in data["models"]
    assert "gpt-4o-mini-transcribe" in data["models"]
    assert data["default"] == "gpt-4o-mini-transcribe"
    assert data["translate_model"] == "whisper-1"


def test_list_models_live_inventory(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    class Model:
        def __init__(self, id):
            self.id = id

    client = MagicMock()
    listed = MagicMock()
    listed.data = [Model("whisper-1"), Model("gpt-4o-mini-transcribe"), Model("gpt-4o")]
    client.models.list.return_value = listed
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._openai_client", lambda: client,
    )
    data = _parse(_audio_transcribe(action="list_models"))
    assert "whisper-1" in data["models"]
    assert "gpt-4o-mini-transcribe" in data["models"]
    assert "gpt-4o" not in data["models"]  # not a transcribe model


def test_list_get_search_delete_transcripts(isolated, outdir):
    (outdir / "standup_20260101.txt").write_text("we shipped the beta yesterday", encoding="utf-8")
    (outdir / "notes_other.txt").write_text("grocery list: milk", encoding="utf-8")

    listed = _parse(_audio_transcribe(action="list_transcripts", output_dir=str(outdir)))
    assert listed["count"] == 2
    names = {row["name"] for row in listed["transcripts"]}
    assert "standup_20260101.txt" in names

    got = _parse(_audio_transcribe(
        action="get_transcript",
        path="standup_20260101.txt",
        output_dir=str(outdir),
    ))
    assert "shipped the beta" in got["text"]

    found = _parse(_audio_transcribe(
        action="search_transcripts",
        query="beta",
        output_dir=str(outdir),
    ))
    assert found["count"] == 1
    assert found["matches"][0]["name"] == "standup_20260101.txt"
    assert "beta" in found["matches"][0]["snippet"]

    deleted = _parse(_audio_transcribe(
        action="delete_transcript",
        path="standup_20260101.txt",
        output_dir=str(outdir),
    ))
    assert "standup_20260101.txt" in deleted["deleted"]
    assert not (outdir / "standup_20260101.txt").exists()
    assert (outdir / "notes_other.txt").exists()


def test_summarize_transcript_action(isolated, outdir, monkeypatch):
    saved = outdir / "call.txt"
    saved.write_text("Alice: let's raise the budget.\nBob: agreed, plus ten percent.\n", encoding="utf-8")

    class FakeResponse:
        content = "They agreed to raise the budget by ten percent.\nKey points:\n- Budget up 10%"
        model = "fake"
        tool_calls = []
        raw = {}

    class FakeProvider:
        def complete(self, messages, tools=None, system=None):
            return FakeResponse()

    monkeypatch.setattr("orchestrator.config.load_provider", lambda: FakeProvider())
    data = _parse(_audio_transcribe(
        action="summarize_transcript",
        path=str(saved),
        output_dir=str(outdir),
    ))
    assert "ten percent" in data["summary"]
    assert data["path"].endswith("call.txt")


# ---------------------------------------------------------------------------
# Chunking / stitching / cancellation / errors
# ---------------------------------------------------------------------------


def test_stitch_drops_overlap():
    joined = _stitch_transcripts(
        ["hello from the first chunk and then", "and then the second chunk continues"]
    )
    assert joined == "hello from the first chunk and then the second chunk continues"


# ---------------------------------------------------------------------------
# Hallucinated repetition-loop cleanup
# ---------------------------------------------------------------------------


def test_clean_repetition_loops_collapses_phrase():
    looped = " ".join(["thank you"] * 8)
    assert _clean_repetition_loops(looped) == "thank you"


def test_clean_repetition_loops_collapses_multi_sentence_block():
    block = "I'll see you next week. Take care."
    looped = " ".join([block] * 6)
    cleaned = _clean_repetition_loops(looped)
    assert cleaned == block
    assert cleaned.lower().count("next week") == 1
    assert cleaned.lower().count("take care") == 1


def test_clean_repetition_loops_collapses_single_word_run():
    looped = " ".join(["yeah"] * 12)
    assert _clean_repetition_loops(looped) == "yeah"


def test_clean_repetition_loops_collapses_short_sentence_run():
    looped = " ".join(["Okay."] * 7)
    assert _clean_repetition_loops(looped) == "Okay."


def test_clean_repetition_loops_keeps_content_before_trailing_loop():
    real = "Hello everyone, welcome to the call. We shipped the beta yesterday."
    tail = " ".join(["Thank you."] * 10)
    cleaned = _clean_repetition_loops(f"{real} {tail}")
    assert "welcome to the call" in cleaned
    assert "shipped the beta" in cleaned
    assert cleaned.count("Thank you.") == 1
    assert "Thank you. Thank you." not in cleaned


def test_clean_repetition_loops_preserves_normal_text():
    text = (
        "Alice opened the meeting and Bob recapped last week. "
        "They agreed to hire two engineers and ship the beta in May."
    )
    assert _clean_repetition_loops(text) == text


def test_clean_repetition_loops_preserves_natural_doubled_words():
    text = "No no, that's not what I meant — wait wait, let me think."
    assert _clean_repetition_loops(text) == text


def test_clean_repetition_loops_empty_and_whitespace():
    assert _clean_repetition_loops("") == ""
    assert _clean_repetition_loops("   ") == "   "
    assert _clean_repetition_loops("hello") == "hello"


def test_clean_repetition_loops_is_case_insensitive_but_keeps_first_copy():
    looped = "Thank you. thank you. THANK YOU. Thank you."
    cleaned = _clean_repetition_loops(looped)
    assert cleaned == "Thank you."


def test_transcribe_file_cleans_loops_before_save(isolated, tmp_path, outdir, monkeypatch):
    """Final stitched transcript is cleaned before the payload and the saved file."""
    audio = _touch_audio(tmp_path, "silence_tail.m4a")
    looped = (
        "The meeting is adjourned. "
        + " ".join(["Thank you for listening."] * 8)
    )

    def fake_transcribe(path, *, model, language=None, prompt=None):
        return {"text": looped, "language": "en", "duration": 12.5}

    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._call_openai_transcription",
        fake_transcribe,
    )
    data = _parse(_audio_transcribe(
        action="transcribe_file",
        path=str(audio),
        output_dir=str(outdir),
    ))
    assert data["transcript"] == "The meeting is adjourned. Thank you for listening."
    saved = Path(data["saved_to"]).read_text(encoding="utf-8")
    assert saved.startswith("The meeting is adjourned. Thank you for listening.")
    assert saved.count("Thank you for listening.") == 1


def test_chunked_transcript_cleans_loops_after_stitch(
    isolated, tmp_path, outdir, monkeypatch,
):
    audio = _touch_audio(tmp_path, "long_lecture.mp3")
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._file_size",
        lambda path: 25 * 1024 * 1024,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._probe_duration",
        lambda path, cancel_event=None: 90.0,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._plan_chunk_windows",
        lambda duration, chunk_seconds=600, overlap_seconds=1.5: [(0.0, 50.0), (48.5, 90.0)],
    )

    def fake_extract(src, start, end, dest, cancel_event=None):
        dest.write_bytes(b"chunk")
        return None

    parts = iter([
        "hello from chunk one and then",
        "and then " + " ".join(["bye now"] * 6),
    ])

    def fake_transcribe(path, *, model, language=None, prompt=None):
        return {"text": next(parts), "language": "en", "duration": 40}

    monkeypatch.setattr("orchestrator.tools.audio_transcribe._extract_chunk", fake_extract)
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._call_openai_transcription",
        fake_transcribe,
    )
    data = _parse(_audio_transcribe(
        action="transcribe_file",
        path=str(audio),
        output_dir=str(outdir),
    ))
    assert data["transcript"] == "hello from chunk one and then bye now"
    assert Path(data["saved_to"]).read_text(encoding="utf-8").count("bye now") == 1


def test_plan_chunk_windows_overlap():
    windows = _plan_chunk_windows(1300, chunk_seconds=600, overlap_seconds=1.5)
    assert windows[0] == (0.0, 600.0)
    # next window starts 1.5s before the previous end
    assert windows[1][0] == pytest.approx(598.5)
    assert windows[-1][1] == pytest.approx(1300)


def test_large_file_is_chunked_and_stitched(isolated, tmp_path, outdir, monkeypatch):
    audio = _touch_audio(tmp_path, "long_lecture.mp3")
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._file_size",
        lambda path: 25 * 1024 * 1024,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._probe_duration",
        lambda path, cancel_event=None: 90.0,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._plan_chunk_windows",
        lambda duration, chunk_seconds=600, overlap_seconds=1.5: [(0.0, 50.0), (48.5, 90.0)],
    )

    extracted: list[tuple[float, float]] = []

    def fake_extract(src, start, end, dest, cancel_event=None):
        extracted.append((start, end))
        dest.write_bytes(b"chunk")
        return None

    texts = iter(["hello from chunk one and then", "and then chunk two ends here"])

    def fake_transcribe(path, *, model, language=None, prompt=None):
        return {"text": next(texts), "language": "en", "duration": 40}

    monkeypatch.setattr("orchestrator.tools.audio_transcribe._extract_chunk", fake_extract)
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._call_openai_transcription",
        fake_transcribe,
    )

    data = _parse(_audio_transcribe(
        action="transcribe_file",
        path=str(audio),
        output_dir=str(outdir),
    ))
    assert extracted == [(0.0, 50.0), (48.5, 90.0)]
    assert data["transcript"] == "hello from chunk one and then chunk two ends here"


def test_cancel_during_chunking_returns_cancelled(isolated, tmp_path, outdir, monkeypatch):
    audio = _touch_audio(tmp_path, "long.m4a")
    event = threading.Event()
    event.set()
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._file_size",
        lambda path: 25 * 1024 * 1024,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._probe_duration",
        lambda path, cancel_event=None: 90.0,
    )
    raw = _audio_transcribe(
        action="transcribe_file",
        path=str(audio),
        output_dir=str(outdir),
        cancel_event=event,
    )
    assert raw == "(cancelled)"


def test_missing_file(isolated, tmp_path, outdir):
    raw = _audio_transcribe(
        action="transcribe_file",
        path=str(tmp_path / "nope.m4a"),
        output_dir=str(outdir),
    )
    assert raw.startswith("error:")
    assert "no such file" in raw


def test_unsupported_extension(isolated, tmp_path, outdir):
    bad = tmp_path / "notes.pdf"
    bad.write_bytes(b"%PDF")
    raw = _audio_transcribe(
        action="transcribe_file",
        path=str(bad),
        output_dir=str(outdir),
    )
    assert raw.startswith("error:")
    assert "unsupported" in raw


def test_transcribe_file_requires_path(isolated):
    raw = _audio_transcribe(action="transcribe_file")
    assert raw.startswith("error:")
    assert "path is required" in raw


def test_transcribe_files_requires_paths(isolated):
    raw = _audio_transcribe(action="transcribe_files", paths=[])
    assert raw.startswith("error:")
    assert "paths is required" in raw


def test_unknown_action(isolated):
    raw = _audio_transcribe(action="explode")
    assert raw.startswith("error:")
    assert "unknown action" in raw
    for act in _VALID_ACTIONS:
        assert act in raw


def test_language_and_prompt_passed_through(isolated, tmp_path, outdir, monkeypatch):
    audio = _touch_audio(tmp_path, "hi_talk.m4a")
    seen: dict = {}

    def fake_transcribe(path, *, model, language=None, prompt=None):
        seen["model"] = model
        seen["language"] = language
        seen["prompt"] = prompt
        return {"text": "नमस्ते", "language": language or "hi", "duration": 3}

    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._call_openai_transcription",
        fake_transcribe,
    )
    data = _parse(_audio_transcribe(
        action="transcribe_file",
        path=str(audio),
        language="hi",
        prompt="Indian names: Aanya, Veloxy",
        output_dir=str(outdir),
        model="whisper-1",
    ))
    assert seen["language"] == "hi"
    assert "Aanya" in seen["prompt"]
    assert seen["model"] == "whisper-1"
    assert data["language"] == "hi"


def test_missing_api_key_surfaces_as_error(monkeypatch, tmp_path, outdir):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    audio = _touch_audio(tmp_path, "x.mp3")

    def boom(*args, **kwargs):
        raise RuntimeError("OPENAI_API_KEY is not set")

    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._call_openai_transcription", boom,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._maybe_normalize",
        lambda src, dest, cancel_event=None: src,
    )
    monkeypatch.setattr(
        "orchestrator.tools.audio_transcribe._probe_duration",
        lambda path, cancel_event=None: 1.0,
    )
    raw = _audio_transcribe(
        action="transcribe_file", path=str(audio), output_dir=str(outdir),
    )
    assert raw.startswith("error:")
    assert "OPENAI_API_KEY" in raw


def test_cli_single_path(isolated, tmp_path, outdir, capsys):
    audio = _touch_audio(tmp_path, "clip.wav")
    code = main([str(audio), "--output-dir", str(outdir)])
    assert code == 0
    printed = capsys.readouterr().out
    data = _parse(printed)
    assert "clip.wav" in data["transcript"]


def test_cli_multiple_paths(isolated, tmp_path, outdir, capsys):
    a = _touch_audio(tmp_path, "a.wav")
    b = _touch_audio(tmp_path, "b.m4a")
    code = main([str(a), str(b), "--output-dir", str(outdir)])
    assert code == 0
    data = _parse(capsys.readouterr().out)
    assert data["count"] == 2


def test_tool_registers():
    from orchestrator.tools.registry import registered_names

    assert "audio_transcribe" in registered_names()
