import os
import queue
import sys
import threading
import time

from .. import ui
from ..core import run
from ..manager import format_announcement
from ..tasks import runner
from .audio import capture_active, speaking
from .keys import EscListener
from .tts import speak
from .wake import create_detector

# How long to wait for a cooperatively-cancelled run to actually wind down
# before giving up on the join (it stops at the next loop-turn boundary, not
# instantly — see core.run's cancel_event handling).
_CANCEL_JOIN_TIMEOUT_SECONDS = 8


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
_announcements: "queue.Queue" = queue.Queue()


def _speak_locked(text: str) -> None:
    with _speaker_lock:
        speaking.set()  # wake detector ignores the mic while we talk
        try:
            speak(text)
            time.sleep(_POST_SPEECH_SETTLE_SECONDS)
        finally:
            speaking.clear()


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
        speaking.set()
        try:
            speak(phrase)
        finally:
            speaking.clear()


def _enqueue_announcement(kind, task, detail: str = "") -> None:
    """Runner event sink (called from a worker thread): show a colored terminal
    banner for the event, and queue a SPOKEN announcement for the ones that
    warrant one ('started' is terminal-only). Kept trivial/thread-safe.

    'tool_failed' is a mid-task heads-up (a tool call inside the task errored
    and it's switching approach) — the terminal side of this is already shown
    inline by core._status_failed as it happens, so only queue the SPOKEN
    version here rather than also printing a task-level banner for it."""
    if kind != "tool_failed":
        ui.print_task_event(kind, task)
    if format_announcement(kind, task, detail):
        _announcements.put((kind, task, detail))


def _announcer_worker() -> None:
    """Speaks queued task announcements as they arrive. Serialized with replies
    via _speaker_lock; waits until no command is being captured (capture_active)
    so it never cuts the user off; and drops STALE announcements — a queued
    'slow' (still-working) notice is skipped if the task has since finished, so
    a completed task doesn't first say 'still working' then immediately 'done'.
    Only the latest meaningful state is spoken."""
    while True:
        kind, task, detail = _announcements.get()
        # Drop a superseded interim notice: if the task already finished, its
        # earlier "still working" announcement is stale — skip it.
        if kind == "slow" and task.is_terminal():
            continue
        text = format_announcement(kind, task, detail)
        if not text:
            continue
        # Hold the announcement until the user isn't mid-command.
        while capture_active.is_set():
            time.sleep(0.05)
        try:
            _speak_locked(text)
        except Exception as exc:  # never let a bad announcement kill the thread
            _status(f"announcement error: {exc}")


def _capture_watcher() -> None:
    """Watches audio.capture_active and prints a distinct indicator on each
    transition: the moment the wake word fires and recording actually starts
    ('CAPTURING'), and the moment it stops (silence detected / cap hit). Works
    uniformly across all wake detectors since they all record commands via
    audio.record_utterance()."""
    was_active = False
    while True:
        active = capture_active.is_set()
        if active and not was_active:
            print(ui.capturing_indicator(), file=sys.stderr, flush=True)
        elif not active and was_active:
            print(ui.capture_stopped_indicator(), file=sys.stderr, flush=True)
        was_active = active
        time.sleep(0.05)


def run_forever() -> None:
    # Wire background-task events to spoken announcements, and start the
    # announcer thread that delivers them.
    runner.set_event_sink(_enqueue_announcement)
    threading.Thread(target=_announcer_worker, daemon=True).start()
    threading.Thread(target=_capture_watcher, daemon=True).start()

    access_key = os.environ.get("PICOVOICE_ACCESS_KEY")
    detector = create_detector(access_key)
    mode = _MODE_NAMES.get(type(detector).__name__, "unknown")
    _status(f"listening for wake word 'aanya' ({mode} mode, manager). Ctrl+C to stop.")

    try:
        with EscListener() as esc:
            while True:
                # Distinct highlighted banner so you can tell at a glance that
                # aanya is idle and ready for the wake word (vs. busy working).
                print(ui.listening_indicator(), file=sys.stderr, flush=True)
                command = detector.listen_for_command()
                if not command.strip():
                    _status("heard the wake word but no command — listening again.")
                    continue

                _status(f"heard: {command}")
                if esc.enabled:
                    _status("(press ESC now to discard this instead of responding)")

                # Run the manager call in its own thread so this thread is free
                # to poll for ESC — pressing it during processing discards the
                # response entirely: nothing is spoken and nothing is logged to
                # memory (core.run checks cancel_event before it ever logs, so
                # a discarded command leaves no trace, as if it were never
                # said — the point being it might have been misheard or not
                # actually meant for aanya).
                cancel_event = threading.Event()
                outcome: dict = {}

                def _process() -> None:
                    try:
                        outcome["answer"] = run(
                            command,
                            voice=True,
                            manager=True,
                            on_tool_start=_speak_progress,
                            cancel_event=cancel_event,
                        )
                    except Exception as exc:  # noqa: BLE001
                        outcome["error"] = exc

                thread = threading.Thread(target=_process, daemon=True)
                thread.start()

                discarded = False
                while thread.is_alive():
                    if esc.esc_pressed():
                        discarded = True
                        cancel_event.set()
                        _status("⎋ discarded — cancelled before responding, nothing saved.")
                        break
                    time.sleep(0.03)

                if discarded:
                    thread.join(timeout=_CANCEL_JOIN_TIMEOUT_SECONDS)
                    continue  # back to listening — no speaking, no logging

                thread.join()

                if "error" in outcome:
                    exc = outcome["error"]
                    _status(f"error: {exc}")
                    _speak_and_settle("Sorry, something went wrong with that.")
                    continue

                answer = outcome.get("answer", "")
                if answer == "(cancelled)":
                    # Rare race: ESC landed right at a loop-turn boundary inside
                    # core.run and it self-cancelled before we noticed. Same
                    # outcome as the explicit-discard path above.
                    continue

                _status(f"answer: {answer}")
                _speak_and_settle(answer)
    except KeyboardInterrupt:
        _status("stopping.")
    finally:
        detector.close()
