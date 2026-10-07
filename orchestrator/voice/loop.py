import os
import queue
import sys
import threading
import time

from .. import busy_marker, remote_client, ui
from ..core import run
from ..manager import format_announcement
from ..tasks import runner
from . import bargein, events
from .audio import (
    capture_active,
    is_barge_in_enabled,
    keyboard_input,
    muted,
    play_wake_chime,
    record_utterance,
    speaking,
    stop_requested,
    typed_commands,
)
from .keys import EscListener, is_enter
from .stt import transcribe_pcm16
from .tts import speak, stop_playback
from .wake import _strip_wake_word, create_detector


def _voice_conversation_id(first_message: str | None = None) -> str | None:
    """Active durable conversation for this voice process (survives reload).

    Restored from ``reload_session`` after an auto-reload; otherwise created
    lazily on the first real command so a quiet launch doesn't leave an empty
    thread in the conversation list.
    """
    from .. import conversations, reload_session

    cid = reload_session.conversation_id()
    if cid:
        return cid
    title = conversations.title_from_query(first_message or "Voice session")
    cid = conversations.create_conversation(title, source="voice")
    if cid:
        reload_session.set_conversation_id(cid)
    return cid

# How long to wait for a cooperatively-cancelled run to actually wind down
# before giving up on the join (it stops at the next loop-turn boundary, not
# instantly — see core.run's cancel_event handling).
_CANCEL_JOIN_TIMEOUT_SECONDS = 8


def _status(msg: str) -> None:
    print(f"[voice] {msg}", file=sys.stderr, flush=True)


def _wait_while_muted() -> None:
    """Warm standby at the single listen choke point.

    While muted, do not call listen_for_command() — no wake-word detection and
    no command capture. The voice loop, detector, and audio stack stay up so
    unmute is just clearing the flag and falling through to listen again.
    Keyboard-input mode is allowed to interrupt this standby (typed commands
    are the noiseless fallback, often used *because* mute is on / the room
    is noisy) — if `keyboard_input` flips while muted, return so the loop
    can take the typed-command path.
    Default is unmuted; a missing/broken HUD never sets the flag, so this is
    a no-op and listening continues.
    """
    if not muted.is_set():
        return
    _status("muted — wake word ignored until unmuted")
    try:
        events.publish("state", phase="muted")
    except Exception:  # noqa: BLE001 — HUD/bus faults must never stop the loop
        pass
    while muted.is_set():
        if keyboard_input.is_set():
            return
        time.sleep(0.15)


def _await_typed_command() -> str | None:
    """Block while HUD keyboard-input mode is active; return the submitted
    text, or None if the user cancelled (Esc / toggle off) without sending.

    Mirrors `_wait_while_muted`: a single choke point so listen_for_command
    is never running while the user is typing. Enter enqueues on
    `typed_commands` and clears `keyboard_input`; Esc only clears the flag.
    """
    if not keyboard_input.is_set():
        # A submit that raced ahead of this call may already have cleared
        # the flag and left the text on the queue — drain it.
        try:
            return typed_commands.get_nowait()
        except queue.Empty:
            return None
    _status("keyboard input — type a command, Enter to send, Esc to cancel")
    try:
        events.publish("state", phase="keyboard")
    except Exception:  # noqa: BLE001
        pass
    while keyboard_input.is_set():
        try:
            return typed_commands.get(timeout=0.15)
        except queue.Empty:
            continue
    # Mode cleared without a submit — or the submit already drained into
    # the queue before clearing the flag; check once more.
    try:
        return typed_commands.get_nowait()
    except queue.Empty:
        return None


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

# A command the user gave by talking over a background-task ANNOUNCEMENT.
# Those are spoken on the announcer thread, which can't run the manager itself,
# so it hands the command to the main loop here.
_barge_commands: "queue.Queue" = queue.Queue()

# The live wake detector, so the barge-in monitor can share its trained model.
# Module-level because announcements are spoken on the announcer thread, which
# has no access to run_forever's local.
_detector = None


def _speak_locked(text: str, interruptible: bool = True) -> str | None:
    """Speak `text`. Returns None normally; if the user talked over it, returns
    what they said instead ("" when they only wanted it to stop)."""
    with _speaker_lock, busy_marker.busy():
        events.publish("state", phase="speaking")
        speaking.set()  # wake detector ignores the mic while we talk
        # BargeInMonitor._watch also checks the flag (fail-safe choke); gating
        # here just avoids spinning a monitor thread when interruption is off.
        monitor = (bargein.BargeInMonitor(text, _detector)
                   if (interruptible and _detector is not None
                       and is_barge_in_enabled()) else None)
        try:
            if monitor is not None:
                monitor.start()
            finished = speak(text)
            if monitor is not None:
                monitor.stop()
            if monitor is not None and monitor.triggered.is_set():
                return _collect_interruption(monitor, text)
            if finished:
                time.sleep(_POST_SPEECH_SETTLE_SECONDS)
        finally:
            if monitor is not None:
                monitor.stop()
            speaking.clear()
            # Always announce the END of speech. The main loop publishes
            # 'listening' on its next pass, but an ANNOUNCEMENT is spoken
            # while that loop is blocked waiting for the wake word — so
            # without this nothing ever followed 'speaking' and the HUD
            # stayed lit on that status indefinitely.
            events.publish("state", phase="idle")
    return None


def _collect_interruption(monitor: "bargein.BargeInMonitor", spoken: str) -> str:
    """Playback was cut off — capture the rest of what the user is saying and
    work out whether it was a command or just "stop".

    The lead-in matters: detection needs ~120ms of speech, so by the time we
    get here the first word is already past. Recording from scratch would lose
    it, the same way discarding the wake detector's buffer used to swallow the
    start of every command."""
    events.publish("state", phase="listening")
    rest = record_utterance()
    raw = transcribe_pcm16(monitor.lead_in + rest).strip()
    if not raw:
        _status("stopped talking.")
        return ""
    # The lead-in deliberately contains the wake word that triggered this, so
    # normally strip it the same way the idle path does. But getting HERE at
    # all already means the acoustic model heard a real wake word — that's
    # what fired the trigger — so if the TRANSCRIPT doesn't independently
    # confirm it, that is a transcription miss, not proof nothing was said.
    # A real case: "aanya, did any celebrity have it?" clipped to just "did
    # any celebrity have it?" (the wake word itself failed to transcribe, even
    # though it fired the acoustic trigger cleanly) — discarding that lost a
    # genuine question. So a failed strip falls back to the raw transcript
    # rather than silently dropping it; the echo/stop-phrase checks below still
    # guard against a false acoustic trigger either way.
    stripped = _strip_wake_word(raw)
    heard = stripped.strip() if stripped is not None else raw
    if not heard:
        _status(f"stopped talking ({raw!r})." if raw else "stopped talking.")
        return ""
    # Her own voice leaking back in. We know what she was saying, so this is
    # checkable rather than guessable — and getting it wrong only means she
    # stopped talking slightly early.
    if bargein.sounds_like_echo(heard, spoken):
        _status(f"barge-in was my own voice echoing back ({heard!r}) — ignoring.")
        return ""
    if bargein.is_stop_phrase(heard):
        _status(f"stopped talking ({heard!r}).")
        return ""
    _status(f"interrupted with: {heard}")
    events.publish("transcript", text=heard)
    return heard


def _speak_and_settle(text: str) -> str | None:
    return _speak_locked(text)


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
    "terminal": "Using the terminal.",
    "run_shell": "Running that command.",
    "browser_snapshot": "Reading the page.",
    "browser_navigate": "Opening that page.",
    "browser_fill_form": "Filling in the form.",
    "browser_click": "Clicking that.",
    "browser_type": "Typing that in.",
    "browser_wait_for": "Waiting for the page.",
    "browser_take_screenshot": "Taking a screenshot.",
    "browser_connect": "Connecting to the browser.",
}

# Any other browser_* tool (tabs, find, hover, select…) gets one generic
# phrase rather than a spoken-out identifier like "Using browser select option."
_TOOL_PHRASE_PREFIXES = {
    "browser_": "Working in the browser.",
}


def _speak_progress(tool_name: str) -> None:
    events.publish("tool", name=tool_name)
    phrase = _TOOL_PHRASES.get(tool_name)
    if phrase is None:
        for prefix, generic in _TOOL_PHRASE_PREFIXES.items():
            if tool_name.startswith(prefix):
                phrase = generic
                break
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
        # A pre-formatted spoken line (e.g. a finished scheduled task) — speak
        # `detail` verbatim, no Task/format_announcement involved.
        if kind == "_text":
            text = detail
        else:
            # Drop a superseded interim notice: if the task already finished,
            # its earlier "still working" announcement is stale — skip it.
            if kind == "slow" and task.is_terminal():
                continue
            text = format_announcement(kind, task, detail)
        if not text:
            continue
        # Hold the announcement until the user isn't mid-command.
        while capture_active.is_set():
            time.sleep(0.05)
        try:
            # Show it on screen too. Background-task results reach the user
            # ONLY through this path, so without publishing here a finished
            # task was spoken aloud but never appeared in the conversation.
            events.publish("answer", text=text)
            interrupted_with = _speak_locked(text)
            if interrupted_with:
                _barge_commands.put(interrupted_with)
        except Exception as exc:  # never let a bad announcement kill the thread
            _status(f"announcement error: {exc}")


# ---- screen-snip trigger (Part 1) --------------------------------------
# A macOS Shortcut (or any global hotkey) that does `touch ~/.aanya/snip` (full
# screen) or `touch ~/.aanya/snip_region` (drag-select a part) primes a
# screenshot; the NEXT thing you say is answered about that screenshot. This
# file-watch approach means aanya doesn't need a fragile global keyboard hook —
# the OS owns the hotkey, aanya just watches for the trigger.
from pathlib import Path  # noqa: E402

_SNIP_DIR = Path.home() / ".aanya"
_SNIP_TRIGGERS = {"snip": "full", "snip_region": "region"}
_pending_snip: dict = {}
_pending_lock = threading.Lock()


def _take_pending_snip() -> dict | None:
    """Pop the primed screenshot, if any, so the next command answers about it."""
    with _pending_lock:
        if not _pending_snip:
            return None
        snip = dict(_pending_snip)
        _pending_snip.clear()
        return snip


def _snip_watcher() -> None:
    from ..vision import capture_screen, on_screen_context

    try:
        _SNIP_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    while True:
        for fname, region in _SNIP_TRIGGERS.items():
            trigger = _SNIP_DIR / fname
            if not trigger.exists():
                continue
            try:
                trigger.unlink()
            except OSError:
                pass
            _status(f"snip trigger: capturing {region} screen...")
            image_b64, err = capture_screen(region)
            if err:
                _status(f"snip: {err}")
                _speak_and_settle("I couldn't grab your screen — check screen recording permission.")
                continue
            with _pending_lock:
                _pending_snip.clear()
                _pending_snip.update({"image": image_b64, "context": on_screen_context()})
            _speak_and_settle("Got your screenshot. What would you like to know about it?")
        time.sleep(0.2)


# ---- skip-speaking file trigger (bonus, mirrors the snip trigger above) ---
# A macOS Shortcut bound to a global hotkey can `touch ~/.aanya/skip` to stop
# whatever aanya is currently saying, same idea as the snip trigger: the OS
# owns the hotkey, aanya just watches for the file. This is the keyboard-only
# equivalent of the HUD's skip button — it calls the exact same
# tts.stop_playback(), not a second stop mechanism.
_SKIP_TRIGGER = _SNIP_DIR / "skip"


def _skip_watcher() -> None:
    try:
        _SNIP_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    while True:
        if _SKIP_TRIGGER.exists():
            try:
                _SKIP_TRIGGER.unlink()
            except OSError:
                pass
            if stop_playback():
                _status("skip trigger: stopped talking.")
        time.sleep(0.2)


def _capture_watcher(esc: EscListener | None = None) -> None:
    """Watches audio.capture_active and prints a distinct indicator on each
    transition: the moment the wake word fires and recording actually starts
    ('CAPTURING'), and the moment it stops (silence detected / cap hit). Works
    uniformly across all wake detectors since they all record commands via
    audio.record_utterance().

    While a capture is running it also watches for Enter — the "I'm done
    talking" signal — and ends the recording immediately instead of waiting out
    the silence timeout. Done here rather than inside record_utterance() so the
    audio layer stays free of terminal handling, and so it applies to every
    wake detector at once.

    stdin is only read while a capture is actually active. Outside that window
    the main loop owns the keyboard (it polls for ESC to discard a response),
    so the two never compete for the same keystroke.
    """
    was_active = False
    while True:
        active = capture_active.is_set()
        if active and not was_active:
            play_wake_chime()  # subtle audible confirmation; never blocks
            print(ui.capturing_indicator(can_stop=bool(esc and esc.enabled)),
                  file=sys.stderr, flush=True)
            events.publish("state", phase="capturing")
        elif not active and was_active:
            print(ui.capture_stopped_indicator(), file=sys.stderr, flush=True)
            events.publish("state", phase="processing")
        was_active = active

        if active and esc is not None and esc.enabled:
            # read_key's own timeout paces the loop while capturing.
            if is_enter(esc.read_key(timeout=0.05)):
                stop_requested.set()
        else:
            time.sleep(0.05)


def run_forever() -> None:
    # VOICE_STT_ENGINE=apple: warm the on-device speech helper before the first command.
    try:
        from . import stt_apple

        stt_apple.warm_in_background()
    except Exception:
        pass
    # Wire background-task events to spoken announcements, and start the
    # announcer thread that delivers them.
    runner.set_event_sink(_enqueue_announcement)
    threading.Thread(target=_announcer_worker, daemon=True).start()
    threading.Thread(target=_snip_watcher, daemon=True).start()
    threading.Thread(target=_skip_watcher, daemon=True).start()

    # Fire due scheduled tasks while voice mode is up (safe alongside the
    # standalone daemon — the store claims each job exactly once). Scheduled
    # jobs run as background workers and surface through the SAME task event
    # sink as any background task (spoken via _enqueue_announcement above), so
    # no separate notifier is needed.
    server_mode = remote_client.is_server_mode()
    if not server_mode:
        from ..schedules import runner as sched_runner

        sched_runner.start_background()

    global _detector
    access_key = os.environ.get("PICOVOICE_ACCESS_KEY")
    detector = create_detector(access_key)
    _detector = detector
    mode = _MODE_NAMES.get(type(detector).__name__, "unknown")
    brain = "remote" if server_mode else "manager"
    _status(f"listening for wake word 'aanya' ({mode} mode, {brain}). Ctrl+C to stop.")

    try:
        with EscListener() as esc:
            # Started here (not earlier) so it shares the one EscListener that
            # owns the terminal, rather than opening a second stdin reader.
            threading.Thread(target=_capture_watcher, args=(esc,), daemon=True).start()
            pending_command: str | None = None
            while True:
                if pending_command:
                    # Spoken over aanya mid-sentence — already captured and
                    # transcribed, so act on it now rather than making the user
                    # say the wake word again.
                    command, pending_command = pending_command, None
                else:
                    try:
                        command = _barge_commands.get_nowait()
                    except queue.Empty:
                        try:
                            command = typed_commands.get_nowait()
                        except queue.Empty:
                            command = None
                    if command is None:
                        # Distinct highlighted banner so you can tell at a glance
                        # that aanya is idle and ready for the wake word (vs.
                        # busy working). Mute is checked HERE — the single
                        # choke point before listen_for_command — so a muted
                        # HUD never reaches wake detection. Keyboard-input
                        # mode is the noiseless sibling of that choke point.
                        _wait_while_muted()
                        if keyboard_input.is_set():
                            command = _await_typed_command()
                            if not command:
                                continue
                        else:
                            print(ui.listening_indicator(), file=sys.stderr, flush=True)
                            events.publish("state", phase="listening")
                            command = detector.listen_for_command()
                            # Mute flipped while we were inside listen_for_command
                            # (the normal idle state). Detectors abort with "" —
                            # don't treat that as "wake word with no command", just
                            # loop back so _wait_while_muted parks until unmute.
                            if muted.is_set():
                                continue
                            # Keyboard mode entered mid-listen — same abort
                            # shape as mute, then wait for the typed command
                            # instead of reporting an empty wake-word capture.
                            if keyboard_input.is_set():
                                command = _await_typed_command()
                                if not command:
                                    continue
                if not command.strip():
                    _status("heard the wake word but no command — listening again.")
                    events.publish("state", phase="idle")
                    continue

                _status(f"heard: {command}")
                events.publish("transcript", text=command)

                # If a screenshot was just primed via a snip hotkey, answer this
                # command about that screenshot (a direct vision Q&A) instead of
                # the normal manager flow — this is the "snip, then ask about it"
                # path. Consumed once, then back to normal.
                snip = _take_pending_snip()
                if snip is not None:
                    from ..vision import analyze

                    _status("answering about your screenshot...")
                    answer = analyze(snip["image"], command, snip["context"])
                    _status(f"answer: {answer}")
                    events.publish("answer", text=answer)
                    pending_command = _speak_and_settle(answer) or None
                    continue

                if esc.enabled:
                    _status("(press ESC now to discard this instead of responding)")

                # Run the manager call in its own thread so this thread is free
                # to poll for ESC — pressing it during processing discards the
                # response entirely: nothing is spoken and nothing is logged to
                # memory (core.run checks cancel_event before it ever logs, so
                # a discarded command leaves no trace, as if it were never
                # said — the point being it might have been misheard or not
                # actually meant for aanya).
                events.publish("state", phase="processing")
                cancel_event = threading.Event()
                outcome: dict = {}
                command_started_at = time.time()

                def _process() -> None:
                    try:
                        cid = _voice_conversation_id(command)
                        if remote_client.is_server_mode():
                            # Thin-client mode: the brain runs on the remote
                            # server, so there's no local tool-call loop to
                            # narrate progress from, and ESC can't cooperatively
                            # cancel a request already in flight on the server
                            # — cancel_event only stops us from acting on the
                            # reply once it arrives (see `discarded` below).
                            # voice=True so the remote loads voice_addendum
                            # (brief spoken replies); STT/TTS stay local.
                            outcome["answer"] = remote_client.ask(
                                command,
                                voice=True,
                                conversation_id=cid,
                            )
                        else:
                            outcome["answer"] = run(
                                command,
                                voice=True,
                                manager=True,
                                on_tool_start=_speak_progress,
                                cancel_event=cancel_event,
                                conversation_id=cid,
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
                        events.publish("notice", text="Discarded")
                        break
                    time.sleep(0.03)

                if discarded:
                    # Also stop any BACKGROUND TASK this command already dispatched
                    # before ESC — otherwise a discarded "check my email" would
                    # have kicked off a worker that keeps running and announces
                    # its result. Cancel every non-terminal task spawned since
                    # this command started (those are this command's).
                    for t in runner.registry().all():
                        # Never a monitor / scheduled run: it wasn't spawned by
                        # this command (a scheduled job can fire at any moment),
                        # so discarding the command must not cancel it.
                        if t.is_monitor():
                            continue
                        if not t.is_terminal() and t.created_at >= command_started_at:
                            t.cancel_event.set()
                    thread.join(timeout=_CANCEL_JOIN_TIMEOUT_SECONDS)
                    continue  # back to listening — no speaking, no logging

                thread.join()

                if "error" in outcome:
                    exc = outcome["error"]
                    _status(f"error: {exc}")
                    events.publish("notice", text="Something went wrong")
                    pending_command = _speak_and_settle(
                        "Sorry, something went wrong with that.") or None
                    continue

                answer = outcome.get("answer", "")
                if answer == "(cancelled)":
                    # Rare race: ESC landed right at a loop-turn boundary inside
                    # core.run and it self-cancelled before we noticed. Same
                    # outcome as the explicit-discard path above.
                    continue

                _status(f"answer: {answer}")
                events.publish("answer", text=answer)
                pending_command = _speak_and_settle(answer) or None
    except KeyboardInterrupt:
        _status("stopping.")
    finally:
        detector.close()
