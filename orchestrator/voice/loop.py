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
                answer = run(command, voice=True)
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
