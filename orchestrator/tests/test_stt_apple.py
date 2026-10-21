"""VOICE_STT_ENGINE=apple switches transcription to the on-device engine and leaves the default untouched."""
import io
import wave

import pytest

from orchestrator.voice import stt_apple


def _wav_bytes(seconds=0.2):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))
    return buf.getvalue()


def test_non_wav_is_not_handled_natively(monkeypatch):
    monkeypatch.setenv("VOICE_STT_ENGINE", "apple")
    assert stt_apple.transcribe_wav_bytes(b"\x1aE\xdf\xa3webm-ish") is None


def test_unmapped_language_defers_to_whisper(monkeypatch):
    monkeypatch.setenv("VOICE_STT_ENGINE", "apple")
    monkeypatch.setenv("VOICE_STT_LANGUAGE", "hi")
    assert stt_apple.transcribe_wav_path("/nonexistent.wav") is None


def test_server_transcribe_native_and_default(monkeypatch):
    from orchestrator import chat_api

    monkeypatch.setenv("VOICE_STT_ENGINE", "apple")
    monkeypatch.delenv("VOICE_STT_FALLBACK", raising=False)
    monkeypatch.setattr(stt_apple, "supported", lambda: True)
    monkeypatch.setattr(stt_apple, "transcribe_wav_bytes", lambda data: "native text")
    assert chat_api.transcribe_bytes(_wav_bytes(), "a.wav", "audio/wav") == "native text"
    monkeypatch.setattr(stt_apple, "transcribe_wav_bytes", lambda data: None)
    assert chat_api.transcribe_bytes(_wav_bytes(), "a.wav", "audio/wav") == ""


@pytest.mark.skipif(not stt_apple.supported(), reason="needs macOS")
def test_real_engine_hears_speech(monkeypatch, tmp_path):
    import shutil, subprocess
    if not shutil.which("say"):
        pytest.skip("no say")
    monkeypatch.setenv("VOICE_STT_ENGINE", "apple")
    monkeypatch.setenv("VOICE_STT_LANGUAGE", "en")
    wav = tmp_path / "a.wav"
    subprocess.run(["say", "-o", str(wav), "--file-format=WAVE", "--data-format=LEI16@16000", "what time is it right now"], check=True)
    text = stt_apple.transcribe_wav_path(str(wav))
    if text is None:
        pytest.skip("Apple speech helper unavailable here")
    assert "time" in text.lower()


def test_stage_logs_off_in_production_and_when_disabled(monkeypatch, capsys):
    from orchestrator import stage_log

    monkeypatch.setenv("AANYA_STAGE_LOGS", "0")
    stage_log.emit("x", "y", 5)
    assert capsys.readouterr().err == ""
    monkeypatch.delenv("AANYA_STAGE_LOGS")
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    stage_log.emit("x", "y", 5)
    assert capsys.readouterr().err == ""
    monkeypatch.setenv("AANYA_DEPLOYMENT", "dev")
    stage_log.emit("x", "y", 5)
    assert "⏱ x · y · 5 ms" in capsys.readouterr().err


def test_chat_run_emits_stage_breakdown(monkeypatch, capsys):
    from orchestrator import core
    from orchestrator.providers.base import Response

    class _P:
        def complete(self, messages, tools=None, system=None):
            return Response(content="ok", tool_calls=[], model="fake-model",
                            usage={"input": 1000, "output": 5, "cache_read": 900})

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: _P())
    monkeypatch.setenv("AANYA_NO_LEARN", "1")
    core.run("say ok")
    err = capsys.readouterr().err
    assert "chat: context ready" in err
    assert "chat: model call 1" in err and "fake-model" in err and "90% cached" in err
    assert "chat processing done" in err and "total" in err and "model" in err
