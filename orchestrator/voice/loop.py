import os
import queue
import sys
import threading
import time

from ..core import run
from ..manager import format_announcement
from ..tasks import runner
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

# One thing speaks at a time. Guards the speaker so a background-task
# announcement never overlaps a reply or a progress phrase. (It does NOT guard
# the mic: an announcement can still play while the loop is idle-listening or
# capturing a command — see the note in _announcer_worker. That's the known v1
# limitation of not rewriting the blocking wake detector.)
_speaker_lock = threading.Lock()
_announcements: "queue.Queue[str]" = queue.Queue()


def _speak_locked(text: str) -> None:
    with _speaker_lock:
        speak(text)
        time.sleep(_POST_SPEECH_SETTLE_SECONDS)


def _speak_and_settle(text: str) -> None:
    _speak_locked(text)


# Short spoken update right before each tool call — names what's actually
# happening (not detailed) instead of a generic filler, so a long step like
# cursor_agent doesn't just go silent. New tools created at runtime by
# create_tool won't be in this map — the fallback below handles those.
_TOOL_PHRASES = {
    "cursor_agent": "Let me check that with Cursor.",
    "claude_code": "Let me work on that with Claude Code.",
    "read_file": "Reading that file.",
    "create_tool": "Building a new tool for that.",
    "start_task": "Okay, starting that in the background.",
    "base64_codec": "Encoding that now.",
    "word_count_file": "Counting that up.",
}


def _speak_progress(tool_name: str) -> None:
    phrase = _TOOL_PHRASES.get(tool_name)
    if phrase is None:
        # Unknown/dynamically-created tool — say its name rather than guess
        # detail or fall back to something generic.
        phrase = f"Using {tool_name.replace('_', ' ')}."
    with _speaker_lock:
        speak(phrase)


def _enqueue_announcement(kind, task) -> None:
    """Runner event sink (called from a worker thread): queue a spoken
    announcement. Kept trivial/thread-safe — the announcer thread speaks it."""
    text = format_announcement(kind, task)
    if text:
        _announcements.put(text)


def _announcer_worker() -> None:
    """Speaks queued task announcements (done/failed/slow/cancelled) as they
    arrive, serialized through _speaker_lock so they never overlap a reply."""
    while True:
        text = _announcements.get()
        try:
            _speak_locked(text)
        except Exception as exc:  # never let a bad announcement kill the thread
            _status(f"announcement error: {exc}")


def run_forever() -> None:
    # Wire background-task events to spoken announcements, and start the
    # announcer thread that delivers them.
    runner.set_event_sink(_enqueue_announcement)
    threading.Thread(target=_announcer_worker, daemon=True).start()

    access_key = os.environ.get("PICOVOICE_ACCESS_KEY")
    detector = create_detector(access_key)
    mode = _MODE_NAMES.get(type(detector).__name__, "unknown")
    _status(f"listening for wake word 'aanya' ({mode} mode, manager). Ctrl+C to stop.")

    try:
        while True:
            command = detector.listen_for_command()
            if not command.strip():
                _status("heard the wake word but no command — listening again.")
                continue

            _status(f"heard: {command}")
            try:
                # manager=True: heavy requests are dispatched as background
                # tasks so the loop stays responsive; the reply is a quick ack.
                answer = run(command, voice=True, manager=True, on_tool_start=_speak_progress)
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
