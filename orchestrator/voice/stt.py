import os
import sys
import time

from openai import OpenAI

from .. import stage_log
from . import stt_apple, vocabulary
from .audio import pcm16_to_wav_bytes

_MODEL = "whisper-1"
_client: OpenAI | None = None

# Whisper reliably *invents* text from silence/room noise — the well-known
# artifacts are "you", ". .", "Thank you for watching.", "Please subscribe to my
# channel" (in assorted languages), etc. Without a guard those hallucinations
# reach the manager as genuine spoken commands: one was acted on in real use and
# re-dispatched a background task that was already running.
#
# Rather than blocklist phrases (endless, and language-specific), use Whisper's
# OWN per-segment `no_speech_prob` from verbose_json — the model's judgement that
# the audio contains no speech at all. Measured on this setup:
#     real speech (incl. 10%-volume, and buried in heavy noise): 0.001 - 0.014
#     room noise / pure digital silence:                         0.921 - 0.943
# ~65x separation, so 0.6 sits in a very wide empty band — it cannot plausibly
# discard real speech, while catching the non-speech hallucinations.
_NO_SPEECH_THRESHOLD = 0.6

# Pinning the language stops auto-detect from wandering. Measured slightly
# faster, and it closes off a real failure seen in use: room noise being
# "transcribed" as Turkish or Telugu, which auto-detect happily accepted. Set
# VOICE_STT_LANGUAGE to another ISO code, or to empty for auto-detect.
_DEFAULT_LANGUAGE = "en"


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set (needed for voice transcription)")
        _client = OpenAI(api_key=api_key)
    return _client


def _is_non_speech(result) -> bool:
    """True when Whisper itself reports the audio holds no speech, i.e. the
    transcript is hallucinated. Best-effort: if the field is absent or the shape
    is unexpected, return False so a real transcript is never dropped."""
    segments = getattr(result, "segments", None) or []
    probs = []
    for seg in segments:
        data = seg if isinstance(seg, dict) else getattr(seg, "__dict__", {})
        prob = data.get("no_speech_prob")
        if isinstance(prob, (int, float)):
            probs.append(float(prob))
    if not probs:
        return False
    # Require EVERY segment to look like non-speech, so a real command that
    # happens to end with a silent segment still gets through.
    return min(probs) > _NO_SPEECH_THRESHOLD


def transcribe_pcm16(pcm: bytes) -> str:
    """Transcribe raw PCM16 mono audio via the OpenAI transcription API.

    Returns "" for audio Whisper reports as non-speech, so text hallucinated
    from silence/room noise never reaches the agent as a command. Every caller
    already treats "" as 'nothing was said' and keeps listening.
    """
    if not pcm:
        return ""
    # Native mode (VOICE_STT_ENGINE=apple): transcribe on-device and skip OpenAI
    # entirely. Anything that goes wrong is the same "nothing was said" signal a
    # failed network call already produces, unless VOICE_STT_FALLBACK=whisper.
    audio_s = len(pcm) / 2 / 16000
    if stt_apple.enabled():
        _t0 = time.monotonic()
        text = stt_apple.transcribe_pcm16(pcm)
        if text is not None:
            stage_log.emit("transcription done", f"Apple SpeechAnalyzer (on-device) · {audio_s:.1f}s audio",
                           (time.monotonic() - _t0) * 1000)
            return text
        stage_log.emit("transcription failed", "Apple SpeechAnalyzer", (time.monotonic() - _t0) * 1000)
        if not stt_apple.fallback_to_whisper():
            return ""
    wav_bytes = pcm16_to_wav_bytes(pcm)

    # Bias decoding toward the proper nouns aanya actually deals with — project
    # names, tools, and things she has memories about. Measured: without this,
    # "cadsynq" transcribes as "Biosynth" and "Veloxy" as "Uvara"; with it, both
    # are correct, at no measurable latency cost.
    options = {}
    prompt = vocabulary.hint()
    if prompt:
        options["prompt"] = prompt
    language = os.environ.get("VOICE_STT_LANGUAGE", _DEFAULT_LANGUAGE).strip()
    if language:
        options["language"] = language

    _w0 = time.monotonic()
    try:
        result = _get_client().audio.transcriptions.create(
            model=_MODEL,
            file=("utterance.wav", wav_bytes, "audio/wav"),
            response_format="verbose_json",
            **options,
        )
    except Exception as exc:
        # A dropped wifi packet must not end the session. Transcription is one
        # network call in a long-running loop, and an unhandled error here
        # killed voice mode outright (observed: openai.APIConnectionError took
        # down a running listener). Returning "" is the same signal every
        # caller already handles as "nothing was said" — so aanya simply keeps
        # listening, and the user repeats themselves.
        print(
            f"[voice] could not transcribe ({type(exc).__name__}: "
            f"{str(exc).splitlines()[0][:80]}) — still listening.",
            file=sys.stderr,
            flush=True,
        )
        return ""
    stage_log.emit("transcription done", f"OpenAI {_MODEL} (cloud) · {audio_s:.1f}s audio",
                   (time.monotonic() - _w0) * 1000)
    text = (result.text or "").strip()
    if text and _is_non_speech(result):
        print(
            f"[voice] ignored non-speech audio (whisper hallucination): {text[:60]!r}",
            file=sys.stderr,
            flush=True,
        )
        return ""
    return text
