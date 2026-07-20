import os

from openai import OpenAI

from .audio import pcm16_to_wav_bytes

_MODEL = "whisper-1"
_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set (needed for voice transcription)")
        _client = OpenAI(api_key=api_key)
    return _client


def transcribe_pcm16(pcm: bytes) -> str:
    """Transcribe raw PCM16 mono audio via the OpenAI transcription API."""
    if not pcm:
        return ""
    wav_bytes = pcm16_to_wav_bytes(pcm)
    result = _get_client().audio.transcriptions.create(
        model=_MODEL,
        file=("utterance.wav", wav_bytes, "audio/wav"),
    )
    return (result.text or "").strip()
