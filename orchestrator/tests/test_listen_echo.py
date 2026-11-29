"""Listening on speakers: the microphone hears the call a second time.

The echo canceller runs on synthetic speech-like sound with a simulated room;
the joined recording is built with real ffmpeg from tones placed at known
times.
"""
import shutil
import subprocess
import wave

import numpy as np
import pytest

from orchestrator.listen import echo, process, store

SR = 16000


def _speechlike(seconds, seed, gaps=True):
    """Noise shaped to the speech band with a syllable-rate envelope."""
    rng = np.random.default_rng(seed)
    n = int(seconds * SR)
    x = rng.normal(0, 1, n).astype(np.float32)
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1 / SR)
    spec *= ((f > 200) & (f < 3500)).astype(np.float32)
    x = np.fft.irfft(spec, n).astype(np.float32)
    t = np.arange(n) / SR
    env = 0.5 + 0.5 * np.sin(2 * np.pi * 3.5 * t + rng.uniform(0, 6))
    if gaps:
        env *= (np.sin(2 * np.pi * 0.35 * t + rng.uniform(0, 6)) > -0.3)
    x *= env
    return x / (np.max(np.abs(x)) + 1e-9) * 6000


def _room(far, seed, delay_ms=45, gain=0.6):
    rng = np.random.default_rng(seed)
    h = np.zeros(int(0.2 * SR), np.float32)
    h[int(delay_ms / 1000 * SR)] = 1
    t = np.arange(len(h))
    h += rng.normal(0, 0.15, len(h)) * np.exp(-t / (0.03 * SR)) * (t > int(delay_ms / 1000 * SR))
    return np.convolve(far, h * gain)[:len(far)]


def _rms(x):
    return float(np.sqrt(np.mean(np.asarray(x, np.float32) ** 2)) + 1e-9)


def test_the_rooms_copy_of_the_call_is_taken_out_and_your_voice_is_left():
    n = 30 * SR
    far = np.zeros(n, np.float32)
    far[SR:13 * SR] = _speechlike(12, 1)
    near = np.zeros(n, np.float32)
    near[16 * SR:26 * SR] = _speechlike(10, 2)
    mic = near + _room(far, 3) + np.random.default_rng(4).normal(0, 15, n)
    # The reference was recorded 200 ms off from the microphone's clock.
    ref = np.roll(far, int(0.2 * SR))
    out, db = echo.cancel(mic, ref)
    out = out.astype(np.float32)
    assert db > 15
    echo_only = slice(SR, 13 * SR)
    assert 20 * np.log10(_rms(mic[echo_only]) / _rms(out[echo_only])) > 20
    own = slice(17 * SR, 25 * SR)
    assert np.corrcoef(out[own], near[own])[0, 1] > 0.99


def test_a_reference_that_starts_earlier_is_covered_by_the_lead():
    n = 30 * SR
    far = np.zeros(n, np.float32)
    far[:20 * SR] = _speechlike(20, 5)
    mic = _room(far, 6, delay_ms=40)
    lead = int(0.7 * SR)
    # The reference leads the microphone by 400 ms, so the start of the piece
    # needs sound from before it.
    ref = np.concatenate([np.zeros(lead, np.float32), far])[:n + lead]
    ref = np.roll(ref, int(0.4 * SR))
    out, db = echo.cancel(mic, ref, lead=lead)
    assert db > 15


def test_a_microphone_with_no_copy_of_the_call_is_left_alone():
    n = 20 * SR
    far = _speechlike(20, 7)
    mic = _speechlike(20, 8)           # a different conversation altogether
    out, db = echo.cancel(mic, far)
    assert db == 0.0
    assert np.array_equal(out, mic)


def test_a_silent_reference_changes_nothing():
    mic = _speechlike(10, 9)
    out, db = echo.cancel(mic, np.zeros(10 * SR, np.float32))
    assert db == 0.0 and np.array_equal(out, mic)


def test_the_delay_is_found():
    far = _speechlike(15, 10)
    mic = np.concatenate([np.zeros(int(0.12 * SR), np.float32), far])[:len(far)]
    d = echo.estimate_delay(mic, far)
    assert abs(d - int(0.12 * SR)) <= 2


def test_a_headset_session_asks_for_no_reference(monkeypatch, tmp_path):
    """A session with no computer-sound track is not waited for twice."""
    monkeypatch.setattr(process, "_REF_WAIT_S", 0.0)
    monkeypatch.setattr(store, "segments", lambda sid: [])
    process._NO_SYSTEM.clear()
    assert process._system_reference(91, 0, 60000, wait=True) is None
    assert 91 in process._NO_SYSTEM
    # The next piece does not wait at all.
    monkeypatch.setattr(process, "_REF_WAIT_S", 999.0)
    assert process._system_reference(91, 60000, 60000, wait=True) is None


def test_the_cleaned_piece_is_what_gets_transcribed(monkeypatch, tmp_path):
    seen = {}
    cleaned = tmp_path / "mic-00001.webm.clean.wav"
    cleaned.write_bytes(b"x")
    monkeypatch.setattr(process, "_echo_free", lambda seg, path, wait=True: cleaned)
    monkeypatch.setattr(process, "transcribe_file",
                        lambda p, *, prompt="", session_id=None: seen.setdefault("path", p) and [])
    monkeypatch.setattr(store, "segment", lambda sid: {"id": sid, "session_id": 1, "status": "pending",
                                                       "source": "mic", "file": "mic-00001.webm",
                                                       "start_ms": 0, "duration_ms": 60000})
    monkeypatch.setattr(store, "session_dir", lambda sid, user_id=None: tmp_path)
    monkeypatch.setattr(store, "finish_segment", lambda *a, **k: None)
    monkeypatch.setattr(process, "_hint", lambda sid, src: "")
    process._transcribe_segment(5)
    assert seen["path"] == cleaned


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_pieces_are_joined_at_the_time_they_were_recorded(monkeypatch, tmp_path):
    def tone(path, hz, seconds):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"sine=frequency={hz}:duration={seconds}", "-c:a", "libopus", str(path)], check=True)

    sd = tmp_path / "s"
    sd.mkdir()
    tone(sd / "mic-0.webm", 440, 1)
    tone(sd / "system-0.webm", 1760, 1)
    monkeypatch.setattr(store, "session_dir", lambda sid, user_id=None: sd)
    monkeypatch.setattr(store, "segments", lambda sid: [
        {"source": "mic", "seq": 0, "start_ms": 0, "duration_ms": 1000, "file": "mic-0.webm", "silent": False},
        # The other track's piece began 3 s into the conversation.
        {"source": "system", "seq": 0, "start_ms": 3000, "duration_ms": 1000, "file": "system-0.webm",
         "silent": False},
    ])
    assert process.join_audio(1) is True
    rec = sd / store.RECORDING
    raw = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(rec), "-f", "s16le", "-ac", "1",
                          "-ar", str(SR), "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(raw, np.int16).astype(np.float32)
    assert 3.8 < len(x) / SR < 4.4

    def peak_hz(a, b):
        seg = x[int(a * SR):int(b * SR)]
        spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
        return np.fft.rfftfreq(len(seg), 1 / SR)[int(np.argmax(spec))]

    assert abs(peak_hz(0.2, 0.8) - 440) < 15
    assert abs(peak_hz(3.2, 3.8) - 1760) < 15
    assert _rms(x[int(1.5 * SR):int(2.5 * SR)]) < 200          # nothing in the gap
    # The pieces were removed once joined.
    assert not (sd / "mic-0.webm").exists()
