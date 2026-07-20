import os
import subprocess

_DEFAULT_VOICE = "Samantha"


def speak(text: str) -> None:
    """Speak text aloud via macOS's built-in `say` — local, no network, no API cost."""
    text = text.strip()
    if not text:
        return
    voice = os.environ.get("VOICE_TTS_VOICE", _DEFAULT_VOICE)
    subprocess.run(["say", "-v", voice, text], check=False)
