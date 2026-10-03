"""WebSocket ``/transcribe/stream`` — auth, partials, final, non-speech, bad frames.

Uses ``TestClient`` against a reloaded ``orchestrator.server`` app, with the
OpenAI client monkeypatched so no network call is made.
"""

from __future__ import annotations

import importlib
import io
import json
import threading
import wave

from fastapi.testclient import TestClient

from orchestrator.voice import stt

TOKEN = "unit-test-token"


class _Word:
    def __init__(self, word: str, start: float):
        self.word = word
        self.start = start
        self.end = start + 0.2


class _Seg:
    def __init__(self, prob: float):
        self.no_speech_prob = prob


def _speech(text: str, words: list[_Word], prob: float = 0.02):
    return type("T", (), {"text": text, "words": words, "segments": [_Seg(prob)]})()


def _nframes(file_arg) -> int:
    _name, data, _mime = file_arg
    with wave.open(io.BytesIO(data), "rb") as wf:
        return wf.getnframes()


def _pcm(samples: int) -> bytes:
    return b"\x01\x00" * samples


class _Transcriptions:
    def __init__(self, by_frames: dict):
        self.by_frames = by_frames
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def create(self, **kwargs):
        with self._lock:
            self.calls.append(kwargs)
        spec = self.by_frames[_nframes(kwargs["file"])]
        if isinstance(spec, BaseException):
            raise spec
        return spec


class _Client:
    def __init__(self, transcriptions: _Transcriptions):
        self.audio = type("A", (), {"transcriptions": transcriptions})()


def _install(monkeypatch, by_frames: dict) -> _Transcriptions:
    transcriptions = _Transcriptions(by_frames)
    monkeypatch.setattr(stt, "_get_client", lambda: _Client(transcriptions))
    monkeypatch.setattr(stt.vocabulary, "hint", lambda: "cadsynq, aanya")
    monkeypatch.setenv("VOICE_STT_LANGUAGE", "en")
    return transcriptions


def api_client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    return TestClient(srv.app), srv


def test_stream_requires_auth(monkeypatch):
    client, _srv = api_client(monkeypatch)
    with client.websocket_connect("/transcribe/stream") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert msg["error"]


def test_stream_rejects_wrong_token(monkeypatch):
    client, _srv = api_client(monkeypatch)
    with client.websocket_connect("/transcribe/stream?token=wrong") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert msg["error"]


def test_stream_partial_before_end_then_final(monkeypatch):
    client, _srv = api_client(monkeypatch)
    chunk = stt._CHUNK_SAMPLES
    remainder = chunk - stt._HOP_SAMPLES
    _install(
        monkeypatch,
        {
            chunk: _speech("hello", [_Word("hello", 0.40)]),
            remainder: _speech("world", [_Word("world", 0.10)]),
        },
    )
    with client.websocket_connect(f"/transcribe/stream?token={TOKEN}") as ws:
        ws.send_bytes(_pcm(chunk))
        first = ws.receive_json()
        assert first["type"] == "partial", first
        assert "hello" in first["text"]
        ws.send_text(json.dumps({"type": "end"}))
        final = None
        seen_partial_before_final = True
        for _ in range(8):
            msg = ws.receive_json()
            if msg["type"] == "partial":
                assert final is None
                continue
            final = msg
            break
        assert final is not None
        assert final["type"] == "final"
        assert final["non_speech"] is False
        assert final["text"] == "hello world"
        assert seen_partial_before_final


def test_stream_silence_is_non_speech(monkeypatch):
    client, _srv = api_client(monkeypatch)
    samples = int(3.0 * stt.SAMPLE_RATE)
    chunk = stt._CHUNK_SAMPLES
    final = samples - stt._HOP_SAMPLES
    hallucination = _speech(
        "test test",
        [_Word("test", 0.10), _Word("test", 0.40)],
        prob=0.90,
    )
    _install(monkeypatch, {chunk: hallucination, final: hallucination})
    with client.websocket_connect(f"/transcribe/stream?token={TOKEN}") as ws:
        ws.send_bytes(_pcm(samples))
        ws.send_text(json.dumps({"type": "end"}))
        msg = ws.receive_json()
        assert msg == {"type": "final", "text": "", "non_speech": True}


def test_stream_malformed_text_frame_is_an_error(monkeypatch):
    client, _srv = api_client(monkeypatch)
    _install(monkeypatch, {})
    with client.websocket_connect(f"/transcribe/stream?token={TOKEN}") as ws:
        ws.send_text("not json {")
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert msg["error"]
