import os
import sys

from ..core import run
from .tts import speak
from .wake import create_detector


def _status(msg: str) -> None:
    print(f"[voice] {msg}", file=sys.stderr, flush=True)


def run_forever() -> None:
    access_key = os.environ.get("PICOVOICE_ACCESS_KEY")
    detector = create_detector(access_key)
    mode = "porcupine" if access_key and type(detector).__name__ == "PorcupineWakeDetector" else "fallback"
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
                speak("Sorry, something went wrong with that.")
                continue

            _status(f"answer: {answer}")
            speak(answer)
    except KeyboardInterrupt:
        _status("stopping.")
    finally:
        detector.close()
