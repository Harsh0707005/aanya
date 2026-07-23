import os
import sys

import numpy as np
import sounddevice as sd
from openai import OpenAI

_MODEL = "gpt-4o-mini-tts"
_DEFAULT_VOICE = "sage"
_SPEED = 1.25  # OpenAI TTS playback speed (0.25–4.0; 1.0 is normal)
_SAMPLE_RATE = 24000  # fixed rate for OpenAI TTS's "pcm" response_format

# gpt-4o-mini-tts takes free-form `instructions` steering delivery — tone,
# emotion, pacing, pronunciation. Default to a natural, human, conversational
# style so aanya doesn't sound like it's reading a document. Override per-call
# (e.g. to emphasize a word or set an emotion) or globally via
# VOICE_TTS_INSTRUCTIONS.
_DEFAULT_INSTRUCTIONS = (
    "Speak in a warm, natural, conversational tone — like a helpful friend talking to you, "
    "not reading a report. Relaxed, clear, and friendly, with natural intonation and pacing. "
    "Don't sound robotic or list-like."
)

_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set (needed for voice output)")
        _client = OpenAI(api_key=api_key)
    return _client


def speak(text: str, instructions: str | None = None) -> None:
    """Speak text aloud via OpenAI's TTS API.

    The full clip is generated and buffered before playback, then played in one
    shot — this avoids the mid-stream buffer underruns that produced the
    crackle/clicks (old-radio spikes) the streaming version had. `instructions`
    steers delivery (tone/emotion/pronunciation); falls back to
    VOICE_TTS_INSTRUCTIONS then a natural conversational default.
    """
    text = text.strip()
    if not text:
        return
    voice = os.environ.get("VOICE_TTS_VOICE", _DEFAULT_VOICE)
    instr = instructions or os.environ.get("VOICE_TTS_INSTRUCTIONS") or _DEFAULT_INSTRUCTIONS
    try:
        buf = bytearray()
        with _get_client().audio.speech.with_streaming_response.create(
            model=_MODEL,
            voice=voice,
            input=text,
            response_format="pcm",
            speed=_SPEED,
            instructions=instr,
        ) as response:
            for chunk in response.iter_bytes(chunk_size=8192):
                if chunk:
                    buf += chunk

        usable = len(buf) - (len(buf) % 2)  # whole int16 samples only
        if not usable:
            return
        audio = np.frombuffer(bytes(buf[:usable]), dtype=np.int16)
        # Play the whole buffer at once — no underruns, so no crackle.
        sd.play(audio, samplerate=_SAMPLE_RATE)
        sd.wait()  # block until playback finishes (same contract as before)
    except Exception as exc:
        print(f"[voice] warning: TTS failed: {exc}", file=sys.stderr)
