"""Tests for 'press Enter to stop listening' in voice mode.

Endpointing can only guess when someone has finished talking, so it waits out a
silence timeout on every command. This lets the user close the utterance
themselves — useful when they want only a specific part heard, or are pausing
mid-thought and don't want the pause to end the recording.

The mic is faked so these are deterministic; the keyboard half is exercised
against a real pty in the same suite (see test_enter_detected_on_real_pty).
"""

import os
import pty
import sys
import threading
import time
import types

import numpy as np
import pytest

import orchestrator.voice.audio as audio
from orchestrator import ui
from orchestrator.tools.tests.audio_fixtures import speech_like
from orchestrator.voice.keys import EscListener, is_enter


class _LoudStream:
    """A mic that never goes quiet — silence endpointing can NEVER end this
    recording, so anything that does stop it must be the explicit signal.

    It emits speech-SHAPED audio, not a constant level: endpointing now asks
    whether a block looks like a voice, so a flat DC signal is (correctly) not
    heard as someone talking.
    """

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        time.sleep(0.002)
        return speech_like(n, level=5000.0).astype("int16"), False


@pytest.fixture
def loud_mic(monkeypatch):
    monkeypatch.setattr(audio, "sd", types.SimpleNamespace(InputStream=lambda **kw: _LoudStream()))
    audio.stop_requested.clear()
    yield
    audio.stop_requested.clear()


def _request_stop_after(delay: float) -> None:
    threading.Thread(
        target=lambda: (time.sleep(delay), audio.stop_requested.set()), daemon=True
    ).start()


def test_stop_request_ends_a_recording_endpointing_would_not(loud_mic):
    _request_stop_after(0.3)
    started = time.time()
    pcm = audio.record_utterance()
    elapsed = time.time() - started
    # Would otherwise run to the 180s hard cap.
    assert elapsed < 5, f"recording did not stop early ({elapsed:.1f}s)"
    assert pcm, "audio captured before the stop should be kept"


def test_stale_stop_request_does_not_kill_the_next_capture(loud_mic):
    """A press left over from the previous utterance must not instantly end the
    next one — otherwise the command after any manual stop is lost."""
    audio.stop_requested.set()
    _request_stop_after(0.3)
    started = time.time()
    audio.record_utterance()
    assert time.time() - started > 0.15


def test_stop_flag_is_cleared_after_recording(loud_mic):
    _request_stop_after(0.2)
    audio.record_utterance()
    assert not audio.stop_requested.is_set()


def test_normal_silence_endpointing_still_works(monkeypatch):
    """The manual stop is additive: with nothing setting the flag, recording
    ends on silence exactly as before."""

    class _TalkThenQuiet(_LoudStream):
        def __init__(self):
            self.i = 0

        def read(self, n):
            self.i += 1
            time.sleep(0.001)
            if self.i < 40:
                return speech_like(n, level=5000.0).astype("int16"), False
            return np.zeros(n, dtype="int16"), False

    monkeypatch.setattr(audio, "sd", types.SimpleNamespace(InputStream=lambda **kw: _TalkThenQuiet()))
    audio.stop_requested.clear()
    pcm = audio.record_utterance()
    assert pcm, "silence endpointing should still produce the captured audio"
    assert not audio.stop_requested.is_set()


# ---------------- keyboard half ----------------

def test_is_enter_matches_only_return():
    assert is_enter("\r") and is_enter("\n")
    assert not is_enter("\x1b")  # ESC keeps its own meaning (discard)
    assert not is_enter("a")
    assert not is_enter(None)


def test_enter_detected_on_real_pty():
    master, slave = pty.openpty()
    real_stdin = sys.stdin
    sys.stdin = os.fdopen(slave, "r")
    try:
        esc = EscListener()
        with esc:
            assert esc.enabled
            os.write(master, b"\r")
            time.sleep(0.05)
            assert is_enter(esc.read_key(timeout=0.5))
            # ESC must remain distinguishable from Enter
            os.write(master, b"\x1b")
            time.sleep(0.05)
            key = esc.read_key(timeout=0.5)
            assert key == "\x1b" and not is_enter(key)
    finally:
        sys.stdin = real_stdin


def test_key_reading_degrades_off_a_tty():
    """Piped/non-interactive launch must not block or promise the feature."""
    esc = EscListener()
    with esc:
        assert not esc.enabled
        assert esc.read_key(timeout=0.01) is None
        assert esc.esc_pressed() is False


# ---------------- watcher wiring ----------------

def test_watcher_stops_capture_on_enter_and_ignores_other_keys():
    import orchestrator.voice.loop as loop

    master, slave = pty.openpty()
    real_stdin = sys.stdin
    sys.stdin = os.fdopen(slave, "r")
    try:
        esc = EscListener()
        with esc:
            threading.Thread(target=loop._capture_watcher, args=(esc,), daemon=True).start()

            # Enter while NOT capturing must be left alone — the main loop owns
            # the keyboard then (it polls ESC to discard a response).
            audio.stop_requested.clear()
            os.write(master, b"\r")
            time.sleep(0.25)
            assert not audio.stop_requested.is_set()
            assert esc.read_key(timeout=0.3) is not None, "keystroke was swallowed"

            # Enter DURING capture ends the recording.
            audio.capture_active.set()
            time.sleep(0.1)
            os.write(master, b"\r")
            deadline = time.time() + 2
            while not audio.stop_requested.is_set() and time.time() < deadline:
                time.sleep(0.02)
            assert audio.stop_requested.is_set()

            # An ordinary key during capture must not stop it.
            audio.stop_requested.clear()
            os.write(master, b"x")
            time.sleep(0.3)
            assert not audio.stop_requested.is_set()
    finally:
        audio.capture_active.clear()
        audio.stop_requested.clear()
        sys.stdin = real_stdin


def test_indicator_only_advertises_enter_when_it_can_work():
    """Never promise an affordance the launch context can't deliver."""
    assert "Enter" in ui.capturing_indicator(can_stop=True)
    assert "Enter" not in ui.capturing_indicator(can_stop=False)
    assert "Enter" not in ui.capturing_indicator()  # default stays quiet


# ---------------- terminal restoration on shutdown ----------------
# In HUD mode the voice loop runs on a DAEMON thread, so the `with
# EscListener()` block's __exit__ never runs at process exit. Without an
# independent restore path, quitting would leave the user's shell with no echo
# and no line editing.

_ICANON, _ECHO, _ISIG = 0x100, 0x8, 0x80


def _lflag(fd):
    import termios

    return termios.tcgetattr(fd)[3]


def test_restore_terminal_undoes_cbreak_without_the_context_manager():
    import termios  # noqa: F401

    from orchestrator.voice import keys

    master, slave = pty.openpty()
    real_stdin = sys.stdin
    sys.stdin = os.fdopen(slave, "r")
    try:
        fd = sys.stdin.fileno()
        before = _lflag(fd)
        assert before & _ICANON and before & _ECHO

        esc = keys.EscListener()
        esc.__enter__()  # deliberately NOT via `with` — mimics a daemon thread
        during = _lflag(fd)
        assert not (during & _ICANON) and not (during & _ECHO), "cbreak engaged"

        keys.restore_terminal()

        after = _lflag(fd)
        # Compare the flags we actually changed; PENDIN is a transient kernel
        # bit that can differ and isn't ours.
        assert after & _ICANON, "line editing restored"
        assert after & _ECHO, "echo restored"
        assert after & _ISIG, "Ctrl+C still delivers SIGINT"
    finally:
        sys.stdin = real_stdin


def test_restore_terminal_is_idempotent():
    from orchestrator.voice import keys

    master, slave = pty.openpty()
    real_stdin = sys.stdin
    sys.stdin = os.fdopen(slave, "r")
    try:
        esc = keys.EscListener()
        esc.__enter__()
        keys.restore_terminal()
        keys.restore_terminal()  # must not raise
        esc.__exit__()  # nor must the context manager afterwards
    finally:
        sys.stdin = real_stdin


def test_restore_terminal_is_safe_with_nothing_active():
    from orchestrator.voice import keys

    keys._active = None
    keys.restore_terminal()  # must not raise
