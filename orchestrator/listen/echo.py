"""Take the sound the speakers played out of what the microphone heard.

With speakers (no headset) the microphone hears the other people a second
time, a little late and smeared by the room. That copy is what produced
doubled lines, mis-heard words and a recording that sounds out of step. The
computer's own sound is recorded cleanly as the "system" track, so it works as
a reference: find how late the room's copy is, work out for each frequency how
much of the reference arrives at the microphone (over a short stretch of time,
so a room's reverb is included), and subtract that.

This is plain numpy and is done on one piece at a time. Your own voice is not
in the reference, so it averages out of the estimate and is left alone.
"""
from __future__ import annotations

SR = 16000
_NFFT = 1024
_HOP = 256
_TAPS = 6            # frames of room response modelled: ~100 ms
_MAX_DELAY_S = 0.6   # how far apart the two recordings of one moment may be
_MIN_PEAK = 6.0      # correlation peak over its surroundings that counts as "found"
_MIN_REF_RMS = 30.0  # a reference quieter than this has nothing to subtract
_MIN_GAIN_DB = 1.5   # not worth keeping a result that removed less than this


def _norm(x):
    import numpy as np

    x = x.astype(np.float32)
    return x - float(np.mean(x)) if len(x) else x


def estimate_delay(mic, ref, sr: int = SR, max_delay_s: float = _MAX_DELAY_S):
    """Samples by which the microphone's copy trails the reference (negative
    if it leads), or None when the two do not share a sound."""
    import numpy as np

    n = min(len(mic), len(ref))
    if n < sr:
        return None
    # Work on the loudness shape of the speech band so a room's smearing and
    # the two devices' different frequency response matter less.
    m, r = _norm(mic[:n]), _norm(ref[:n])
    size = 1 << (2 * n - 1).bit_length()
    cc = np.fft.irfft(np.fft.rfft(m, size) * np.conj(np.fft.rfft(r, size)), size)
    lim = int(max_delay_s * sr)
    lags = np.concatenate([cc[-lim:], cc[:lim + 1]])
    k = int(np.argmax(np.abs(lags)))
    peak = float(abs(lags[k]))
    base = float(np.median(np.abs(lags))) + 1e-9
    if peak / base < _MIN_PEAK:
        return None
    return k - lim


def _stft(x, window):
    import numpy as np

    n = len(x)
    pad = _NFFT
    xp = np.concatenate([np.zeros(pad // 2, np.float32), x, np.zeros(pad, np.float32)])
    frames = 1 + max(0, (len(xp) - _NFFT) // _HOP)
    idx = np.arange(_NFFT)[None, :] + _HOP * np.arange(frames)[:, None]
    return np.fft.rfft(xp[idx] * window, axis=1), n


def _istft(spec, n, window):
    import numpy as np

    frames = spec.shape[0]
    out = np.zeros(_NFFT // 2 + _HOP * frames + _NFFT, dtype=np.float32)
    norm = np.zeros_like(out)
    frame_t = np.fft.irfft(spec, _NFFT, axis=1).astype(np.float32) * window
    w2 = (window ** 2).astype(np.float32)
    for i in range(frames):
        a = i * _HOP
        out[a:a + _NFFT] += frame_t[i]
        norm[a:a + _NFFT] += w2
    out = out / np.maximum(norm, 1e-6)
    return out[_NFFT // 2:_NFFT // 2 + n]


def cancel(mic, ref, sr: int = SR, lead: int = 0):
    """(cleaned samples as int16, db removed). Returns the microphone
    unchanged, and 0.0, when it hears no copy of the reference.

    ``ref`` is the computer's sound starting ``lead`` samples before the
    microphone piece begins and running past its end, so a copy that trails
    or leads by a fraction of a second is still covered."""
    import numpy as np

    mic = np.asarray(mic)
    n = len(mic)
    zero = (mic, 0.0)
    if n < sr or ref is None or len(ref) == 0:
        return zero
    m = mic.astype(np.float32)
    full = np.asarray(ref).astype(np.float32)
    here = full[lead:lead + n]
    if len(here) < sr or float(np.sqrt(np.mean(here ** 2))) < _MIN_REF_RMS:
        return zero
    d = estimate_delay(m, here, sr)
    if d is None:
        return zero
    # The reference as it reaches the microphone: sample i of the piece hears
    # what was played d samples earlier.
    r = np.zeros(n, dtype=np.float32)
    a = lead - d
    lo, hi = max(0, a), min(len(full), a + n)
    if hi > lo:
        r[lo - a:hi - a] = full[lo:hi]
    window = np.hanning(_NFFT).astype(np.float32)
    M, _ = _stft(m, window)
    S, _ = _stft(r, window)
    frames, bins = M.shape
    # Frames of the reference over the room's response, per frequency.
    X = np.zeros((frames, bins, _TAPS), dtype=np.complex64)
    for k in range(_TAPS):
        X[k:, :, k] = S[:frames - k] if k else S
    # Least squares per frequency: M ~ sum_k H_k * S_(t-k). Where the reference
    # is quiet there is nothing to learn from, so those frames are left out.
    active = np.sqrt(np.mean(np.abs(S) ** 2, axis=1)) > 1.0
    if int(active.sum()) < 12:
        return zero
    Xa, Ma = X[active], M[active]
    A = np.einsum("tfk,tfj->fkj", np.conj(Xa), Xa)
    scale = np.trace(A, axis1=1, axis2=2).real / _TAPS
    A += (1e-3 * scale + 1e-3)[:, None, None] * np.eye(_TAPS, dtype=np.complex64)
    b = np.einsum("tfk,tf->fk", np.conj(Xa), Ma)
    H = np.linalg.solve(A, b[:, :, None])[:, :, 0]
    R = M - np.einsum("tfk,fk->tf", X, H)
    e_before = float(np.sum(np.abs(M[active]) ** 2)) + 1e-9
    e_after = float(np.sum(np.abs(R[active]) ** 2)) + 1e-9
    gain_db = 10.0 * float(np.log10(e_before / e_after))
    if gain_db < _MIN_GAIN_DB:
        return zero
    out = _istft(R, n, window)
    return np.clip(out, -32768, 32767).astype(np.int16), gain_db
