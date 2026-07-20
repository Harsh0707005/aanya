import os
import sys

import numpy as np
import sounddevice as sd
from openai import OpenAI

_MODEL = "gpt-4o-mini-tts"
_DEFAULT_VOICE = "sage"
_SPEED = 1.25  # OpenAI TTS playback speed (0.25–4.0; 1.0 is normal)
_SAMPLE_RATE = 24000  # fixed rate for OpenAI TTS's "pcm" response_format

# Accumulate this much audio before starting playback. The first network
# chunk takes ~1s and the early chunks trickle in, but steady-state
# generation runs several times faster than realtime — so starting playback
# on the very first chunk underruns instantly (you hear the first fragment
# glitch/repeat before real speech begins), while a small cushion lets the
# rest of the stream stay comfortably ahead of playback. ~0.7s costs only a
# couple hundred ms of extra startup latency and removes the glitch.
_PREBUFFER_BYTES = int(_SAMPLE_RATE * 0.7) * 2  # int16 mono = 2 bytes/sample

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
    """Speak text aloud via OpenAI's TTS API, streamed to the speakers with a
    small prebuffer so playback doesn't underrun at the start."""
    text = text.strip()
    if not text:
        return
    voice = os.environ.get("VOICE_TTS_VOICE", _DEFAULT_VOICE)
    stream: sd.OutputStream | None = None
    try:
        with _get_client().audio.speech.with_streaming_response.create(
            model=_MODEL,
            voice=voice,
            input=text,
            response_format="pcm",
            speed=_SPEED,
        ) as response:
            pending = bytearray()  # buffered bytes not yet written to the device

            def _flush() -> None:
                # Write only whole int16 samples; a chunk can split a sample
                # across boundaries, so the trailing odd byte waits for more.
                usable = len(pending) - (len(pending) % 2)
                if usable:
                    stream.write(np.frombuffer(bytes(pending[:usable]), dtype=np.int16))
                    del pending[:usable]

            for chunk in response.iter_bytes(chunk_size=4096):
                if not chunk:
                    continue
                pending += chunk
                if stream is None:
                    if len(pending) < _PREBUFFER_BYTES:
                        continue  # keep filling the cushion before playback starts
                    stream = sd.OutputStream(samplerate=_SAMPLE_RATE, channels=1, dtype="int16")
                    stream.start()
                _flush()

            # Clip shorter than the prebuffer threshold: playback never started.
            if pending and stream is None:
                stream = sd.OutputStream(samplerate=_SAMPLE_RATE, channels=1, dtype="int16")
                stream.start()
                _flush()
    except Exception as exc:
        print(f"[voice] warning: TTS failed: {exc}", file=sys.stderr)
    finally:
        if stream is not None:
            stream.stop()  # blocks until queued audio has finished playing
            stream.close()
