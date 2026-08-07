"""Generated audio for voice tests — no microphone, no macOS `say`, no fixtures
on disk, so these run anywhere and are deterministic.

Endpointing asks whether a block looks like a VOICE, not merely whether it is
loud, so test audio has to be spectrally plausible: a constant level or a plain
tone is (correctly) not heard as someone talking. These generators are tuned to
land near real speech and real room noise as measured through the same gate.
"""

import numpy as np

from orchestrator.voice.audio import SAMPLE_RATE


def speech_like(n: int, level: float = 4000.0, seed: int = 0) -> np.ndarray:
    """A voiced-speech-shaped signal: a pitch with harmonics under a formant
    envelope, amplitude-modulated at a syllable rate.

    Real speech measures ~0.53 energy in the 300-3400 Hz band with spectral
    flatness ~0.13; a generator whose energy sits below 300 Hz is a hum, not
    speech, and would test nothing.
    """
    rng = np.random.default_rng(seed)
    t = np.arange(n) / SAMPLE_RATE
    f0 = 120.0
    x = np.zeros(n)
    for k in range(1, 30):
        f = f0 * k
        envelope = sum(
            1.0 / (1.0 + ((f - centre) / width) ** 2)
            for centre, width in ((700, 180), (1220, 250), (2600, 400))
        )
        # Roll off the fundamental so the formants carry the energy, as in a
        # real voice.
        envelope *= f**2 / (f**2 + 300.0**2)
        x += np.sin(2 * np.pi * f * t + rng.uniform(0, 2 * np.pi)) * envelope / k**0.5
    x *= 0.4 + 0.6 * np.abs(np.sin(2 * np.pi * 4 * t))
    x += rng.normal(0, 0.01, n)
    return x / (np.sqrt(np.mean(x**2)) + 1e-9) * level


def room_noise(kind: str, n: int, level: float, seed: int = 1) -> np.ndarray:
    """Background a room actually produces, scaled to a target RMS.

    "traffic" is deliberately modulated: steady noise is the easy case, while
    noise that swells re-crosses any fixed energy threshold forever and is what
    made recordings run on.
    """
    rng = np.random.default_rng(seed)
    if kind == "white":  # hiss, air conditioning
        x = rng.normal(0, 1, n)
    elif kind == "fan":  # low-frequency rumble
        x = np.cumsum(rng.normal(0, 1, n))
        x -= np.convolve(x, np.ones(400) / 400, mode="same")
    elif kind == "traffic":  # rumble that swells and fades
        x = np.cumsum(rng.normal(0, 1, n))
        x -= np.convolve(x, np.ones(800) / 800, mode="same")
        x *= 1 + 0.8 * np.sin(np.linspace(0, 6 * np.pi, n)) ** 2
    else:
        raise ValueError(f"unknown noise kind: {kind}")
    return x / (np.sqrt(np.mean(x**2)) + 1e-9) * level
