import io
import os

from .. import markdown_lite
import subprocess
import sys
import tempfile
import threading
import wave

from openai import OpenAI

_MODEL = "gpt-4o-mini-tts"
_DEFAULT_VOICE = "sage"
# OpenAI TTS rejects input over 2000 tokens (real failure: a background task's
# full research report — 2817 tokens — hit the API and 400'd, so the result was
# never spoken at all). Cap what reaches TTS to a safe length, cut at a sentence
# boundary; the HUD/terminal still shows the full text. ~3500 chars ≈ 900 tokens.
_TTS_MAX_CHARS = 3500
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

# The running `afplay` process, so playback can be cut short. Barge-in (the
# user talking over aanya) needs to stop the audio the instant it's detected;
# without a handle on the process there is nothing to stop.
_player: subprocess.Popen | None = None
_player_lock = threading.Lock()
_interrupted = threading.Event()
_in_flight = threading.Event()   # a speak() call is somewhere between entry and exit


def stop_playback() -> bool:
    """Cut off whatever is being spoken right now. Safe to call at any time,
    from any thread; a no-op when nothing is playing. Returns whether it
    actually stopped something."""
    with _player_lock:
        if not _in_flight.is_set():
            return False  # nothing being spoken; leave the flag alone
        # Set the flag even when no process is playing yet: generating the
        # audio takes seconds (measured ~4s for a long reply), and an
        # interruption during that window has to abort the playback that is
        # about to start, not be silently dropped.
        _interrupted.set()
        proc = _player
        if proc is None or proc.poll() is not None:
            return True
        try:
            proc.kill()
        except OSError:
            pass
        return True


def was_interrupted() -> bool:
    """Whether the last speak() call was cut short rather than finishing."""
    return _interrupted.is_set()


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set (needed for voice output)")
        _client = OpenAI(api_key=api_key)
    return _client


def _prepare_text(text: str) -> str:
    """The text-shaping half of speak(): strip the markdown aanya is allowed to
    emit, then cap at a length OpenAI's TTS will accept, cutting on a sentence
    boundary. Split out so the HTTP endpoint and local playback synthesize from
    IDENTICAL input — a different prompt here would make the app sound like a
    different assistant."""
    text = markdown_lite.to_plain_text(text).strip()
    if len(text) > _TTS_MAX_CHARS:
        cut = text[:_TTS_MAX_CHARS]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind(".\n"))
        text = (cut[: end + 1] if end > _TTS_MAX_CHARS // 2 else cut).rstrip()
    return text


# --- ElevenLabs (opt-in) ---------------------------------------------------
# VOICE_TTS_ENGINE=elevenlabs switches the spoken voice to ElevenLabs; unset or
# "openai" keeps the OpenAI path above exactly as it was. The API key is
# ELEVEN_LABS_API_KEY. Everything else is optional:
#   ELEVEN_LABS_VOICE_ID  default Sarah (a stock female voice every key can use)
#   ELEVEN_LABS_MODEL     default eleven_flash_v2_5 (the low-latency model)
#   ELEVEN_LABS_SPEED     default 1.1 (the API accepts 0.7 - 1.2)
# ElevenLabs has no free-text delivery `instructions`, so those are ignored on
# this path. VOICE_TTS_FALLBACK=openai lets a failed ElevenLabs call retry on OpenAI.
_ELEVEN_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice}"
_ELEVEN_DEFAULT_VOICE = "EXAVITQu4vr4xnSDxMaL"   # Sarah
_ELEVEN_DEFAULT_MODEL = "eleven_flash_v2_5"
_ELEVEN_DEFAULT_SPEED = 1.1
_ELEVEN_TIMEOUT_S = 30.0


def engine() -> str:
    return "elevenlabs" if (os.environ.get("VOICE_TTS_ENGINE") or "").strip().lower() in (
        "elevenlabs", "eleven_labs", "eleven", "11labs") else "openai"


def engine_label() -> str:
    """Human-readable name of the engine that will speak, for dev logs."""
    if engine() == "elevenlabs":
        return f"ElevenLabs {os.environ.get('ELEVEN_LABS_MODEL') or _ELEVEN_DEFAULT_MODEL}"
    return f"OpenAI {_MODEL}"


def _fallback_to_openai() -> bool:
    return (os.environ.get("VOICE_TTS_FALLBACK") or "").strip().lower() == "openai"


def _pcm_to_wav(pcm: bytes) -> bytes:
    usable = len(pcm) - (len(pcm) % 2)  # whole int16 samples only
    if not usable:
        return b""
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)  # int16
        wav.setframerate(_SAMPLE_RATE)
        wav.writeframes(pcm[:usable])
    return out.getvalue()


def _synthesize_elevenlabs(text: str) -> bytes:
    import requests

    key = os.environ.get("ELEVEN_LABS_API_KEY")
    if not key:
        raise RuntimeError("ELEVEN_LABS_API_KEY is not set (needed for ElevenLabs voice output)")
    voice = (os.environ.get("ELEVEN_LABS_VOICE_ID") or _ELEVEN_DEFAULT_VOICE).strip()
    model = (os.environ.get("ELEVEN_LABS_MODEL") or _ELEVEN_DEFAULT_MODEL).strip()
    try:
        speed = float(os.environ.get("ELEVEN_LABS_SPEED") or _ELEVEN_DEFAULT_SPEED)
    except ValueError:
        speed = _ELEVEN_DEFAULT_SPEED
    speed = max(0.7, min(1.2, speed))
    resp = requests.post(
        _ELEVEN_URL.format(voice=voice),
        params={"output_format": "pcm_24000"},   # raw 24 kHz mono PCM16, same shape as the OpenAI path
        headers={"xi-api-key": key},
        json={"text": text, "model_id": model, "voice_settings": {"speed": speed}},
        timeout=_ELEVEN_TIMEOUT_S,
    )
    if resp.status_code != 200:
        detail = ""
        try:
            body = resp.json().get("detail")
            detail = body.get("message") if isinstance(body, dict) else str(body)
        except Exception:
            detail = (resp.text or "")[:160]
        raise RuntimeError(f"ElevenLabs TTS failed ({resp.status_code}): {detail}")
    return _pcm_to_wav(resp.content)


def synthesize_wav_bytes(text: str, instructions: str | None = None) -> bytes:
    """Synthesize `text` and return a complete 24 kHz mono PCM16 WAV.

    This is the ONE place the spoken voice is produced. Local playback
    (`speak()` below, via afplay) and the server's `POST /speak` (used by the
    desktop app's built-in voice engine, which must not ship an API key) both
    call it, so "she sounds the same" is structural rather than a promise.

    Returns b"" when there is nothing to say. Raises on API failure — callers
    decide how to degrade.
    """
    text = _prepare_text(text)
    if not text:
        return b""
    if engine() == "elevenlabs":
        try:
            return _synthesize_elevenlabs(text)
        except Exception as exc:
            if not _fallback_to_openai():
                raise
            print(f"[voice] ElevenLabs failed ({str(exc)[:120]}) — falling back to OpenAI TTS",
                  file=sys.stderr, flush=True)
    voice = os.environ.get("VOICE_TTS_VOICE", _DEFAULT_VOICE)
    instr = instructions or os.environ.get("VOICE_TTS_INSTRUCTIONS") or _DEFAULT_INSTRUCTIONS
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

    try:
        from .. import metering

        metering.record_units("openai", _MODEL, "tts_1k_chars", len(text) / 1000.0, what="text-to-speech")
    except Exception:
        pass
    return _pcm_to_wav(bytes(buf))


def speak(text: str, instructions: str | None = None) -> bool:
    """Speak text aloud via OpenAI's TTS API.

    The full clip is generated, written to a temp WAV, and played by macOS's
    native `afplay` — NOT via an in-process audio stream. This matters: an
    in-process (sounddevice) player runs a Python audio callback, which the GIL
    starves whenever background task threads are busy (LLM calls, JSON, cursor
    subprocesses) — producing the crackle/stutter/radio-interference. `afplay`
    plays in its own process, so playback stays perfectly smooth no matter what
    Python is doing. `instructions` steers delivery (tone/emotion/pronunciation).
    """
    # Fresh call, fresh state. Without this the flag latches: one barge-in
    # would leave _interrupted set forever, and the guard before Popen below
    # would then abort EVERY later clip — she would simply stop speaking.
    _interrupted.clear()
    _in_flight.set()
    path: str | None = None
    try:
        wav_bytes = synthesize_wav_bytes(text, instructions)
        if not wav_bytes:
            return True

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            path = tmp.name
        with open(path, "wb") as fh:
            fh.write(wav_bytes)

        # Native out-of-process playback: smooth regardless of Python/GIL load.
        # Popen rather than run() so the process can be killed mid-clip; this
        # still blocks until playback finishes, which is the contract callers
        # rely on (the settle delay and the mic resuming both depend on it).
        global _player
        with _player_lock:
            if _interrupted.is_set():
                return False  # interrupted before playback even began
            _player = subprocess.Popen(["afplay", path])
        try:
            _player.wait()
        finally:
            with _player_lock:
                _player = None
        return not _interrupted.is_set()
    except Exception as exc:
        print(f"[voice] warning: TTS failed: {exc}", file=sys.stderr)
    finally:
        _in_flight.clear()
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
    return not _interrupted.is_set()
