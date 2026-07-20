import sys
from pathlib import Path

from ..audio import SAMPLE_RATE, pcm16_to_wav_bytes, record_utterance

_DEFAULT_COUNT = 30
_OUTPUT_DIR = Path(__file__).parent / "positive_samples"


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
