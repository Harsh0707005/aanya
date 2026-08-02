import os

from .. import markdown_lite
import subprocess
import sys
import tempfile
import wave

from openai import OpenAI

_MODEL = "gpt-4o-mini-tts"
_DEFAULT_VOICE = "sage"
_SPEED = 1.25  # OpenAI TTS playback speed (0.25–4.0; 1.0 is normal)
_SAMPLE_RATE = 24000  # fixed rate for OpenAI TTS's "pcm" response_format

# gpt-4o-mini-tts takes free-form `instructions` steering delivery — tone,
# emotion, pacing, pronunciation. Default to a natural, human, conversational
# style so aanya doesn't sound like it's reading a document. Override per-call
# or globally via VOICE_TTS_INSTRUCTIONS.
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

    The full clip is generated, written to a temp WAV, and played by macOS's
    native `afplay` — NOT via an in-process audio stream. This matters: an
    in-process (sounddevice) player runs a Python audio callback, which the GIL
    starves whenever background task threads are busy (LLM calls, JSON, cursor
    subprocesses) — producing the crackle/stutter/radio-interference. `afplay`
    plays in its own process, so playback stays perfectly smooth no matter what
    Python is doing. `instructions` steers delivery (tone/emotion/pronunciation).
    """
    # Strip formatting before it reaches TTS. aanya's replies are now
    # allowed to contain markdown so the HUD can render them, which means
    # the speech layer has to remove it — otherwise the reader either
    # pronounces the syntax ("star star aanya server star star") or
    # stumbles over it.
    text = markdown_lite.to_plain_text(text).strip()
    if not text:
        return
    voice = os.environ.get("VOICE_TTS_VOICE", _DEFAULT_VOICE)
    instr = instructions or os.environ.get("VOICE_TTS_INSTRUCTIONS") or _DEFAULT_INSTRUCTIONS
    path: str | None = None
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

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            path = tmp.name
        with wave.open(path, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)  # int16
            wav.setframerate(_SAMPLE_RATE)
            wav.writeframes(bytes(buf[:usable]))

        # Native out-of-process playback: smooth regardless of Python/GIL load.
        # Blocks until playback finishes (same contract callers rely on).
        subprocess.run(["afplay", path], check=False)
    except Exception as exc:
        print(f"[voice] warning: TTS failed: {exc}", file=sys.stderr)
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
