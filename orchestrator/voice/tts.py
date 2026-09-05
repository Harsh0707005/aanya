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
    # Strip formatting before it reaches TTS. aanya's replies are now
    # allowed to contain markdown so the HUD can render them, which means
    # the speech layer has to remove it — otherwise the reader either
    # pronounces the syntax ("star star aanya server star star") or
    # stumbles over it.
    text = markdown_lite.to_plain_text(text).strip()
    if len(text) > _TTS_MAX_CHARS:
        cut = text[:_TTS_MAX_CHARS]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind(".\n"))
        text = (cut[: end + 1] if end > _TTS_MAX_CHARS // 2 else cut).rstrip()
    if not text:
        _in_flight.clear()
        return True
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
            return True

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            path = tmp.name
        with wave.open(path, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)  # int16
            wav.setframerate(_SAMPLE_RATE)
            wav.writeframes(bytes(buf[:usable]))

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
