#!/usr/bin/env python3
"""Prove the wake detector is real: feed positive 'aanya' clips + silence.

Uses the SAME ``create_detector`` factory and models as the voice loop.
Does not modify wake.py. Prints class, per-file scores/fires, and a summary.

Score reporting mirrors ``WakeScorer.feed``'s sliding buffer and records the
peak ``detector._score(buffer)`` *before* any run-reset, so fired clips show
a truthful non-zero score (``feed`` itself zeroes ``_run_best`` on fire).
"""

from __future__ import annotations

import os
import sys
import wave
from pathlib import Path

# Repo root on sys.path when run as a script.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from dotenv import load_dotenv

load_dotenv(_ROOT / ".env")


def _read_wav_pcm16(path: Path):
    import numpy as np

    with wave.open(str(path), "rb") as wf:
        assert wf.getsampwidth() == 2
        assert wf.getnchannels() == 1
        rate = wf.getframerate()
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
    return rate, pcm


def _score_oww(detector, pcm) -> tuple[float, bool, int]:
    """Slide like WakeScorer.feed; return (peak_score, fired, max_run_len).

    Peak score is tracked from ``detector._score(buffer)`` on every step,
    independent of feed's internal reset-on-fire. Short clips (< 3 s) still
    score because the rolling buffer is always ``_WINDOW_SAMPLES`` wide
    (leading silence + clip), matching live detection.
    """
    import numpy as np

    step = int(detector._STEP_SAMPLES)
    win = int(detector._WINDOW_SAMPLES)
    buffer = np.zeros(win, dtype=np.int16)
    best = 0.0
    fired = False
    run = 0
    run_best = 0.0
    max_run = 0
    min_peak = float(detector._MIN_PEAK_RMS)

    for i in range(0, max(1, len(pcm) - step + 1), step):
        block = pcm[i : i + step]
        if len(block) < step:
            break
        # Mirror WakeScorer.feed's slide exactly.
        buffer = np.concatenate([buffer[len(block) :], block])
        score = float(detector._score(buffer))
        best = max(best, score)

        if score < detector._SUSTAIN_THRESHOLD:
            run, run_best = 0, 0.0
            continue
        run += 1
        run_best = max(run_best, score)
        max_run = max(max_run, run)
        if run < detector._CONSECUTIVE_HITS or run_best < detector._THRESHOLD:
            continue
        peak = float(detector._peak_energy(buffer))
        if peak < min_peak:
            run, run_best = 0, 0.0
            continue
        fired = True
        run, run_best = 0, 0.0

    return best, fired, max_run


def _score_porcupine(detector, pcm, rate: int) -> tuple[float, bool, int]:
    """Feed Porcupine frames; return (1.0 if fired else 0.0, fired, run)."""
    frame = detector._porcupine.frame_length
    sr = detector._porcupine.sample_rate
    if rate != sr:
        # Simple ignore — samples are recorded at 16 kHz.
        pass
    fired = False
    for i in range(0, len(pcm) - frame + 1, frame):
        block = pcm[i : i + frame]
        if detector._porcupine.process(block) >= 0:
            fired = True
            break
    return (1.0 if fired else 0.0), fired, (1 if fired else 0)


def main() -> int:
    from orchestrator.voice.wake import (
        OpenWakeWordDetector,
        PorcupineWakeDetector,
        create_detector,
    )

    access_key = os.environ.get("PICOVOICE_ACCESS_KEY")
    detector = create_detector(access_key)
    cls = type(detector).__name__
    print(f"detector_class: {cls}")
    print(f"access_key_set: {bool(access_key)}")

    samples_dir = (
        Path(__file__).resolve().parents[1]
        / "orchestrator"
        / "voice"
        / "wakeword_training"
        / "positive_samples"
    )
    positives = sorted(samples_dir.glob("aanya_0*.wav"))
    if not positives:
        print("ERROR: no positive samples found", file=sys.stderr)
        return 1

    fired_count = 0
    nonzero = 0
    print(f"positives: {len(positives)} files in {samples_dir}")
    for path in positives:
        rate, pcm = _read_wav_pcm16(path)
        if isinstance(detector, OpenWakeWordDetector):
            score, fired, run = _score_oww(detector, pcm)
        elif isinstance(detector, PorcupineWakeDetector):
            score, fired, run = _score_porcupine(detector, pcm, rate)
        else:
            score, fired, run = 0.0, False, 0
            print(f"  {path.name}: unsupported detector for offline probe")
            continue
        if fired:
            fired_count += 1
        if score > 0:
            nonzero += 1
        print(f"  {path.name}: score={score:.4f} fired={fired} run={run}")

    # Negative control: silence
    import numpy as np

    silence = np.zeros(16000 * 2, dtype=np.int16)  # 2 s
    if isinstance(detector, OpenWakeWordDetector):
        s_score, s_fired, s_run = _score_oww(detector, silence)
    elif isinstance(detector, PorcupineWakeDetector):
        s_score, s_fired, s_run = _score_porcupine(detector, silence, 16000)
    else:
        s_score, s_fired, s_run = 0.0, False, 0
    print(f"  silence(2s): score={s_score:.4f} fired={s_fired} run={s_run}")

    print(
        f"summary: {fired_count}/{len(positives)} positives fired; "
        f"silence_fired={s_fired}; nonzero_scores={nonzero}"
    )
    try:
        detector.close()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
