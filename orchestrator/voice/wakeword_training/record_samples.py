"""`aanya-record-wakeword [count]` — record yourself saying "aanya" for
training the wake-word model the desktop app uses (see train.py)."""

import sys
from pathlib import Path

from ..wav import SAMPLE_RATE, pcm16_to_wav_bytes

_DEFAULT_COUNT = 30
_OUTPUT_DIR = Path(__file__).parent / "positive_samples"

_TAKE_SECONDS = 2.5          # long enough for one "aanya" said after Enter
_BLOCK = 480                 # 30 ms blocks for trimming
_PAD_BLOCKS = 5              # keep ~150 ms of quiet either side of the word
_MIN_RMS = 300.0             # below this the whole take counts as silence


def record_utterance() -> bytes:
    """Record one take and trim the silence around the word. b"" if nothing was said."""
    import numpy as np
    import sounddevice as sd

    audio = sd.rec(int(_TAKE_SECONDS * SAMPLE_RATE), samplerate=SAMPLE_RATE,
                   channels=1, dtype="int16")
    sd.wait()
    samples = audio.reshape(-1)
    blocks = samples[: len(samples) // _BLOCK * _BLOCK].reshape(-1, _BLOCK).astype(np.float64)
    rms = np.sqrt((blocks ** 2).mean(axis=1))
    peak = float(rms.max()) if len(rms) else 0.0
    if peak < _MIN_RMS:
        return b""
    loud = np.nonzero(rms >= max(_MIN_RMS, 0.1 * peak))[0]
    first = max(0, int(loud[0]) - _PAD_BLOCKS)
    last = min(len(rms), int(loud[-1]) + 1 + _PAD_BLOCKS)
    return samples[first * _BLOCK : last * _BLOCK].tobytes()


def main() -> None:
    count = int(sys.argv[1]) if len(sys.argv) > 1 else _DEFAULT_COUNT
    _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    existing = sorted(_OUTPUT_DIR.glob("aanya_*.wav"))
    start_index = len(existing) + 1

    print(f"Recording {count} samples of you saying \"aanya\".")
    print(f"Saving to: {_OUTPUT_DIR}")
    if existing:
        print(f"({len(existing)} sample(s) already recorded — adding more.)")
    print("For each one: press Enter, then say \"aanya\" clearly, then pause briefly.")
    print("Vary your tone/distance from the mic a little across takes for a more robust model.\n")

    saved = 0
    for i in range(start_index, start_index + count):
        try:
            input(f"[{saved + 1}/{count}] Press Enter, then say \"aanya\"...")
        except EOFError:
            break

        print("  listening...", end="", flush=True)
        pcm = record_utterance()
        if not pcm:
            print(" nothing heard — try again.")
            continue

        out_path = _OUTPUT_DIR / f"aanya_{i:03d}.wav"
        out_path.write_bytes(pcm16_to_wav_bytes(pcm))
        duration = len(pcm) / 2 / SAMPLE_RATE
        print(f" saved ({duration:.2f}s) -> {out_path.name}")
        saved += 1

    total = len(list(_OUTPUT_DIR.glob("aanya_*.wav")))
    print(f"\nDone — recorded {saved} new sample(s), {total} total in {_OUTPUT_DIR}")
    if total < 15:
        print("Recommend at least ~20-30 samples for a solid model — run this again to add more.")


if __name__ == "__main__":
    main()
