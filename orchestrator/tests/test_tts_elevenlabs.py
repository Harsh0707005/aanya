"""VOICE_TTS_ENGINE=elevenlabs routes synthesis to ElevenLabs; the default stays OpenAI. No real API calls."""
import io
import wave

import pytest

from orchestrator.voice import tts


class _Resp:
    def __init__(self, status=200, content=b"\x01\x00" * 2400, payload=None):
        self.status_code = status
        self.content = content
        self._payload = payload or {}
        self.text = str(payload or "")

    def json(self):
        return self._payload


def _wav_info(data: bytes):
    with wave.open(io.BytesIO(data)) as w:
        return w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()


def test_default_engine_is_openai(monkeypatch):
    monkeypatch.delenv("VOICE_TTS_ENGINE", raising=False)
    assert tts.engine() == "openai"
    assert "gpt-4o-mini-tts" in tts.engine_label()


def test_elevenlabs_request_shape_and_wav(monkeypatch):
    import requests

    monkeypatch.setenv("VOICE_TTS_ENGINE", "elevenlabs")
    monkeypatch.setenv("ELEVEN_LABS_API_KEY", "k-test")
    monkeypatch.delenv("ELEVEN_LABS_VOICE_ID", raising=False)
    monkeypatch.delenv("ELEVEN_LABS_MODEL", raising=False)
    monkeypatch.setenv("ELEVEN_LABS_SPEED", "5")   # clamped to the API's 1.2 ceiling
    seen = {}

    def fake_post(url, params=None, headers=None, json=None, timeout=None):
        seen.update(url=url, params=params, headers=headers, json=json)
        return _Resp()

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(tts, "_get_client", lambda: pytest.fail("OpenAI must not be used"))
    wav = tts.synthesize_wav_bytes("Hi **there**.")
    assert seen["url"].endswith("/v1/text-to-speech/EXAVITQu4vr4xnSDxMaL")
    assert seen["params"] == {"output_format": "pcm_24000"}
    assert seen["headers"] == {"xi-api-key": "k-test"}
    assert seen["json"]["model_id"] == "eleven_flash_v2_5"
    assert seen["json"]["text"] == "Hi there."          # markdown stripped like the OpenAI path
    assert seen["json"]["voice_settings"]["speed"] == 1.2
    assert _wav_info(wav) == (1, 2, 24000, 2400)
    assert "ElevenLabs eleven_flash_v2_5" in tts.engine_label()


def test_voice_and_model_overrides(monkeypatch):
    import requests

    monkeypatch.setenv("VOICE_TTS_ENGINE", "elevenlabs")
    monkeypatch.setenv("ELEVEN_LABS_API_KEY", "k")
    monkeypatch.setenv("ELEVEN_LABS_VOICE_ID", "voice123")
    monkeypatch.setenv("ELEVEN_LABS_MODEL", "eleven_turbo_v2_5")
    seen = {}
    monkeypatch.setattr(requests, "post", lambda url, **kw: seen.update(url=url, **kw) or _Resp())
    tts.synthesize_wav_bytes("hello")
    assert seen["url"].endswith("/voice123") and seen["json"]["model_id"] == "eleven_turbo_v2_5"


def test_failure_raises_without_fallback(monkeypatch):
    import requests

    monkeypatch.setenv("VOICE_TTS_ENGINE", "elevenlabs")
    monkeypatch.setenv("ELEVEN_LABS_API_KEY", "k")
    monkeypatch.delenv("VOICE_TTS_FALLBACK", raising=False)
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(401, payload={"detail": {"message": "bad key"}}))
    monkeypatch.setattr(tts, "_get_client", lambda: pytest.fail("OpenAI must not be called"))
    with pytest.raises(RuntimeError, match="401.*bad key"):
        tts.synthesize_wav_bytes("hello")


def test_missing_key_message(monkeypatch):
    monkeypatch.setenv("VOICE_TTS_ENGINE", "elevenlabs")
    monkeypatch.delenv("ELEVEN_LABS_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ELEVEN_LABS_API_KEY"):
        tts.synthesize_wav_bytes("hello")


def test_fallback_flag_uses_openai(monkeypatch):
    import requests

    monkeypatch.setenv("VOICE_TTS_ENGINE", "elevenlabs")
    monkeypatch.setenv("ELEVEN_LABS_API_KEY", "k")
    monkeypatch.setenv("VOICE_TTS_FALLBACK", "openai")
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(500, payload={"detail": "boom"}))

    class _Stream:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_bytes(self, chunk_size=0): yield b"\x02\x00" * 100

    class _Client:
        class audio:
            class speech:
                class with_streaming_response:
                    create = staticmethod(lambda **kw: _Stream())

    monkeypatch.setattr(tts, "_get_client", lambda: _Client())
    assert _wav_info(tts.synthesize_wav_bytes("hello"))[3] == 100
