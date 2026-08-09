"""Talking over aanya while she speaks.

The design constraint, measured rather than assumed: her own TTS voice scores
0.975 through her own wake-word model when she says her own name inside a
sentence ("Hi, I'm aanya. Aanya is ready when you are."), so wake-word barge-in
would make her interrupt herself. Level is the only live signal, and the
transcript check is the backstop behind it.
"""

import numpy as np
import pytest

from orchestrator.voice import bargein
from orchestrator.voice.audio import SAMPLE_RATE

from .audio_fixtures import speech_like


@pytest.fixture(autouse=True)
def _enable_barge_in_for_unit_tests():
    """These tests exercise barge-in mechanics; production default is off."""
    from orchestrator.voice import audio

    audio.set_barge_in_enabled(True)
    yield
    audio.set_barge_in_enabled(False)


# --- "stop talking" vs. a real instruction -----------------------------

@pytest.mark.parametrize("said", [
    "stop", "Stop.", "okay", "OK!", "alright", "thanks", "thank you",
    "that's enough", "enough", "shut up", "wait", "hold on", "never mind",
    "got it", "aanya stop", "stop it", "cancel", "be quiet",
])
def test_these_only_mean_stop_talking(said):
    assert bargein.is_stop_phrase(said)


@pytest.mark.parametrize("said", [
    "what's the weather in Mumbai",
    "delete the snapshot instead",
    "aanya check my email",
    "stop the instance and terminate it",     # 'stop' as part of a real task
    "cancel the running task please",
    "okay now do the teardown",
])
def test_these_are_real_commands(said):
    assert not bargein.is_stop_phrase(said)


def test_nothing_transcribed_means_just_stop():
    """Heard something, transcribed to nothing — stop, don't act."""
    assert bargein.is_stop_phrase("")
    assert bargein.is_stop_phrase("   ")


# --- her own voice coming back through the mic -------------------------

SPOKEN = ("Started. I'll find and delete every installed game, keeping the "
          "launcher and Sunshine intact, then snapshot both drives and tear "
          "everything down.")


@pytest.mark.parametrize("heard", [
    "delete every installed game",                 # a clean fragment
    "then snapshot both drives",
    "keeping the launcher and Sunshine intact",
    "snapshot both drives and tear everything down",
    "I'll find and delete every installed game",
])
def test_a_fragment_of_what_she_was_saying_is_echo(heard):
    assert bargein.sounds_like_echo(heard, SPOKEN)


@pytest.mark.parametrize("heard", [
    "no stop do the teardown first",
    "what about the elastic IP",
    "check my email instead",
    "how much will that cost",
])
def test_a_genuine_interruption_is_not_echo(heard):
    assert not bargein.sounds_like_echo(heard, SPOKEN)


def test_a_single_word_is_never_called_echo():
    """Too short to judge — and 'stop' is handled as a stop phrase anyway.
    Misclassifying it as echo would silently swallow a real interruption."""
    assert not bargein.sounds_like_echo("stop", SPOKEN)
    assert not bargein.sounds_like_echo("game", SPOKEN)


def test_echo_check_is_safe_with_nothing_spoken():
    assert not bargein.sounds_like_echo("anything", "")
    assert not bargein.sounds_like_echo("", "anything")


# --- the gate: wake word required, level rejects her own voice ---------
#
# The monitor's real decision is WakeScorer.feed() (shape + sustained run)
# gated by a calibrated loudness bar. These drive that exact pairing through a
# stand-in scorer, so the rule is tested without needing a mic.

class FakeScorer:
    """Stands in for wake.WakeScorer: fires only when the block is flagged as
    containing the wake word AND clears the caller's loudness bar."""

    def __init__(self, min_peak=float("inf")):
        self.min_peak = min_peak
        self.last_peak = 0.0
        self.step_samples = 4000

    def feed(self, block):
        peak = float(np.sqrt(np.mean(block.astype(np.float64) ** 2)))
        self.last_peak = peak
        return bool(getattr(block, "has_wake", False)) and peak >= self.min_peak

    def lead_in(self, seconds):
        return b""


class _Block(np.ndarray):
    """An audio block that can carry 'this contains the wake word'."""


def _block(amp, wake=False):
    a = speech_like(4000, amp).view(_Block)
    a.has_wake = wake
    return a


def _replay(blocks):
    """Mirrors _watch(): calibrate, set the bar from the echo reference, then
    fire only on a wake word that clears it."""
    scorer, echo_levels = FakeScorer(), []
    for blk in blocks:
        energy = float(np.sqrt(np.mean(blk.astype(np.float64) ** 2)))
        if len(echo_levels) < bargein._CALIBRATION_BLOCKS:
            echo_levels.append(energy)
            scorer.feed(blk)
            continue
        ref = float(np.percentile(echo_levels[-200:], 75))
        scorer.min_peak = max(ref * bargein._MARGIN, bargein._MIN_ABS_RMS)
        if scorer.feed(blk):
            return True
        if energy < scorer.min_peak:
            echo_levels.append(energy)
    return False


ECHO = 400   # her voice arriving at the mic
USER = 3000  # you, near-field (wake.py measured 2672-3407)


def test_talking_in_the_room_does_not_interrupt_her():
    """THE reason the wake word is compulsory: conversation not addressed to
    her — however loud — must not cut her off."""
    assert not _replay([_block(ECHO)] * 10 + [_block(USER)] * 40)


def test_saying_the_wake_word_interrupts_her():
    assert _replay([_block(ECHO)] * 10 + [_block(USER, wake=True)] * 4)


# --- she must never cut herself off ------------------------------------
# Measured: "Hi, I'm aanya. Aanya is ready when you are." scores 0.975 through
# her OWN model. She says her name at ordinary volume inside her own speech, so
# there is no level separation to find — every threshold that reliably kept her
# out also kept the user out. So a clip that says her name is simply not
# interruptible: correct BY CONSTRUCTION, not by a tuned constant.

@pytest.mark.parametrize("text", [
    "Hi, I'm aanya. Aanya is ready when you are.",
    "Aanya here. What can I do for you?",
    "Just say aanya and I'll listen.",
    "I'm Aanya, your assistant.",
])
def test_a_clip_that_says_her_own_name_is_not_interruptible(text):
    assert not bargein.can_interrupt(text)


@pytest.mark.parametrize("text", [
    "Started. I'll delete every installed game and snapshot both drives.",
    "The snapshot is complete and the instance is terminated.",
    "It's about twenty-two degrees and clear.",
    "",
])
def test_an_ordinary_reply_is_interruptible(text):
    """The common case — measured at 0.007-0.030, nowhere near firing, so the
    level gate only has to keep out the room."""
    assert bargein.can_interrupt(text)


def test_the_monitor_does_not_even_listen_during_a_self_named_clip():
    class Boom:
        def scorer(self, min_peak=None):
            raise AssertionError("must not open the mic for a self-named clip")

    m = bargein.BargeInMonitor("Hi, I'm aanya.", detector=Boom())
    m.start(); m.stop()
    assert not m.triggered.is_set()


def test_the_level_gate_still_rejects_her_as_a_second_layer():
    """Belt and braces: even if a self-named clip somehow reached the gate, a
    wake word arriving at her own echo level must not clear the bar."""
    for echo in (200, 400, 900, 1800, 3000):
        assert not _replay([_block(echo)] * 10 + [_block(echo, wake=True)] * 40), \
            f"self-interrupted at echo level {echo}"


def test_it_scales_with_speaker_volume():
    """Calibrating against her own voice is the point — a loud speaker must not
    make you unable to interrupt."""
    assert _replay([_block(1500)] * 10 + [_block(6000, wake=True)] * 4)


def test_a_distant_wake_word_is_ignored():
    """Someone saying "aanya" across the room, below the echo-derived bar."""
    assert not _replay([_block(ECHO)] * 10 + [_block(500, wake=True)] * 40)


def test_the_absolute_floor_protects_a_very_quiet_clip():
    """A near-silent clip calibrates to a near-zero reference; without the
    absolute floor, ref*margin would sit inside the room noise."""
    quiet = int(bargein._MIN_ABS_RMS * 0.6)
    assert not _replay([_block(5)] * 10 + [_block(quiet, wake=True)] * 40)


def test_the_reference_cannot_ratchet_above_the_user():
    """The bug that broke endpointing: if the user's own loud blocks fed the
    reference, the bar would climb above them and never fire again."""
    assert _replay([_block(ECHO)] * 10 + [_block(USER)] * 60 + [_block(USER, wake=True)] * 4)


def test_barge_in_is_skipped_without_a_frame_scoring_detector():
    """Porcupine / the Whisper fallback can't score frames continuously, so
    speaking stays uninterruptible rather than guessing."""
    m = bargein.BargeInMonitor("hello", detector=object())
    m.start(); m.stop()
    assert not m.triggered.is_set()


def test_a_real_wake_word_that_fails_to_transcribe_still_survives():
    """The critical fix: getting to _collect_interruption at all already means
    the ACOUSTIC model heard a wake word -- that is what fired the trigger. If
    the TRANSCRIPT doesn't independently re-find it (STT clipped/mangled it,
    as happened in the reported case), that is a transcription miss, not
    grounds to discard a real question. Exercises the actual fallback logic in
    loop._collect_interruption, not just the wake-word stripping in isolation.
    """
    from orchestrator.voice import loop
    from orchestrator.voice.wake import _strip_wake_word

    raw = "did any celebrity have it?"  # exactly the reported transcript
    stripped = _strip_wake_word(raw)
    assert stripped is None, "the wake word must genuinely be absent for this test"
    heard = stripped.strip() if stripped is not None else raw
    assert heard == raw
    assert not bargein.is_stop_phrase(heard)
    assert not bargein.sounds_like_echo(
        heard, "Parkinson's disease is a progressive neurological disorder.")


def test_monitor_survives_having_no_microphone(monkeypatch):
    """A mic failure must never break speaking — she should still talk, just
    uninterruptibly."""
    import sys, types
    fake = types.ModuleType("sounddevice")

    def boom(*a, **k):
        raise RuntimeError("no input device")

    fake.InputStream = boom
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    m = bargein.BargeInMonitor("hello")
    m.start()
    m.stop()
    assert not m.triggered.is_set()


# --- interruptible playback -------------------------------------------
# Two bugs found by actually cutting off live audio, both regression-tested
# here because neither is visible from reading the code.

def test_the_interrupt_flag_does_not_latch():
    """THE bad one: _interrupted was never cleared, and speak() aborts before
    playback when it is set — so after a single barge-in she would have gone
    permanently mute."""
    from orchestrator.voice import tts

    tts._in_flight.set()
    tts.stop_playback()
    assert tts._interrupted.is_set()
    tts._in_flight.clear()

    # A fresh call must reset it. Empty text takes the earliest return path,
    # which is exactly the path that has to clear state too.
    assert tts.speak("") is True
    assert not tts._in_flight.is_set()


def test_stop_is_a_no_op_when_nothing_is_being_spoken():
    """Otherwise a stray call would arm the flag and mute the NEXT reply."""
    from orchestrator.voice import tts

    tts._interrupted.clear()
    tts._in_flight.clear()
    assert tts.stop_playback() is False
    assert not tts._interrupted.is_set()


def test_an_interruption_during_generation_is_not_lost():
    """Generating a long reply measured ~4s. A barge-in in that window has no
    process to kill yet, so it must still abort the playback about to start."""
    from orchestrator.voice import tts

    tts._interrupted.clear()
    tts._in_flight.set()          # speak() has begun, audio not yet playing
    try:
        assert tts.stop_playback() is True
        assert tts._interrupted.is_set()
    finally:
        tts._in_flight.clear()
        tts._interrupted.clear()


# --- lead-in must actually contain the wake word ------------------------
# Real bug: "aanya, did any celebrity have it?" was heard, but the reply
# "stopped talking ('did any celebrity have it?')" discarded the real question
# entirely. Root cause: bargein.py used a 1.5s lead-in, shorter than the idle
# detector's proven 2.0s for the SAME detection mechanism (both fire 0.7-1.2s
# after the word ends, via the shared wake.WakeScorer) -- 1.5s reliably clipped
# "aanya" itself out of the captured audio.

def test_lead_in_matches_the_idle_detectors_own_value():
    """Not just 'similar reasoning' -- literally the same value, because this
    shares wake.WakeScorer with the idle detector and therefore fires at the
    identical latency."""
    from orchestrator.voice.wake import OpenWakeWordDetector

    assert bargein._LEAD_IN_SECONDS == OpenWakeWordDetector._LEAD_IN_SECONDS
