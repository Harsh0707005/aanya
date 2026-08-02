import io
import threading
import wave

import numpy as np
import sounddevice as sd

from . import events

SAMPLE_RATE = 16000
_DTYPE = "int16"

# Set while a command utterance is being captured from the mic. The voice
# announcer checks this and holds any background-task announcement until it's
# clear, so a task finishing never speaks over the user mid-command.
capture_active = threading.Event()

# Set while aanya is SPEAKING (a reply, progress phrase, or announcement). The
# wake detector ignores mic input while this is set, so aanya never hears its
# own voice and mis-captures it as a command (self-capture / echo).
speaking = threading.Event()

# Set to end the current capture immediately — the "I'm done talking" signal
# (Enter, in voice mode). Endpointing alone can only guess when someone has
# finished, so it waits out _SILENCE_DURATION_S on every command and will keep
# recording through a pause mid-thought. This lets the user close the utterance
# themselves the moment they're done, or deliberately capture only one specific
# part of what they're saying. Purely additive: if nothing ever sets it,
# recording behaves exactly as before.
stop_requested = threading.Event()

# Energy-based endpointing tuning. RMS is on int16 samples (0-32767 scale).
_SILENCE_RMS_THRESHOLD = 300
_SILENCE_DURATION_S = 2.0
# Hard cap on a single utterance. This is a RUNAWAY SAFETY NET only (stuck mic,
# endless background noise) — NOT the normal way a recording ends. Normal
# commands end on _SILENCE_DURATION_S of silence, so this must be generous
# enough to never truncate someone who is still actively speaking. 15s was too
# low: it cut off long spoken commands mid-sentence even with no pause.
_MAX_UTTERANCE_S = 60.0
_MIN_UTTERANCE_S = 0.3


def _rms(block: np.ndarray) -> float:
    if block.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(block.astype(np.float64)))))


# --- spectrum for the on-screen visualiser ---------------------------------
# A single loudness number can only make every bar move together. Splitting the
# block into frequency bands lets the display actually respond to the SHAPE of
# what's being said — vowels light up the low bands, sibilants the high ones —
# which is what makes it read as alive rather than as a level meter.
_SPECTRUM_BANDS = 24
_BAND_LO_HZ = 90.0      # below this is mostly rumble
_BAND_HI_HZ = 6500.0    # above this speech carries little energy
_band_slices: list[tuple[int, int]] | None = None
_band_key: tuple[int, int] | None = None


def _band_index(n_samples: int) -> list[tuple[int, int]]:
    """Bin ranges per band, computed once per block size and reused.

    Bands are geometrically spaced because pitch is perceived logarithmically —
    linear bands would give almost every bar to the high frequencies, where
    speech has least going on.
    """
    global _band_slices, _band_key
    key = (n_samples, _SPECTRUM_BANDS)
    if _band_key == key and _band_slices is not None:
        return _band_slices
    freqs = np.fft.rfftfreq(n_samples, 1.0 / SAMPLE_RATE)
    edges = np.geomspace(_BAND_LO_HZ, min(_BAND_HI_HZ, SAMPLE_RATE / 2 - 1), _SPECTRUM_BANDS + 1)
    slices = []
    for i in range(_SPECTRUM_BANDS):
        lo = int(np.searchsorted(freqs, edges[i], side="left"))
        hi = int(np.searchsorted(freqs, edges[i + 1], side="left"))
        slices.append((lo, max(hi, lo + 1)))
    _band_slices, _band_key = slices, key
    return slices


def _spectrum(block: np.ndarray) -> list[float]:
    """Per-band magnitudes for one audio block. Raw (unnormalised) — the display
    applies its own auto-gain, so this stays independent of mic level."""
    if block.size == 0:
        return [0.0] * _SPECTRUM_BANDS
    spec = np.abs(np.fft.rfft(block.astype(np.float64)))
    return [float(spec[lo:hi].mean()) for lo, hi in _band_index(block.size)]


def record_utterance(block_ms: int = 30) -> bytes:
    """Record from the default mic until a pause in speech, return PCM16 mono bytes.

    Waits for speech to start (RMS above threshold), then keeps recording
    until RMS stays below threshold for _SILENCE_DURATION_S, or the hard cap
    _MAX_UTTERANCE_S is hit, or the user signals they're done via
    `stop_requested`. Returns raw PCM16 samples (no WAV header).
    """
    block_size = int(SAMPLE_RATE * block_ms / 1000)
    silence_blocks_needed = int(_SILENCE_DURATION_S * 1000 / block_ms)
    max_blocks = int(_MAX_UTTERANCE_S * 1000 / block_ms)
    min_blocks = int(_MIN_UTTERANCE_S * 1000 / block_ms)

    frames: list[np.ndarray] = []
    speech_started = False
    silence_run = 0

    # Clear first: a keypress left over from a previous utterance must not
    # instantly end this one.
    stop_requested.clear()
    capture_active.set()  # tell the announcer not to speak over the user
    try:
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype=_DTYPE,
            blocksize=block_size,
        ) as stream:
            while len(frames) < max_blocks:
                # An explicit "done" ends the capture immediately, with no
                # silence wait and no minimum-length check — the user said
                # stop, so whatever has been captured is the command.
                if stop_requested.is_set():
                    break
                block, _overflow = stream.read(block_size)
                block = block.reshape(-1)
                energy = _rms(block)
                # Feed the live visualiser. RMS is already computed for
                # endpointing; the spectrum is one small FFT per 30ms block
                # (microseconds) and only computed when something is actually
                # listening, so the CLI-only path pays nothing.
                if events.has_subscribers():
                    events.publish("level", rms=energy, bands=_spectrum(block))

                if not speech_started:
                    if energy >= _SILENCE_RMS_THRESHOLD:
                        speech_started = True
                        frames.append(block)
                    continue

                frames.append(block)
                if energy < _SILENCE_RMS_THRESHOLD:
                    silence_run += 1
                    if silence_run >= silence_blocks_needed and len(frames) >= min_blocks:
                        break
                else:
                    silence_run = 0
    finally:
        capture_active.clear()
        stop_requested.clear()

    if not frames:
        return b""
    return np.concatenate(frames).astype(np.int16).tobytes()


def pcm16_to_wav_bytes(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # int16
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()
