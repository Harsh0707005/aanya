import os
import sys
import time

from ..core import run
from .tts import speak
from .wake import create_detector


def _status(msg: str) -> None:
    print(f"[voice] {msg}", file=sys.stderr, flush=True)


_MODE_NAMES = {
    "PorcupineWakeDetector": "porcupine",
    "OpenWakeWordDetector": "custom-trained (local)",
    "FallbackWakeDetector": "whisper fallback",
}

# No acoustic echo cancellation here — without a pause after speaking, the
# mic picks up the tail/room reverb of aanya's own voice as if it were new
# input, and Whisper turns that into a plausible-looking (wrong) transcript.
_POST_SPEECH_SETTLE_SECONDS = 0.8


def _speak_and_settle(text: str) -> None:
    speak(text)
    time.sleep(_POST_SPEECH_SETTLE_SECONDS)


# Short spoken update right before each tool call — names what's actually
# happening (not detailed) instead of a generic filler, so a long step like
# cursor_agent doesn't just go silent. New tools created at runtime by
# create_tool won't be in this map — the fallback below handles those.
_TOOL_PHRASES = {
    "cursor_agent": "Let me check that with Cursor.",
    "read_file": "Reading that file.",
    "create_tool": "Building a new tool for that.",
    "base64_codec": "Encoding that now.",
    "word_count_file": "Counting that up.",
}


def _speak_progress(tool_name: str) -> None:
    phrase = _TOOL_PHRASES.get(tool_name)
    if phrase is None:
        # Unknown/dynamically-created tool — say its name rather than guess
        # detail or fall back to something generic.
        phrase = f"Using {tool_name.replace('_', ' ')}."
    speak(phrase)


def run_forever() -> None:
    access_key = os.environ.get("PICOVOICE_ACCESS_KEY")
    detector = create_detector(access_key)
    mode = _MODE_NAMES.get(type(detector).__name__, "unknown")
    _status(f"listening for wake word 'aanya' ({mode} mode). Ctrl+C to stop.")

    try:
        while True:
            command = detector.listen_for_command()
            if not command.strip():
                _status("heard the wake word but no command — listening again.")
                continue

            _status(f"heard: {command}")
            try:
                answer = run(command, voice=True, on_tool_start=_speak_progress)
            except Exception as exc:
                _status(f"error: {exc}")
                _speak_and_settle("Sorry, something went wrong with that.")
                continue

            _status(f"answer: {answer}")
            _speak_and_settle(answer)
    except KeyboardInterrupt:
        _status("stopping.")
    finally:
        detector.close()
