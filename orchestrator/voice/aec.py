"""Acoustic echo cancellation: cancels the Mac's own system-audio playback
out of the mic signal before it reaches wake-word detection or command
capture.

The bug this fixes: if a video (or anything else) is playing through the
Mac's speakers, the mic hears it too, and it gets mixed into whatever the
user is actually saying — wake-word detection and STT then see contaminated
audio. Muting the speakers or rerouting the default output device are both
explicitly ruled out (the user is actively watching/listening, and the
output device must stay exactly as they set it), so the fix has to happen at
the capture/processing layer: cancel the KNOWN system-audio signal out of the
mic signal, sample by sample, before anything else touches it.

Two parts:

  * `SystemAudioTap` — a live reference of "what the Mac is currently playing
    through its speakers", captured via the same Core Audio Process Tap
    technique `orchestrator/tools/meetings.py` already uses (does NOT mute or
    reroute the default output — the speakers keep playing normally; the tap
    just siphons a copy of the same signal into this process). Unlike
    meetings.py's tap (which writes a WAV file for later transcription), this
    one streams raw PCM continuously to stdout so it can be consumed in real
    time, frame by frame, alongside the live mic feed.

  * `AecFilter` — SpeexDSP's adaptive echo canceller (`speex_echo_state`),
    bound directly via `ctypes` against `libspeexdsp.dylib` rather than the
    `speexdsp` PyPI package. That package was tried first and rejected: its
    checked-in SWIG wrapper still imports the Python 2-era `imp` module
    (removed in 3.12), and — worse — a *fresh* `pip install speexdsp` doesn't
    reliably regenerate it, because setuptools only reruns SWIG when the
    `.i` source is newer than the checked-in `.py`, and the sdist's baked-in
    mtimes make the checked-in (broken) file look up to date. A `ctypes.CDLL`
    binding needs no compiler, no SWIG, and no wheel — just the dynamic
    library at runtime, which is a strictly smaller ask than what the rest of
    this project already requires (e.g. `ffmpeg` for meetings, ad-hoc-signed
    Swift helpers for Process Tap itself).

Fails open everywhere: if the Swift helper won't compile, the tap subprocess
won't start, or `libspeexdsp.dylib` isn't installed, every public function
here degrades to a no-op (mic audio passes straight through unmodified) with
one warning to stderr — never an exception that could break wake-word
detection or command capture. Matches the fail-open convention already used
throughout this package for `muted` / `barge_in_enabled` / etc: getting AEC
wrong should degrade to "aanya behaves as she did before this file existed",
not to a crash.
"""

from __future__ import annotations

import atexit
import ctypes
import ctypes.util
import shutil
import signal as signal_module
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

# Must match orchestrator.voice.audio.SAMPLE_RATE. Not imported from there —
# audio.py imports this module, so importing back would be circular — and the
# whole mic pipeline is hardwired to 16kHz mono anyway (wake.py, bargein.py
# all key off the same constant independently).
SAMPLE_RATE = 16000

# Core Audio Process Taps deliver audio at the hardware / aggregate device
# rate regardless of the AudioStreamBasicDescription we request on the
# AUHAL — measured on this Mac at a steady 48000 Hz even when the ASBD was
# set to 16000 (byte throughput was exactly 3× realtime). meetings.py
# already hard-codes 48000 for the same reason. We ask for 48k explicitly
# and downsample to SAMPLE_RATE in the reader thread so Speex sees a
# far-end reference that lines up with the 16kHz mic stream.
_TAP_NATIVE_RATE = 48000
_TAP_RESAMPLE_RATIO = _TAP_NATIVE_RATE // SAMPLE_RATE  # 3 — integer by design
assert _TAP_NATIVE_RATE % SAMPLE_RATE == 0

_HOME = Path.home() / ".aanya" / "voice"
_BIN_DIR = _HOME / "bin"
_HELPER_NAME = "aec_tap"

# Frame size SpeexDSP processes at once: 10ms, within its documented 10-20ms
# sweet spot. Picked to divide the pipeline's common block sizes exactly
# (record_utterance's 30ms = 480 samples, OpenWakeWord's 250ms step = 4000)
# so the rebuffer rarely hits the fractional-frame underrun path. Filter
# length (echo tail the adaptive filter can span): 512ms. The reference
# here is a direct digital copy (no room reverberation tail to absorb) —
# what this budget actually has to cover is the timing slop between two
# INDEPENDENTLY captured streams (the tap subprocess and the Python mic
# stream), not acoustic multipath.
_FRAME_SAMPLES = 160
_FILTER_TAPS = 8192

# The system-audio tap path (CoreAudio callback → pipe → resample → ring
# buffer) lags the acoustic speaker→mic path by ~40-50ms on this machine
# (measured via cross-correlation of simultaneous captures). Speex can only
# cancel echo when the far-end reference is available *before* or with the
# echo in the mic — a late reference is useless. Delaying the near-end by a
# little more than that lag makes the pairing causal. Costs 80ms of added
# latency on the capture path, which is well under the endpointing silence
# wait and invisible next to STT.
_NEAR_DELAY_SAMPLES = int(0.080 * SAMPLE_RATE)  # 80ms = 1280 samples

_SPEEX_ECHO_SET_SAMPLING_RATE = 24

# speex_preprocess_ctl request codes (from speex_preprocess.h)
_SPEEX_PREPROCESS_SET_DENOISE = 0
_SPEEX_PREPROCESS_SET_AGC = 2
_SPEEX_PREPROCESS_SET_ECHO_SUPPRESS = 20
_SPEEX_PREPROCESS_SET_ECHO_SUPPRESS_ACTIVE = 22
_SPEEX_PREPROCESS_SET_ECHO_STATE = 24

# How long the tap's "ready" handshake gets before giving up.
_START_TIMEOUT_S = 10.0

# ---------------------------------------------------------------------------
# Swift helper: streams raw system-audio PCM to stdout via a private Process
# Tap. Deliberately a SEPARATE helper from meetings.py's audio_router (own
# cache dir, own binary name) rather than extending that one: meetings.py's
# tap writes a WAV file for later batch transcription; this one has a
# completely different contract (continuous raw stdout stream, must start in
# well under a second, runs for the entire life of the voice process) and
# reuses only the proven TECHNIQUE, not the code, so a change to one can't
# regress the other.
# ---------------------------------------------------------------------------

_SWIFT_SOURCE = r'''
import Foundation
import CoreAudio
import AudioToolbox

func die(_ msg: String) -> Never {
    fputs("error: \(msg)\n", stderr)
    exit(1)
}

final class CaptureState: @unchecked Sendable {
    var stopRequested = false
    let au: AudioUnit
    init(au: AudioUnit) { self.au = au }
}

func streamSystem(sampleRate: Double) {
    let tapDesc = CATapDescription(stereoGlobalTapButExcludeProcesses: [AudioObjectID]())
    tapDesc.name = "Aanya AEC Tap"
    tapDesc.isPrivate = true
    tapDesc.muteBehavior = CATapMuteBehavior(rawValue: 0)! // unmuted — speakers keep playing

    var tapID = AudioObjectID()
    var status = AudioHardwareCreateProcessTap(tapDesc, &tapID)
    if status != noErr { die("AudioHardwareCreateProcessTap failed: \(status)") }

    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioTapPropertyUID,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
    var tapUIDRef: CFString? = nil
    var sz = UInt32(MemoryLayout<CFString?>.size)
    status = AudioObjectGetPropertyData(tapID, &addr, 0, nil, &sz, &tapUIDRef)
    guard status == noErr, let tapUID = tapUIDRef as String? else {
        AudioHardwareDestroyProcessTap(tapID)
        die("could not read tap UID")
    }

    let aggUID = "aanya.aec.tap.\(UUID().uuidString)"
    let aggDesc: [String: Any] = [
        kAudioAggregateDeviceNameKey as String: "Aanya AEC Tap Device",
        kAudioAggregateDeviceUIDKey as String: aggUID,
        kAudioAggregateDeviceIsPrivateKey as String: true,
        kAudioAggregateDeviceIsStackedKey as String: false,
        kAudioAggregateDeviceTapListKey as String: [[
            kAudioSubTapUIDKey as String: tapUID,
            kAudioSubTapDriftCompensationKey as String: true,
        ]],
    ]
    var aggID = AudioObjectID(0)
    status = AudioHardwareCreateAggregateDevice(aggDesc as CFDictionary, &aggID)
    if status != noErr {
        AudioHardwareDestroyProcessTap(tapID)
        die("AudioHardwareCreateAggregateDevice failed: \(status)")
    }

    var acd = AudioComponentDescription(
        componentType: kAudioUnitType_Output,
        componentSubType: kAudioUnitSubType_HALOutput,
        componentManufacturer: kAudioUnitManufacturer_Apple,
        componentFlags: 0, componentFlagsMask: 0)
    guard let comp = AudioComponentFindNext(nil, &acd) else {
        AudioHardwareDestroyAggregateDevice(aggID)
        AudioHardwareDestroyProcessTap(tapID)
        die("HAL output component not found")
    }
    var au: AudioUnit?
    AudioComponentInstanceNew(comp, &au)
    guard let audioUnit = au else {
        AudioHardwareDestroyAggregateDevice(aggID)
        AudioHardwareDestroyProcessTap(tapID)
        die("could not create AudioUnit")
    }

    var enable: UInt32 = 1
    var disable: UInt32 = 0
    AudioUnitSetProperty(audioUnit, kAudioOutputUnitProperty_EnableIO,
                         kAudioUnitScope_Input, 1, &enable, UInt32(MemoryLayout<UInt32>.size))
    AudioUnitSetProperty(audioUnit, kAudioOutputUnitProperty_EnableIO,
                         kAudioUnitScope_Output, 0, &disable, UInt32(MemoryLayout<UInt32>.size))
    var dev = aggID
    AudioUnitSetProperty(audioUnit, kAudioOutputUnitProperty_CurrentDevice,
                         kAudioUnitScope_Global, 0, &dev, UInt32(MemoryLayout<AudioObjectID>.size))

    // Mono int16 at the hardware rate we were given. Process Taps ignore
    // attempts to run the AUHAL callback at a different rate than the
    // aggregate device (measured: requesting 16kHz still delivered 48kHz
    // throughput), so the caller passes the native rate and resamples.
    var asbd = AudioStreamBasicDescription(
        mSampleRate: sampleRate,
        mFormatID: kAudioFormatLinearPCM,
        mFormatFlags: kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked,
        mBytesPerPacket: 2, mFramesPerPacket: 1, mBytesPerFrame: 2,
        mChannelsPerFrame: 1, mBitsPerChannel: 16, mReserved: 0)
    status = AudioUnitSetProperty(audioUnit, kAudioUnitProperty_StreamFormat,
                         kAudioUnitScope_Output, 1, &asbd,
                         UInt32(MemoryLayout<AudioStreamBasicDescription>.size))
    if status != noErr { die("set stream format failed: \(status)") }

    let state = CaptureState(au: audioUnit)
    let retained = Unmanaged.passRetained(state)

    var cb = AURenderCallbackStruct(
        inputProc: { (inRefCon, ioActionFlags, inTimeStamp, _, inNumberFrames, _) in
            let st = Unmanaged<CaptureState>.fromOpaque(inRefCon).takeUnretainedValue()
            if st.stopRequested { return noErr }
            var buffer = [Int16](repeating: 0, count: Int(inNumberFrames))
            return buffer.withUnsafeMutableBufferPointer { buf -> OSStatus in
                var abl = AudioBufferList(
                    mNumberBuffers: 1,
                    mBuffers: AudioBuffer(
                        mNumberChannels: 1,
                        mDataByteSize: UInt32(buf.count * MemoryLayout<Int16>.size),
                        mData: UnsafeMutableRawPointer(buf.baseAddress)
                    )
                )
                var flags = ioActionFlags.pointee
                let err = AudioUnitRender(st.au, &flags, inTimeStamp, 1, inNumberFrames, &abl)
                if err != noErr { return err }
                buf.withMemoryRebound(to: UInt8.self) { bytes in
                    _ = write(1, bytes.baseAddress, bytes.count)
                }
                return noErr
            }
        },
        inputProcRefCon: retained.toOpaque()
    )
    AudioUnitSetProperty(audioUnit, kAudioOutputUnitProperty_SetInputCallback,
                         kAudioUnitScope_Global, 0, &cb, UInt32(MemoryLayout<AURenderCallbackStruct>.size))

    status = AudioUnitInitialize(audioUnit)
    if status != noErr {
        AudioComponentInstanceDispose(audioUnit)
        AudioHardwareDestroyAggregateDevice(aggID)
        AudioHardwareDestroyProcessTap(tapID)
        retained.release()
        die("AudioUnitInitialize failed: \(status)")
    }
    status = AudioOutputUnitStart(audioUnit)
    if status != noErr {
        AudioComponentInstanceDispose(audioUnit)
        AudioHardwareDestroyAggregateDevice(aggID)
        AudioHardwareDestroyProcessTap(tapID)
        retained.release()
        die("AudioOutputUnitStart failed: \(status)")
    }

    signal(SIGINT) { _ in }
    signal(SIGTERM) { _ in }
    let sigSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
    let sigSrc2 = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
    let stop: () -> Void = {
        state.stopRequested = true
        CFRunLoopStop(CFRunLoopGetMain())
    }
    sigSrc.setEventHandler(handler: stop)
    sigSrc2.setEventHandler(handler: stop)
    sigSrc.resume()
    sigSrc2.resume()

    // "ready" goes to STDERR — stdout is a pure raw-PCM stream from here on.
    fputs("ready\n", stderr)
    fflush(stderr)

    CFRunLoopRun()

    AudioOutputUnitStop(audioUnit)
    AudioComponentInstanceDispose(audioUnit)
    AudioHardwareDestroyAggregateDevice(aggID)
    AudioHardwareDestroyProcessTap(tapID)
    retained.release()
}

let args = CommandLine.arguments
let rate: Double = args.count >= 2 ? (Double(args[1]) ?? 48000) : 48000
streamSystem(sampleRate: rate)
'''


def _helper_path() -> Path:
    return _BIN_DIR / _HELPER_NAME


def _source_path() -> Path:
    return _BIN_DIR / f"{_HELPER_NAME}.swift"


def _helper_current() -> bool:
    helper = _helper_path()
    src = _source_path()
    if not (helper.is_file() and src.is_file()):
        return False
    try:
        return src.read_text(encoding="utf-8") == _SWIFT_SOURCE
    except OSError:
        return False


def _compile_helper() -> str | None:
    """Compile the Swift tap helper. Returns an error string, or None on success."""
    _BIN_DIR.mkdir(parents=True, exist_ok=True)
    src = _source_path()
    src.write_text(_SWIFT_SOURCE, encoding="utf-8")
    swiftc = shutil.which("swiftc") or "/usr/bin/swiftc"
    try:
        proc = subprocess.run(
            [swiftc, "-O",
             "-framework", "CoreAudio",
             "-framework", "AudioToolbox",
             "-framework", "Foundation",
             str(src), "-o", str(_helper_path())],
            capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        return f"swiftc failed to run: {exc}"
    if proc.returncode != 0 or not _helper_path().is_file():
        return f"swiftc compile failed: {(proc.stderr or proc.stdout or '').strip()[:500]}"
    try:
        _helper_path().chmod(_helper_path().stat().st_mode | 0o111)
    except OSError:
        pass
    return None


class SystemAudioTap:
    """Live reference of what the Mac is currently playing through its
    speakers, as raw int16 mono PCM at `SAMPLE_RATE`.

    Runs the streaming helper as a long-lived subprocess for the life of the
    voice process, with a background thread continuously draining its stdout
    into a small ring buffer. `read(n)` pops the next n samples; if fewer
    than n have arrived (nothing is currently playing, or the tap hasn't
    caught up yet), the gap is filled with zeros — which is exactly the
    right behavior for AEC: a zero reference makes the canceller a no-op, so
    "nothing playing" naturally becomes "pass the mic through unchanged"
    rather than a special case.
    """

    # Bound the buffer so a period where nobody calls read() (the tap keeps
    # streaming even when no mic capture is active) can't grow unboundedly —
    # drop the oldest audio instead. Generous relative to how often callers
    # actually drain it (every capture start calls drain() anyway).
    _MAX_BUFFERED_BYTES = SAMPLE_RATE * 2 * 10  # 10s

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._buf = bytearray()
        self._raw_carry = bytearray()  # partial 48kHz samples awaiting resample
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._warned = False
        self._stopped = threading.Event()

    def _warn_once(self, msg: str) -> None:
        if not self._warned:
            self._warned = True
            print(f"[voice] AEC system-audio reference unavailable ({msg}); "
                  "mic audio will not be echo-cancelled.", file=sys.stderr, flush=True)

    def is_active(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def ensure_started(self) -> None:
        """Idempotent. Compiles the helper if needed and starts the tap
        subprocess once; safe to call repeatedly (e.g. every capture start)."""
        if self.is_active():
            return
        with self._start_lock:
            if self.is_active():
                return
            self._stopped.clear()
            if not _helper_current():
                err = _compile_helper()
                if err:
                    self._warn_once(err)
                    return
            try:
                proc = subprocess.Popen(
                    [str(_helper_path()), str(_TAP_NATIVE_RATE)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    bufsize=0,
                )
            except Exception as exc:
                self._warn_once(f"failed to start: {exc}")
                return
            assert proc.stderr is not None
            # readline() alone can block forever if the helper hangs before
            # printing "ready", which would freeze the first mic capture.
            # Drain stderr on a short-lived thread and wait on an Event so the
            # deadline is always honored.
            ready_box: list[str | None] = [None]
            ready_event = threading.Event()

            def _wait_ready() -> None:
                try:
                    while True:
                        line = proc.stderr.readline()
                        if not line:
                            ready_box[0] = "tap exited before ready"
                            break
                        text = line.decode("utf-8", "replace").strip()
                        if text == "ready":
                            ready_box[0] = "ready"
                            break
                        if text.startswith("error:"):
                            ready_box[0] = text
                            break
                except Exception as exc:
                    ready_box[0] = f"tap ready-handshake failed: {exc}"
                finally:
                    ready_event.set()

            threading.Thread(target=_wait_ready, daemon=True).start()
            if not ready_event.wait(timeout=_START_TIMEOUT_S):
                try:
                    proc.terminate()
                except Exception:
                    pass
                self._warn_once("tap did not become ready in time")
                return
            status = ready_box[0]
            if status != "ready":
                try:
                    proc.terminate()
                except Exception:
                    pass
                if proc.poll() is not None and status == "tap exited before ready":
                    try:
                        err = proc.stderr.read().decode("utf-8", "replace")
                        status = f"tap exited early: {err.strip()[:300]}"
                    except Exception:
                        pass
                self._warn_once(status or "tap failed to start")
                return
            self._proc = proc
            self._reader = threading.Thread(target=self._read_loop, daemon=True)
            self._reader.start()

    @staticmethod
    def _downsample_48k_to_16k(pcm48: bytes) -> bytes:
        """Integer-ratio 48k→16k: average each group of 3 int16 samples.
        Cheap anti-alias (better than naive stride) without pulling in a
        resampler dependency. Input length must be a multiple of 6 bytes
        (3 int16 samples); callers trim via the carry buffer."""
        samples = np.frombuffer(pcm48, dtype=np.int16)
        # Guard: reshape needs a multiple of the ratio.
        n = (len(samples) // _TAP_RESAMPLE_RATIO) * _TAP_RESAMPLE_RATIO
        if n == 0:
            return b""
        grouped = samples[:n].reshape(-1, _TAP_RESAMPLE_RATIO).astype(np.int32)
        down = grouped.mean(axis=1).astype(np.int16)
        return down.tobytes()

    def _read_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        try:
            while not self._stopped.is_set():
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                with self._lock:
                    self._raw_carry.extend(chunk)
                    # Keep complete int16 samples only; leave a trailing odd byte.
                    if len(self._raw_carry) & 1:
                        odd = self._raw_carry[-1:]
                        body = self._raw_carry[:-1]
                    else:
                        odd = b""
                        body = bytes(self._raw_carry)
                    # Resample in whole groups of `_TAP_RESAMPLE_RATIO` samples.
                    group_bytes = _TAP_RESAMPLE_RATIO * 2
                    usable = len(body) - (len(body) % group_bytes)
                    if usable <= 0:
                        self._raw_carry = bytearray(body + odd)
                        continue
                    # Drop the lock only around the numpy work — buffer
                    # mutation stays serialized with drain()/read().
                    to_resample = bytes(body[:usable])
                    leftover = body[usable:] + odd
                    self._raw_carry = bytearray(leftover)
                down = self._downsample_48k_to_16k(to_resample)
                if not down:
                    continue
                with self._lock:
                    self._buf.extend(down)
                    overflow = len(self._buf) - self._MAX_BUFFERED_BYTES
                    if overflow > 0:
                        del self._buf[:overflow]
        except Exception:
            pass

    def read(self, n_samples: int) -> np.ndarray:
        """Pop the next n_samples int16 samples at SAMPLE_RATE. Zero-pads on underrun."""
        n_bytes = n_samples * 2
        with self._lock:
            if len(self._buf) >= n_bytes:
                data = bytes(self._buf[:n_bytes])
                del self._buf[:n_bytes]
            else:
                data = bytes(self._buf) + b"\x00" * (n_bytes - len(self._buf))
                self._buf.clear()
        return np.frombuffer(data, dtype=np.int16)

    def drain(self) -> None:
        """Discard whatever reference audio has accumulated while nothing was
        reading it, so the next read() lines up with 'now' instead of replaying
        a stale backlog (e.g. from the seconds spent on STT/answer generation
        between one capture window and the next)."""
        with self._lock:
            self._buf.clear()
            self._raw_carry.clear()

    def stop(self) -> None:
        self._stopped.set()
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.send_signal(signal_module.SIGINT)
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        if self._reader is not None:
            self._reader.join(timeout=2)


def _find_libspeexdsp() -> str | None:
    found = ctypes.util.find_library("speexdsp")
    if found:
        return found
    for candidate in (
        "/opt/homebrew/lib/libspeexdsp.dylib",
        "/usr/local/lib/libspeexdsp.dylib",
        "/opt/homebrew/opt/speexdsp/lib/libspeexdsp.dylib",
    ):
        if Path(candidate).exists():
            return candidate
    return None


class _SpeexEchoCanceller:
    """Thin ctypes binding for speex_echo_* plus the linked preprocessor
    for residual-echo suppression. Linear AEC alone lands ~8-10dB on real
    laptop speaker→mic echo (enough to hear in the energy, not enough to
    keep Whisper from transcribing the residual); the preprocessor's
    residual suppressor is what pushes loud system audio below STT."""

    def __init__(self, frame_size: int, filter_length: int, sample_rate: int) -> None:
        lib_path = _find_libspeexdsp()
        if not lib_path:
            raise RuntimeError(
                "libspeexdsp.dylib not found — install with `brew install speexdsp`"
            )
        lib = ctypes.CDLL(lib_path)
        lib.speex_echo_state_init.restype = ctypes.c_void_p
        lib.speex_echo_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.speex_echo_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.speex_echo_cancellation.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int16),
            ctypes.POINTER(ctypes.c_int16),
            ctypes.POINTER(ctypes.c_int16),
        ]
        lib.speex_echo_state_destroy.argtypes = [ctypes.c_void_p]
        lib.speex_preprocess_state_init.restype = ctypes.c_void_p
        lib.speex_preprocess_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.speex_preprocess_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.speex_preprocess_run.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16)]
        lib.speex_preprocess_state_destroy.argtypes = [ctypes.c_void_p]
        self._lib = lib
        self._frame_size = frame_size
        self._state = lib.speex_echo_state_init(frame_size, filter_length)
        if not self._state:
            raise RuntimeError("speex_echo_state_init failed")
        rate = ctypes.c_int(sample_rate)
        lib.speex_echo_ctl(self._state, _SPEEX_ECHO_SET_SAMPLING_RATE, ctypes.byref(rate))

        self._pp = lib.speex_preprocess_state_init(frame_size, sample_rate)
        if not self._pp:
            lib.speex_echo_state_destroy(self._state)
            self._state = None
            raise RuntimeError("speex_preprocess_state_init failed")
        # Residual echo suppressor — aggressive when the near-end is quiet
        # (system audio alone), milder during double-talk so the user's own
        # speech survives. Values are max attenuation in dB (negative).
        echo_suppress = ctypes.c_int(-40)
        echo_suppress_active = ctypes.c_int(-15)
        denoise = ctypes.c_int(0)  # leave denoising off — endpointing owns noise
        agc = ctypes.c_int(0)
        lib.speex_preprocess_ctl(self._pp, _SPEEX_PREPROCESS_SET_DENOISE, ctypes.byref(denoise))
        lib.speex_preprocess_ctl(self._pp, _SPEEX_PREPROCESS_SET_AGC, ctypes.byref(agc))
        lib.speex_preprocess_ctl(
            self._pp, _SPEEX_PREPROCESS_SET_ECHO_SUPPRESS, ctypes.byref(echo_suppress)
        )
        lib.speex_preprocess_ctl(
            self._pp, _SPEEX_PREPROCESS_SET_ECHO_SUPPRESS_ACTIVE,
            ctypes.byref(echo_suppress_active),
        )
        lib.speex_preprocess_ctl(
            self._pp, _SPEEX_PREPROCESS_SET_ECHO_STATE, self._state
        )

    def process(self, near: np.ndarray, far: np.ndarray) -> np.ndarray:
        out = np.zeros(self._frame_size, dtype=np.int16)
        near_c = np.ascontiguousarray(near, dtype=np.int16)
        far_c = np.ascontiguousarray(far, dtype=np.int16)
        self._lib.speex_echo_cancellation(
            self._state,
            near_c.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            far_c.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            out.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        )
        # Residual echo suppression in-place on the cancelled frame.
        self._lib.speex_preprocess_run(
            self._pp,
            out.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        )
        return _spectral_residual_gate(out, far_c)

    def close(self) -> None:
        if getattr(self, "_pp", None):
            self._lib.speex_preprocess_state_destroy(self._pp)
            self._pp = None
        if self._state:
            self._lib.speex_echo_state_destroy(self._state)
            self._state = None


def _spectral_residual_gate(cleaned: np.ndarray, far: np.ndarray) -> np.ndarray:
    """Attenuate frequency bins in `cleaned` that still look like the far-end.

    Speex's linear filter + residual suppressor get ~8-10dB on real laptop
    speaker→mic echo — enough to hear in the energy, not enough to stop
    Whisper transcribing loud system audio. This gate compares magnitude
    spectra frame-by-frame and ducks bins where the far-end dominates,
    which is safe for the echo-only case and mostly preserves near-end
    speech that occupies different bins (double-talk). Purely numpy — no
    extra dependency.
    """
    far_f = far.astype(np.float32)
    far_rms = float(np.sqrt(np.mean(far_f * far_f)))
    if far_rms < 200:
        return cleaned  # nothing playing — don't touch
    clean_f = cleaned.astype(np.float32)
    # Real FFT; window lightly to limit spectral leakage.
    window = np.hanning(len(clean_f)).astype(np.float32)
    C = np.fft.rfft(clean_f * window)
    F = np.fft.rfft(far_f * window)
    c_mag = np.abs(C)
    f_mag = np.abs(F)
    # Gain per bin: 1 when far is quiet in that bin, → floor when far dominates.
    # alpha controls aggressiveness; floor keeps a little residual so it
    # doesn't sound metallic when it ducks.
    alpha = 4.0
    floor = 0.05
    gain = 1.0 / (1.0 + alpha * f_mag / (c_mag + 1e-3))
    gain = np.maximum(gain, floor)
    gated = np.fft.irfft(C * gain, n=len(clean_f))
    # Renormalize window energy roughly.
    gated = gated / (np.mean(window) + 1e-6) * 0.5
    return np.clip(gated, -32768, 32767).astype(np.int16)


class AecFilter:
    """Streaming echo-cancellation over a mic block of ANY size.

    Callers hand in whatever block size they already read from the mic
    (record_utterance's 30ms blocks, the wake detector's 250ms steps) and get
    back a same-length, echo-cancelled block. Internally, audio is rebuffered
    into fixed `_FRAME_SAMPLES` chunks (what SpeexDSP actually wants) with a
    small carry across calls — so the caller's framing never has to know or
    care about the filter's internal frame size.

    A fixed `_NEAR_DELAY_SAMPLES` delay is applied to the mic path so the
    (lagging) system-audio reference is causally aligned with the echo; see
    the constant's comment for the measurement that set it.
    """

    def __init__(self, tap: SystemAudioTap) -> None:
        self._tap = tap
        self._ec: _SpeexEchoCanceller | None = None
        self._ec_failed = False
        self._near_delay = np.zeros(0, dtype=np.int16)
        self._far_buf = np.zeros(0, dtype=np.int16)
        self._out_buf = np.zeros(0, dtype=np.int16)
        self._warned = False

    def _ensure_ec(self) -> bool:
        if self._ec is not None:
            return True
        if self._ec_failed:
            return False
        try:
            self._ec = _SpeexEchoCanceller(_FRAME_SAMPLES, _FILTER_TAPS, SAMPLE_RATE)
            return True
        except Exception as exc:
            self._ec_failed = True
            if not self._warned:
                self._warned = True
                print(f"[voice] AEC disabled ({exc}); mic audio will not be "
                      "echo-cancelled.", file=sys.stderr, flush=True)
            return False

    def reset(self) -> None:
        """Drop any carried-over samples. Call alongside `begin_capture()` so
        a fresh mic stream doesn't get fed stale carry from a previous one."""
        self._near_delay = np.zeros(0, dtype=np.int16)
        self._far_buf = np.zeros(0, dtype=np.int16)
        self._out_buf = np.zeros(0, dtype=np.int16)

    def process(self, block: np.ndarray) -> np.ndarray:
        if not self._ensure_ec() or not self._tap.is_active():
            return block
        assert self._ec is not None
        block = np.ascontiguousarray(block, dtype=np.int16).reshape(-1)
        # Keep near and far timelines the same length: every mic sample has a
        # same-wall-clock tap sample. Speex then sees near[i] paired with
        # far[i + NEAR_DELAY], which compensates for the tap path lagging the
        # acoustic path.
        self._near_delay = np.concatenate([self._near_delay, block])
        self._far_buf = np.concatenate([self._far_buf, self._tap.read(len(block))])

        while (
            len(self._near_delay) >= _NEAR_DELAY_SAMPLES + _FRAME_SAMPLES
            and len(self._far_buf) >= _NEAR_DELAY_SAMPLES + _FRAME_SAMPLES
        ):
            near = self._near_delay[:_FRAME_SAMPLES]
            far = self._far_buf[_NEAR_DELAY_SAMPLES:_NEAR_DELAY_SAMPLES + _FRAME_SAMPLES]
            try:
                cleaned = self._ec.process(near, far)
            except Exception:
                cleaned = near
            self._out_buf = np.concatenate([self._out_buf, cleaned])
            self._near_delay = self._near_delay[_FRAME_SAMPLES:]
            self._far_buf = self._far_buf[_FRAME_SAMPLES:]

        n = len(block)
        if len(self._out_buf) >= n:
            out, self._out_buf = self._out_buf[:n], self._out_buf[n:]
            return out
        # Startup: delay line still filling. Pass the raw block through so
        # we never stall the capture loop; the first ~80ms of each capture
        # window is uncancelled (acceptable — it's usually trailing wake-word
        # silence or the very start of speech).
        available = len(self._out_buf)
        if available == 0:
            return block
        shortfall = n - available
        out = np.concatenate([self._out_buf, block[-shortfall:]])
        self._out_buf = np.zeros(0, dtype=np.int16)
        return out


_tap = SystemAudioTap()
_filter = AecFilter(_tap)


def begin_capture() -> None:
    """Call once, right before opening a fresh mic InputStream (both the
    wake-word wait and record_utterance do this). Starts the system-audio tap
    on first use, and discards whatever reference audio piled up since the
    last capture window so the next block read lines up with 'now' rather
    than replaying a stale backlog from the idle gap (STT, answer generation,
    speaking) between one capture and the next."""
    try:
        _tap.ensure_started()
        _tap.drain()
        _filter.reset()
    except Exception:  # AEC must never be able to break mic capture
        pass


def cancel_echo(block: np.ndarray) -> np.ndarray:
    """Remove system-audio echo from one mic block. Same length in and out.
    Never raises — any internal failure returns the block unmodified."""
    try:
        return _filter.process(block)
    except Exception:
        return block


def shutdown() -> None:
    """Stop the tap subprocess. Registered via atexit; also safe to call
    directly (e.g. in tests)."""
    try:
        _tap.stop()
    except Exception:
        pass


atexit.register(shutdown)
