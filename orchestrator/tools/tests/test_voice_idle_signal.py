"""Does the reload-defer signal (busy_marker) actually cover "aanya is
listening to you" and "aanya is speaking", not just "a worker is running"?

core.py already wraps every core.run() call in busy_marker.enter()/leave(),
so the foreground manager turn and every background worker were already
covered. This file guards the two windows that live OUTSIDE core.run()
entirely: the wake detectors' post-wake-word command capture (voice/wake.py)
and the loop's own reply/announcement speech (voice/loop._speak_locked).

Each detector's IDLE wait for the wake word must stay busy=0 — that's the
actual idle state a reload is supposed to be free to happen during. Only the
capture that follows a CONFIRMED wake word should count as busy.
"""

import os

import pytest

from orchestrator import busy_marker
from orchestrator.voice import loop as loop_mod
from orchestrator.voice import wake as wake_mod


@pytest.fixture(autouse=True)
def _isolated_marker_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(busy_marker, "MARKER_DIR", tmp_path)
    monkeypatch.setattr(busy_marker, "_count", 0)
    monkeypatch.setattr(busy_marker, "_swept", False)
    yield


def _mine() -> int:
    return busy_marker.read(os.getpid())


def test_porcupine_command_capture_is_busy_but_the_idle_wait_is_not(monkeypatch):
    seen = {}
    det = object.__new__(wake_mod.PorcupineWakeDetector)

    def fake_wait():
        seen["wait"] = _mine()
        return True  # wake word fired (Porcupine wait now returns bool)

    monkeypatch.setattr(det, "_wait_for_wake_word", fake_wait)
    monkeypatch.setattr(wake_mod, "record_utterance", lambda *a, **k: b"\x00\x00")
    def fake_transcribe(pcm):
        seen["capture"] = _mine()
        return "hello"

    monkeypatch.setattr(wake_mod, "transcribe_pcm16", fake_transcribe)

    assert _mine() == 0
    assert det.listen_for_command() == "hello"
    assert seen["wait"] == 0, "waiting for the wake word must not look busy"
    assert seen["capture"] == 1, "capturing the command after a confirmed wake must"
    assert _mine() == 0, "must clear back to 0 once the capture is done"


def test_openwakeword_command_capture_is_busy_but_the_idle_wait_is_not(monkeypatch):
    seen = {}
    det = object.__new__(wake_mod.OpenWakeWordDetector)
    det.last_wake_peak = 0.0

    def fake_wait():
        seen["wait"] = _mine()
        det.last_wake_peak = 123.0
        return b"lead-in"

    def fake_record(speaker_level=0.0):
        seen["capture"] = _mine()
        return b"rest"

    monkeypatch.setattr(det, "_wait_for_wake_word", fake_wait)
    monkeypatch.setattr(wake_mod, "record_utterance", fake_record)
    monkeypatch.setattr(wake_mod, "transcribe_pcm16", lambda pcm: "aanya hello there")

    assert _mine() == 0
    assert det.listen_for_command() == "hello there"
    assert seen["wait"] == 0
    assert seen["capture"] == 1
    assert _mine() == 0


def test_fallback_ambient_scan_is_not_busy_but_the_confirmed_followup_is(monkeypatch):
    """The first (unconfirmed) recording each loop pass can't be marked busy —
    at capture time we don't yet know it's really the wake word. Only the
    capture AFTER "aanya" is confirmed said alone is protected."""
    seen = []
    calls = {"n": 0}

    def fake_record(speaker_level=0.0):
        calls["n"] += 1
        seen.append(_mine())
        return b"\x01\x00" * 10

    def fake_transcribe(pcm):
        return "just some background noise" if calls["n"] == 1 else "aanya"

    monkeypatch.setattr(wake_mod, "record_utterance", fake_record)
    monkeypatch.setattr(wake_mod, "transcribe_pcm16", fake_transcribe)

    det = wake_mod.FallbackWakeDetector()
    det.listen_for_command()

    assert seen == [0, 0, 1], (
        "call 1 (noise, ambient) and call 2 ('aanya' itself) must be idle; "
        "call 3 (the follow-up after 'aanya' is confirmed) must be busy"
    )
    assert _mine() == 0


def test_speak_locked_marks_busy_while_actually_speaking(monkeypatch):
    seen = {}

    def fake_speak(text):
        seen["during"] = _mine()
        return True

    monkeypatch.setattr(loop_mod, "speak", fake_speak)
    monkeypatch.setattr(loop_mod, "_detector", None)  # skip barge-in monitor
    monkeypatch.setattr(loop_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(loop_mod.events, "publish", lambda *a, **k: None)

    assert _mine() == 0
    assert loop_mod._speak_locked("hello there") is None
    assert seen["during"] == 1
    assert _mine() == 0, "must clear once speech is done, even though it's a reply"
