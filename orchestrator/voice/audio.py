import io
import queue
import subprocess
import threading
import wave
from collections import deque

import numpy as np
import sounddevice as sd

from . import aec, events

# A short, quiet built-in macOS sound (~0.56s) — played the instant the wake
# word fires and the assistant starts listening, so there's audible
# confirmation without anything jarring.
_WAKE_CHIME_PATH = "/System/Library/Sounds/Tink.aiff"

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

# Set while the user has muted aanya from the HUD. Default clear (unmuted).
# Shared the same way as `speaking`: the HUD toggles it; the voice loop reads
# it at the listen choke point AND every wake detector / record_utterance
# checks it mid-listen so muting while already inside listen_for_command
# (the normal idle state) aborts capture instead of only looking muted.
# Fail-safe: if the HUD never loads or errors, this stays clear and listening
# continues normally. Does NOT tear down the mic/audio pipeline — warm standby.
muted = threading.Event()

# Set while the HUD is in keyboard-input mode (noiseless typed commands).
# Same Event pattern as `muted` / `speaking`: the HUD sets it when the user
# clicks the keyboard button; wake detectors and record_utterance abort so
# the mic stands down while typing; the voice loop waits for a submitted
# string on `typed_commands` instead. Default clear — a missing HUD never
# blocks listening. Fail-safe: clearing the flag (Esc / toggle off) without
# a submit just returns to wake-word listening.
keyboard_input = threading.Event()

# Typed commands submitted from the HUD (Enter in keyboard mode). The voice
# loop drains this the same way it drains barge-in commands — into the exact
# same handler path as a spoken transcript. Kept here (not in loop.py) so the
# HUD can enqueue without importing the voice loop.
typed_commands: queue.Queue = queue.Queue()

# Set while barge-in (talk-over interruption during TTS) is enabled.
# Default CLEAR = DISABLED: she keeps speaking if the user talks over her.
# Same Event pattern as `speaking` / `muted`. Flip on later via
# `set_barge_in_enabled(True)` when interruption should be live again.
# Fail-safe: if reading the flag errors, treat as disabled (never interrupt).
barge_in_enabled = threading.Event()


def listen_interrupted() -> bool:
    """True when the HUD wants the mic to stand down (mute or keyboard mode).

    Wake detectors and record_utterance check this mid-listen so flipping
    either flag while already inside listen_for_command aborts cleanly.
    """
    return muted.is_set() or keyboard_input.is_set()


def submit_typed_command(text: str) -> None:
    """HUD Enter: leave keyboard mode and enqueue `text` for the voice loop.

    Empty/whitespace-only input is ignored (mode still exits — same as Esc
    for a blank field). The loop treats a queued string exactly like a
    spoken command. Put-then-clear order matters: the awaiter may observe
    the flag drop between the two, and must still find the text on the queue.
    """
    text = (text or "").strip()
    if not text:
        keyboard_input.clear()
        return
    typed_commands.put(text)
    keyboard_input.clear()


def cancel_keyboard_input() -> None:
    """HUD Esc / keyboard-button toggle-off: leave mode without sending."""
    keyboard_input.clear()


def set_barge_in_enabled(enabled: bool) -> None:
    """Turn talk-over interruption on (`True`) or off (`False`). Default is off."""
    if enabled:
        barge_in_enabled.set()
    else:
        barge_in_enabled.clear()


def is_barge_in_enabled() -> bool:
    """Whether barge-in is currently on. Any error -> False (do not interrupt)."""
    try:
        return barge_in_enabled.is_set()
    except Exception:
        return False


# Set to end the current capture immediately — the "I'm done talking" signal
# (Enter, in voice mode). Endpointing alone can only guess when someone has
# finished, so it waits out _SILENCE_DURATION_S on every command and will keep
# recording through a pause mid-thought. This lets the user close the utterance
# themselves the moment they're done, or deliberately capture only one specific
# part of what they're saying. Purely additive: if nothing ever sets it,
# recording behaves exactly as before.
stop_requested = threading.Event()

# Endpointing tuning. RMS is on int16 samples (0-32767 scale).
#
# A FIXED absolute threshold was the original design and it fails in a noisy
# room: if the room's own noise floor sits above the threshold, "silence" never
# occurs, the silence run never accumulates, and the recording runs to the hard
# cap every single time. That isn't a failure to hear the END of speech — it's
# that a noisy room is never "silent" by that definition, so the recording can
# only be ended by hand.
#
# Three gates now decide whether a block is the user still talking. Every
# constant below was measured by replaying real speech mixed with generated
# room noise (white/fan/traffic/babble) at RMS 50-3000; see the table in
# CLAUDE.md.
_SILENCE_RMS_THRESHOLD = 300  # absolute floor, unchanged, for a quiet room

# How long the audio must stay below the bar before the utterance is considered
# finished.
#
# This number does NOT arrive intact as pause tolerance: the silence run starts
# at the first sub-bar block, and the tail of a spoken phrase decays below the
# bar while the person is still finishing the word. Measured by replaying real
# speech with the file's own trailing silence trimmed off, so "pause" means an
# actual pause: at 2.0s configured, the longest survivable mid-instruction pause
# was only 1.28s (normal voice) / 1.37s (quiet voice) — roughly 0.7s is eaten by
# that decay before the pause even begins.
#
# 1.3s is far shorter than a person composing a multi-clause instruction, which
# is exactly how this was reported: dictating "in the cadsync codebase, in the
# admin panel, in the IPD section, now I want..." was cut at every clause
# boundary, four times in a row, each fragment answered as if it were a whole
# command. Set so the EFFECTIVE tolerance is ~2.3s rather than the nominal one.
_SILENCE_DURATION_S = 3.0

# Once the user has already paused and resumed within this same utterance, they
# have demonstrated they are composing rather than finished, so patience goes
# up for the rest of it (effective tolerance ~4.3s).
#
# Adaptive rather than simply raising the base, because this timeout is dead air
# on EVERY command before transcription can even start — the single largest
# latency contributor in the voice path. Charging every "what's the time" an
# extra second to accommodate long dictation would trade one complaint for
# another; this way the cost lands only on the utterances that need it.
_SILENCE_DURATION_COMPOSING_S = 5.0

# A sub-bar run at least this long counts as a real pause (rather than the
# ordinary gap between words) — resuming after one is what marks the user as
# still composing.
_COMPOSING_PAUSE_S = 0.7

# 1. Adaptive floor: the threshold rises with the room. The floor is a low
#    percentile over a rolling window rather than a mean — during speech the
#    gaps between syllables still sit near the true floor, so this tracks the
#    room and not the speaker. Only blocks that do NOT look like speech feed
#    this estimate — deriving the room's level from audio that includes the
#    speaker is what made an early version raise the bar above the speaker's
#    own voice, so that someone already talking when recording began was never
#    heard at all. Until there is enough evidence about the room, the bar stays
#    at the plain absolute floor; erring low merely behaves like the old code,
#    while erring high would cut someone off.
_NOISE_WINDOW_BLOCKS = 200  # ~6s of history at 30ms blocks
_NOISE_MIN_BLOCKS = 25  # ~0.75s before the room estimate is trusted at all
_NOISE_PERCENTILE = 75
_NOISE_MULTIPLIER = 1.5

# 2. Speech gate: loudness alone cannot tell a fan from a voice, and modulated
#    noise (traffic swells, music) re-crosses any energy threshold forever.
#    Speech is harmonic and concentrated in 300-3400 Hz; room noise is either
#    broadband or low-frequency rumble. Measured on real speech vs generated
#    noise: voice-band ratio 0.53 vs 0.06-0.38, flatness 0.13 vs 0.36-0.85.
#    The band ratio alone lets white noise through (it is flat, so ~38% of its
#    energy lands in the band); flatness is what rejects that, so both apply.
_VOICE_BAND_HZ = (300.0, 3400.0)
_VOICE_BAND_MIN = 0.30
_FLATNESS_MAX = 0.60

# 3. Speaker-level gate: a near-field mic hears you several times louder than
#    anything across the room, so once we know how loud you are, sound far
#    below that isn't you. This is what ends a recording when other people or a
#    TV are audible — the case the spectral gate cannot help with, since that
#    really is speech.
#
#    Measured against a 20s recording of a genuinely noisy room (other voices
#    audible, block RMS median 523 / p90 1641), replaying a real command mixed
#    into it at several volumes:
#
#        ratio   command at 100%   70%      50%      35%
#        0.30    ok                ok       RAN ON   RAN ON
#        0.60    ok                ok       RAN ON   RAN ON
#        0.70    ok                ok       ok       ok
#
#    A HIGHER bar terminates MORE reliably, which reads backwards until you see
#    why: too low a bar lets room noise keep clearing it, so the silence run
#    resets forever and the recording never ends.
#
#    The speaker's level is a MEDIAN over recent speech blocks, never a running
#    peak. Real speech has enormous block-to-block dynamic range (measured on
#    one ordinary sentence: 1380 to 14636), so a peak-follower defines the
#    speaker by their loudest syllable and then rejects the rest of the
#    sentence. A median describes how loud they typically are, and falls again
#    when they speak more softly.
#
#    With the median in place this ratio no longer changes any measured
#    outcome (0.35 to 0.70 all behave identically), so it sits low: cutting
#    someone off mid-sentence is far worse than a recording that runs a little
#    long, and the low value leaves headroom for deliveries not covered here.
_SPEAKER_DROP_RATIO = 0.45
_SPEECH_LEVEL_WINDOW = 100  # ~3s of speech blocks
_SPEECH_LEVEL_MIN = 8  # don't trust the median until there's some speech
_SPEECH_LEVEL_PERCENTILE = 50

#    Before the user has actually been heard, the only reference is the wake
#    word's loudness, and that needs a much gentler ratio: it is a PEAK (1.30x a
#    typical speech block, measured) taken from a DIFFERENT utterance, and
#    people say "aanya" more firmly than the command that follows. Applying the
#    0.70 above to it puts the bar above the speaker and loses the command
#    outright. Swept jointly with the ratio above against the real room
#    recording: anything in 0.15-0.40 behaves identically, so this sits in the
#    middle of a wide safe band rather than on an edge.
_SEED_DROP_RATIO = 0.25

# 4. Audibility ceiling: the bar may never rise above what this speaker actually
#    reaches. Every gate above is a FLOOR, combined with max(), so a loud room
#    could push the bar clean over the user's own voice — at which point nothing
#    they say registers and the recording ends mid-sentence with no pause at
#    all. Measured: a quiet speaker (wake peak 520, block p90 308) in fan noise
#    at RMS 300 gets a room bar of 450 and a pause tolerance of 0.00s — cut off
#    instantly, exactly as reported.
#
#    Clamping the energy bar is safe because energy is not what rejects noise:
#    `is_user` also requires the block to be speech-SHAPED, and a fan never is,
#    however loud it gets. So the spectral gate still ends recordings in a noisy
#    room, while the energy bar goes back to doing only the job it can actually
#    do — separating the near-field user from quieter, further-away sound.
#    (Another VOICE at the user's own level remains unseparable; that is the
#    documented limitation, and no threshold fixes it.)
#
#    The seed gets the tighter ratio of the two because it is a PEAK from the
#    wake word (~1.3x a typical speech block), whereas the speaker level is
#    already a median of blocks that cleared the room bar.
_SEED_CEILING_RATIO = 0.55
_SPEAKER_CEILING_RATIO = 0.75

# Bounded wait for speech to begin. Without this the loop could never exit when
# speech never started at all (the loop bound counted recorded frames, and no
# frames are recorded before speech starts — so saying "aanya" and then nothing
# hung the listener indefinitely, not even stopped by the hard cap).
_START_TIMEOUT_S = 8.0

# Hard cap on a single utterance. This is a RUNAWAY SAFETY NET only (stuck mic,
# endless background noise) — NOT the normal way a recording ends. Normal
# commands end on _SILENCE_DURATION_S of silence, so this must be generous
# enough to never truncate someone who is still actively speaking. Raised
# 15s → 60s → 180s (3 minutes): 15s cut off long commands mid-sentence; 60s
# was still tight for very long continuous speech.
_MAX_UTTERANCE_S = 180.0
_MIN_UTTERANCE_S = 0.3


def play_wake_chime() -> None:
    """Fire-and-forget notification chime for "wake word heard, now listening".
    Spawns `afplay` in the background and never waits on it, so it can't add
    latency to the listening flow; any failure (afplay missing, sound file
    missing, spawn error) is swallowed rather than raised, so a broken chime
    can never interrupt or crash the wake/listening loop."""
    try:
        subprocess.Popen(
            ["afplay", _WAKE_CHIME_PATH],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def _rms(block: np.ndarray) -> float:
    if block.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(block.astype(np.float64)))))


# Window and band mask depend only on the block size, so they're built once per
# size rather than per block (this runs ~33 times a second).
_SPECTRAL_CACHE: dict = {}


def _spectral_parts(size: int):
    parts = _SPECTRAL_CACHE.get(size)
    if parts is None:
        freqs = np.fft.rfftfreq(size, 1 / SAMPLE_RATE)
        low, high = _VOICE_BAND_HZ
        parts = (np.hanning(size), (freqs >= low) & (freqs <= high))
        _SPECTRAL_CACHE[size] = parts
    return parts


def _looks_like_speech(block: np.ndarray) -> bool:
    """Does this block look like a voice rather than room noise?

    Two cheap spectral measures on one FFT: how much of the energy falls in the
    speech band, and how flat the spectrum is (flat = noise-like, peaky =
    harmonic, i.e. a voice). Needed because energy alone cannot distinguish a
    loud fan from a loud voice.
    """
    if block.size < 32:
        return False
    window, band = _spectral_parts(block.size)
    spectrum = np.abs(np.fft.rfft(block.astype(np.float64) * window)) + 1e-9
    power = spectrum**2
    total = power.sum()
    if total <= 0:
        return False
    if power[band].sum() / total < _VOICE_BAND_MIN:
        return False
    flatness = float(np.exp(np.mean(np.log(spectrum))) / np.mean(spectrum))
    return flatness < _FLATNESS_MAX


class _Endpointer:
    """Decides, block by block, when the user has finished speaking.

    Kept separate from the microphone loop so the decision logic can be
    exercised against generated audio in tests, with no mic involved.
    """

    WAITING = "waiting"   # speech hasn't started; don't keep this block
    KEEP = "keep"         # recording
    STOP = "stop"         # utterance complete
    GAVE_UP = "gave_up"   # no speech ever arrived

    def __init__(self, block_ms: int = 30, speaker_level: float = 0.0):
        """`speaker_level` is how loud the user was a moment ago, if known.

        The wake detector measures exactly that while hearing "aanya", so
        seeding it here means the speaker gate works from the FIRST block
        instead of bootstrapping from whatever the room happened to be doing —
        which matters when the room contains other voices.
        """
        per_second = 1000 / block_ms
        self._silence_needed = int(_SILENCE_DURATION_S * per_second)
        self._composing_silence_needed = int(_SILENCE_DURATION_COMPOSING_S * per_second)
        self._composing_pause_blocks = int(_COMPOSING_PAUSE_S * per_second)
        self._composing = False
        self._start_limit = int(_START_TIMEOUT_S * per_second)
        self._min_blocks = int(_MIN_UTTERANCE_S * per_second)
        self._recent: deque = deque(maxlen=_NOISE_WINDOW_BLOCKS)
        self._started = False
        self._silence_run = 0
        self._seen = 0
        self._kept = 0
        self._seed_level = max(0.0, speaker_level)
        self._speech_levels: deque = deque(maxlen=_SPEECH_LEVEL_WINDOW)

    def _room_bar(self) -> float:
        """The bar from the room alone, ignoring who is speaking."""
        floor = 0.0
        if len(self._recent) >= _NOISE_MIN_BLOCKS:
            floor = float(np.percentile(self._recent, _NOISE_PERCENTILE))
        return max(_SILENCE_RMS_THRESHOLD, floor * _NOISE_MULTIPLIER)

    def speaker_level(self) -> float:
        """How loud this speaker actually is — a MEDIAN over recent speech, not
        a running peak, so one emphatic syllable cannot define them."""
        if len(self._speech_levels) >= _SPEECH_LEVEL_MIN:
            return float(np.percentile(self._speech_levels, _SPEECH_LEVEL_PERCENTILE))
        return 0.0

    def _audibility_ceiling(self) -> float:
        """The highest the bar may go and still leave this speaker audible.

        Returns 0.0 when nothing is known about the speaker yet, meaning no
        clamp is applied — with no evidence, the room bar is all there is.
        """
        ceiling = 0.0
        if self._seed_level > 0:
            ceiling = self._seed_level * _SEED_CEILING_RATIO
        level = self.speaker_level()
        if level > 0:
            ceiling = max(ceiling, level * _SPEAKER_CEILING_RATIO)
        return ceiling

    def threshold(self) -> float:
        """Current energy bar, adapted to the room and to the speaker."""
        bar = self._room_bar()
        if self._seed_level > 0:
            # Applies for the WHOLE utterance, not just until speech starts.
            # The wake word proves how loud the person addressing this mic is,
            # and that stays true — it is the only thing separating them from
            # other voices in the room, which the median below cannot do once
            # those voices are the only thing being heard. Kept lenient,
            # because it is a peak from a different utterance.
            bar = max(bar, self._seed_level * _SEED_DROP_RATIO)
        level = self.speaker_level()
        if level > 0:
            bar = max(bar, level * _SPEAKER_DROP_RATIO)
        # Every clause above is a floor combined with max(), so a loud room can
        # push the bar over the user's own voice and make them inaudible in
        # their own recording. Cap it at what they are known to reach.
        ceiling = self._audibility_ceiling()
        if ceiling > 0:
            bar = min(bar, ceiling)
        return bar

    def feed(self, block: np.ndarray, energy: float) -> str:
        self._seen += 1
        has_speech_shape = _looks_like_speech(block)
        if not has_speech_shape:
            # Only non-speech audio describes the ROOM. Feeding the speaker's
            # own voice into this estimate raises the bar above them.
            self._recent.append(energy)
        elif energy >= self._room_bar():
            # Someone is talking. Gate this on the ROOM bar only — never on the
            # speaker bar this very sample helps compute, which would be a
            # ratchet: the level could then only be reinforced by sounds that
            # already cleared it, so one loud syllable pinned the bar above the
            # speaker and silenced the rest of their sentence.
            self._speech_levels.append(energy)

        is_user = energy >= self.threshold() and has_speech_shape

        if not self._started:
            if is_user:
                self._started = True
                self._kept += 1
                return self.KEEP
            # Nothing but room noise so far. Give up rather than loop forever.
            return self.GAVE_UP if self._seen >= self._start_limit else self.WAITING

        self._kept += 1
        if is_user:
            # Resuming after a real pause means they were thinking, not
            # finished — from here on, wait longer before calling it over.
            if self._silence_run >= self._composing_pause_blocks:
                self._composing = True
            self._silence_run = 0
            return self.KEEP

        self._silence_run += 1
        needed = self._composing_silence_needed if self._composing else self._silence_needed
        if self._silence_run >= needed and self._kept >= self._min_blocks:
            return self.STOP
        return self.KEEP


def record_utterance(block_ms: int = 30, speaker_level: float = 0.0) -> bytes:
    """Record from the default mic until a pause in speech, return PCM16 mono bytes.

    Waits for speech to start, then keeps recording until the user stops
    talking for _SILENCE_DURATION_S, or the hard cap _MAX_UTTERANCE_S is hit,
    or the user signals they're done via `stop_requested`. "Stops talking" is
    decided by `_Endpointer`, which adapts to the room's noise rather than
    comparing against a fixed level — see the constants above. Returns raw
    PCM16 samples (no WAV header), or b"" if no speech ever arrived.

    `speaker_level` is how loud the user was measured to be a moment ago (the
    wake detector knows this); passing it lets other voices in the room be
    discounted from the very first block.

    Every block is passed through `aec.cancel_echo()` before anything else
    touches it, so whatever the Mac's own speakers are playing (a video, a
    call, anything) is cancelled out before it can reach endpointing or STT —
    see `aec.py`. That call is a no-op pass-through whenever AEC isn't
    available, so behavior is unchanged wherever it can't run.
    """
    block_size = int(SAMPLE_RATE * block_ms / 1000)
    max_blocks = int(_MAX_UTTERANCE_S * 1000 / block_ms)

    # Already muted / in keyboard mode before we start — do not open the mic.
    if muted.is_set() or keyboard_input.is_set():
        return b""

    endpointer = _Endpointer(block_ms, speaker_level=speaker_level)
    frames: list[np.ndarray] = []

    # Clear first: a keypress left over from a previous utterance must not
    # instantly end this one.
    stop_requested.clear()
    aec.begin_capture()
    capture_active.set()  # tell the announcer not to speak over the user
    try:
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype=_DTYPE,
            blocksize=block_size,
        ) as stream:
            while len(frames) < max_blocks:
                # Mute or keyboard-input mid-capture: drop everything. The
                # outer voice loop parks at the matching choke point —
                # returning any partial audio here would still get
                # transcribed/processed.
                if muted.is_set() or keyboard_input.is_set():
                    return b""
                # An explicit "done" ends the capture immediately, with no
                # silence wait and no minimum-length check — the user said
                # stop, so whatever has been captured is the command.
                if stop_requested.is_set():
                    break
                block, _overflow = stream.read(block_size)
                block = block.reshape(-1)
                block = aec.cancel_echo(block)
                energy = _rms(block)
                # Feed the live waveform. This RMS is already computed for
                # endpointing, so one bar of the visualiser costs nothing
                # extra — and with nothing subscribed this is a list check.
                if events.has_subscribers():
                    events.publish("level", rms=energy)

                decision = endpointer.feed(block, energy)
                if decision is _Endpointer.WAITING:
                    continue
                if decision is _Endpointer.GAVE_UP:
                    return b""
                frames.append(block)
                if decision is _Endpointer.STOP:
                    break
    finally:
        capture_active.clear()
        stop_requested.clear()

    if muted.is_set() or keyboard_input.is_set() or not frames:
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
