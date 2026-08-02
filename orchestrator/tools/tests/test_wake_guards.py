"""Tests for the wake-word false-trigger guards.

Two independent signals decide whether a detection is real:

  * a SUSTAINED run of high scores (a single 0.25s spike used to be enough,
    so one blip from a TV started a whole capture cycle), and
  * enough LOUDNESS that someone was plausibly addressing this machine — the
    model scores on shape alone, so a faint distant utterance still scores 0.975.

The thresholds here were measured against real audio, not chosen by taste; the
comments in wake.py record the numbers. These tests pin the logic so a future
tweak can't quietly break either guard.
"""

import numpy as np
import pytest

from orchestrator.voice.audio import SAMPLE_RATE
from orchestrator.voice.wake import OpenWakeWordDetector as D


class _Fake(D):
    """Exercises the gating logic without loading the ONNX model."""

    def __init__(self, scores):
        self._scores = list(scores)
        self._i = 0

    def _score(self, window):
        value = self._scores[min(self._i, len(self._scores) - 1)]
        self._i += 1
        return value


def _decide(scores) -> int | None:
    """Replay the run/threshold rule; return the frame it would fire on."""
    run, best = 0, 0.0
    for i, sc in enumerate(scores):
        if sc < D._SUSTAIN_THRESHOLD:
            run, best = 0, 0.0
            continue
        run += 1
        best = max(best, sc)
        if run >= D._CONSECUTIVE_HITS and best >= D._THRESHOLD:
            return i
    return None


def test_real_wake_word_still_fires():
    """The measured profile of a genuine 'aanya' — must not be rejected."""
    assert _decide([0.006, 0.006, 0.975, 0.948, 0.516, 0.006]) == 3


def test_three_consecutive_above_threshold_would_miss_real_wakes():
    """Guards the reasoning behind _CONSECUTIVE_HITS: the score DECAYS as the
    word slides out of the training position, so only 2 frames clear 0.8."""
    measured = [0.975, 0.948, 0.516]
    assert sum(1 for s in measured if s >= D._THRESHOLD) == 2
    assert D._CONSECUTIVE_HITS <= 2, "a higher bar would miss genuine wake words"


def test_single_frame_spike_does_not_fire():
    assert _decide([0.006, 0.95, 0.006, 0.006]) is None


def test_isolated_spikes_never_accumulate():
    """Non-adjacent spikes must not add up into a trigger."""
    assert _decide([0.9, 0.01, 0.9, 0.01, 0.9, 0.01]) is None


def test_sustained_but_weak_run_does_not_fire():
    """Staying above the sustain level isn't enough — something must cross the
    real threshold, or ordinary speech noise would trigger."""
    assert _decide([0.5, 0.5, 0.5, 0.5, 0.5]) is None


def test_run_resets_after_dropping_out():
    assert _decide([0.9, 0.01, 0.9]) is None


# ---------------- energy gate ----------------

def _tone(amplitude, seconds=3.0):
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return (np.sin(2 * np.pi * 220 * t) * amplitude).astype(np.int16)


@pytest.mark.parametrize("amplitude,expected", [(4000, True), (1500, True), (200, False), (0, False)])
def test_energy_gate_accepts_close_speech_and_rejects_faint(amplitude, expected):
    detector = _Fake([])
    peak = detector._peak_energy(_tone(amplitude))
    assert (peak >= D._MIN_PEAK_RMS) is expected, f"amplitude {amplitude} -> peak {peak:.0f}"


def test_peak_energy_uses_the_loudest_chunk_not_the_average():
    """A wake word is a fraction of a second inside a 3s buffer — averaging
    would dilute it into the surrounding silence and reject genuine wakes."""
    detector = _Fake([])
    window = np.zeros(int(3.0 * SAMPLE_RATE), dtype=np.int16)
    burst = _tone(6000, seconds=0.3)
    window[:len(burst)] = burst
    assert detector._peak_energy(window) >= D._MIN_PEAK_RMS


def test_peak_energy_ignores_position_in_the_window():
    """By the time the model fires the word has slid backwards, so the tail of
    the buffer is often silence — the gate must not look only at recent audio."""
    detector = _Fake([])
    burst = _tone(6000, seconds=0.3)
    for offset in (0, SAMPLE_RATE, 2 * SAMPLE_RATE):
        window = np.zeros(int(3.0 * SAMPLE_RATE), dtype=np.int16)
        window[offset:offset + len(burst)] = burst
        assert detector._peak_energy(window) >= D._MIN_PEAK_RMS, f"offset {offset}"
