import os
import sys

import numpy as np
import sounddevice as sd
from openai import OpenAI

_MODEL = "gpt-4o-mini-tts"
_DEFAULT_VOICE = "sage"
_SAMPLE_RATE = 24000  # fixed rate for OpenAI TTS's "pcm" response_format
_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set (needed for voice output)")
        _client = OpenAI(api_key=api_key)
    return _client


def speak(text: str) -> None:
    """Speak text aloud via OpenAI's TTS API, streamed to the speakers as audio
    arrives rather than waiting for the full clip to generate first."""
    text = text.strip()
    if not text:
        return
    voice = os.environ.get("VOICE_TTS_VOICE", _DEFAULT_VOICE)
    try:
        with _get_client().audio.speech.with_streaming_response.create(
            model=_MODEL,
            voice=voice,
            input=text,
            response_format="pcm",
        ) as response:
            stream = sd.OutputStream(samplerate=_SAMPLE_RATE, channels=1, dtype="int16")
            stream.start()
            try:
                leftover = b""
                for chunk in response.iter_bytes(chunk_size=4096):
                    if not chunk:
                        continue
                    data = leftover + chunk
                    usable_len = len(data) - (len(data) % 2)  # int16 = 2 bytes
                    leftover = data[usable_len:]
                    if usable_len:
                        stream.write(np.frombuffer(data[:usable_len], dtype=np.int16))
            finally:
                stream.stop()  # blocks until queued audio has finished playing
                stream.close()
    except Exception as exc:
        print(f"[voice] warning: TTS failed: {exc}", file=sys.stderr)
