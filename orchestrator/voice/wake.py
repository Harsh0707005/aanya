import difflib
import sys
import threading
from pathlib import Path

from .. import busy_marker
from . import aec
from .audio import SAMPLE_RATE, _rms, keyboard_input, muted, record_utterance, speaking
from .stt import transcribe_pcm16

_MODELS_DIR = Path(__file__).parent / "models"
_KEYWORD_PATH = _MODELS_DIR / "aanya.ppn"
_OWW_MODEL_PATH = _MODELS_DIR / "aanya.onnx"
_WAKE_WORD = "aanya"
_WAKE_WORD_VARIANTS = ("aanya", "anya", "ania", "onya", "arnia", "anaya")


class _NoThreadPool:
    """Drop-in stand-in for multiprocessing.pool.ThreadPool's .map()/.close()
    interface, swapped in ONLY around embed_clips() in OpenWakeWordDetector._score
    below — never globally, and never for wakeword_training/train.py's own bulk
    embed_clips() calls (a separate process, where a real multi-core pool DOES
    help).

    Real leak, measured directly: openwakeword's AudioFeatures internals
    unconditionally construct a real ThreadPool(processes=ncpu) on every call
    whenever running on CPU — even at ncpu=1 (our default), even for our
    single-clip (batch_size=1) calls, where a "pool" never has more than one
    item to map and gives zero parallelism benefit. Every multiprocessing Pool
    (ThreadPool included — it's thread-based, but still built on
    multiprocessing.pool.Pool) allocates a real multiprocessing.SimpleQueue
    internally, which registers POSIX semaphores with the resource tracker:
    confirmed by counting resource_tracker.register() calls directly — 4
    semaphores registered per embed_clips() call, zero with this patch in
    place. Our live scoring loop calls embed_clips() every ~0.25s for as long
    as aanya-voice runs, so this created thousands of real ThreadPools per
    session for no benefit — and if the process was killed mid-cycle (e.g. by
    the auto-reloader), whichever ones were in flight at that instant were
    never unregistered, surfacing as "resource_tracker: N leaked semaphore
    objects" at the next process's startup."""

    def __init__(self, processes=None) -> None:
        pass

    def map(self, func, iterable, chunksize=None):
        return list(map(func, iterable))

    def close(self) -> None:
        pass


# Guards the temporary module-level monkeypatch in _score() below — in
# practice the main detection loop and the barge-in monitor never score the
# same detector concurrently (barge-in only runs while aanya is speaking,
# which is exactly when the main loop is blocked elsewhere), but this makes
# that a guarantee rather than an assumption.
_pool_patch_lock = threading.Lock()


def _ensure_porcupine_keyword(access_key: str) -> str:
    """Train (once, cached on disk) and return the path to the custom "aanya"
    keyword file. Uses pvporcupine's server-side phrase-to-keyword training —
    needs network + a valid AccessKey, but only on first run."""
    import pvporcupine

    if not _KEYWORD_PATH.exists():
        _MODELS_DIR.mkdir(parents=True, exist_ok=True)
        pvporcupine.train_wake_word_from_phrase(
            access_key=access_key,
            output_path=str(_KEYWORD_PATH),
            language="en",
            phrase=_WAKE_WORD,
        )
    return str(_KEYWORD_PATH)


class PorcupineWakeDetector:
    """Dedicated, low-CPU on-device wake-word engine (Picovoice Porcupine).
    Listens continuously for just the wake word (~no cost, no network once
    the keyword file is trained), then records+transcribes only the command
    that follows. Needs a free Picovoice account for an AccessKey."""

    def __init__(self, access_key: str) -> None:
        import pvporcupine

        keyword_path = _ensure_porcupine_keyword(access_key)
        self._porcupine = pvporcupine.create(access_key=access_key, keyword_paths=[keyword_path])

    def _wait_for_wake_word(self) -> bool:
        """Block until the wake word fires. Returns False if muted mid-wait."""
        import sounddevice as sd

        # AEC's tap + Speex filter are hardwired to audio.SAMPLE_RATE
        # (16 kHz). Porcupine is too in practice, but if a build ever
        # diverged, cancelling at the wrong rate would corrupt the frame —
        # skip AEC rather than damage detection.
        use_aec = self._porcupine.sample_rate == SAMPLE_RATE
        if use_aec:
            aec.begin_capture()
        with sd.InputStream(
            samplerate=self._porcupine.sample_rate,
            channels=1,
            dtype="int16",
            blocksize=self._porcupine.frame_length,
        ) as stream:
            while True:
                # Mute mid-listen must abort back to the loop choke point —
                # otherwise the HUD looks muted while we keep detecting.
                if muted.is_set() or keyboard_input.is_set():
                    return False
                block, _overflow = stream.read(self._porcupine.frame_length)
                block = block.reshape(-1)
                if use_aec:
                    block = aec.cancel_echo(block)
                if self._porcupine.process(block) >= 0:
                    return True

    def listen_for_command(self) -> str:
        if muted.is_set() or keyboard_input.is_set() or not self._wait_for_wake_word():
            return ""
        if muted.is_set() or keyboard_input.is_set():
            return ""
        # Busy only from HERE — the wake word is already confirmed, so this is
        # genuinely capturing something addressed to aanya. The wait above is
        # the idle state a reload is supposed to be free to happen during.
        with busy_marker.busy():
            pcm = record_utterance()
            if muted.is_set() or keyboard_input.is_set() or not pcm:
                return ""
            return transcribe_pcm16(pcm)

    def close(self) -> None:
        self._porcupine.delete()


class OpenWakeWordDetector:
    """Fully local, zero-account wake-word engine using a model trained on
    your own recorded samples of "aanya" (see voice/wakeword_training/).
    Zero network calls and zero per-utterance cost once trained — unlike
    Vosk's general dictation model, this is trained specifically on the
    target word's actual audio, not constrained to a fixed pronunciation
    dictionary, so it can represent an invented word correctly.

    Deliberately does NOT use openwakeword.Model's own streaming inference
    path. That path computes audio features incrementally (a different code
    path than the batch AudioFeatures.embed_clips() our training script
    uses — openwakeword's own source notes "slight numerical issues"
    between the two) and was confirmed, by direct testing, to make the
    trained model fire on nearly everything indiscriminately even though
    the exact same model scored correctly (0.97 positive vs 0.006 negative)
    when evaluated with the same batch feature computation used in
    training. So here we maintain our own rolling audio buffer and score it
    with plain onnxruntime + AudioFeatures.embed_clips() directly — the same
    computation training used, guaranteeing consistency, at the cost of
    slightly higher latency/CPU than true incremental streaming (rescoring
    a 3-second window from scratch each step instead of updating
    incrementally)."""

    _WINDOW_SECONDS = 3.0
    _WINDOW_SAMPLES = int(_WINDOW_SECONDS * SAMPLE_RATE)
    _STEP_SECONDS = 0.25
    _STEP_SAMPLES = int(_STEP_SECONDS * SAMPLE_RATE)
    # Raised 0.5 -> 0.8 to cut ambient false-triggers. At 0.5 the detector was
    # firing on background speech/TV/other people, and aanya then captured and
    # acted on whatever was said in the room (e.g. it gave 911 instructions to a
    # random overheard phrase). A higher bar means you may occasionally need to
    # say "aanya" a touch more clearly, but it stops responding to noise.
    _THRESHOLD = 0.8

    # --- false-trigger guards -------------------------------------------
    # A single 0.25s frame above threshold used to be enough to fire, so one
    # momentary spike from a TV or passing conversation triggered a capture.
    # A real wake word instead produces a short RUN of high frames, so requiring
    # a sustained run rejects impulsive spikes at the cost of ~0.25s latency.
    #
    # The numbers come from measuring a real detection rather than taste. The
    # model is trained with the word at the END of its window, so the score
    # DECAYS as the word slides backwards — a genuine "aanya" measured:
    #     0.975, 0.948, 0.516, then back to noise
    # so requiring 3 consecutive frames ABOVE 0.8 would miss every wake word.
    # Instead: a run of frames above a lower sustain level, at least one of
    # which crosses the real threshold.
    _SUSTAIN_THRESHOLD = 0.4
    _CONSECUTIVE_HITS = 2

    # The model scores on shape, not loudness — a quiet, distant utterance still
    # scored 0.975 in testing. Loudness is therefore independent evidence about
    # whether someone was actually addressing this machine. Measured peak
    # loudness over 0.2s chunks of the window:
    #     normal speaking voice   2672 - 3407
    #     same words at 10% (far)          267
    #     ambient room noise                ~20
    # 500 sits well clear of ambient and of a distant TV, while leaving a
    # soft-but-deliberate "aanya" (roughly a fifth of normal volume) accepted.
    _MIN_PEAK_RMS = 500.0
    _ENERGY_CHUNK_SECONDS = 0.2

    # How loud the user was on the most recent wake word, handed to endpointing
    # so other voices in the room are discounted from the first block. 0 until
    # a wake word has actually fired, which simply means "no reference yet".
    last_wake_peak = 0.0

    # Detection fires ~0.7-1.2s after the word ends (the model needs it
    # positioned near the end of its training window) — so by the time it
    # fires, the buffer's tail already contains part of whatever the user
    # said right after "aanya". Carrying this forward instead of discarding
    # it is what actually fixes commands getting cut off at the start.
    _LEAD_IN_SECONDS = 2.0

    def __init__(self, model_path: str) -> None:
        import onnxruntime as ort
        import openwakeword.utils

        self._features = openwakeword.utils.AudioFeatures()
        self._session = ort.InferenceSession(model_path)
        self._input_name = self._session.get_inputs()[0].name

    def _score(self, window) -> float:
        import numpy as np
        import openwakeword.utils as oww_utils

        # See _NoThreadPool's docstring: avoids a real ThreadPool (and the
        # POSIX semaphores it registers) on every single-clip scoring call.
        with _pool_patch_lock:
            real_pool = oww_utils.ThreadPool
            oww_utils.ThreadPool = _NoThreadPool
            try:
                embedding = self._features.embed_clips(
                    np.stack([window]), batch_size=1
                ).astype("float32")
            finally:
                oww_utils.ThreadPool = real_pool
        return float(self._session.run(None, {self._input_name: embedding})[0].flatten()[0])

    def scorer(self, min_peak: float | None = None) -> "WakeScorer":
        """A frame-by-frame wake detector for a caller that owns its own mic
        stream (barge-in does). Shares this detector's model and its tuned
        run/threshold/energy rules, so the two can never drift apart.

        `min_peak` overrides the loudness bar — barge-in raises it to sit above
        aanya's own voice coming back through the mic."""
        return WakeScorer(self, min_peak)

    def _wait_for_wake_word(self) -> bytes | None:
        """Blocks until the wake word fires; returns the trailing
        `_LEAD_IN_SECONDS` of the rolling buffer at that moment, as raw
        PCM16 bytes — this is the part that would otherwise be silently
        lost. Returns None if muted mid-wait (abort to the loop choke point).
        """
        import numpy as np
        import sounddevice as sd

        buffer = np.zeros(self._WINDOW_SAMPLES, dtype=np.int16)
        lead_in_samples = int(self._LEAD_IN_SECONDS * SAMPLE_RATE)
        run = 0          # consecutive frames above the sustain level
        run_best = 0.0   # best score within the current run
        aec.begin_capture()
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=self._STEP_SAMPLES,
        ) as stream:
            while True:
                if muted.is_set() or keyboard_input.is_set():
                    return None
                block, _overflow = stream.read(self._STEP_SAMPLES)
                block = block.reshape(-1)
                # While aanya is speaking, drain the mic but keep the buffer
                # clean and don't score — so aanya's own voice (a reply or a
                # task announcement) can never trigger the wake word or get
                # captured as a command. Still run cancel_echo so the
                # system-audio tap keeps pace with TTS playback; otherwise
                # the tap's ring buffer fills with her own speech and the
                # first blocks after she stops get cancelled against a
                # stale far-end reference. (Barge-in uses its OWN mic
                # stream without AEC — it must hear her echo to calibrate
                # the level gate — so this does not affect interruption.)
                if speaking.is_set():
                    aec.cancel_echo(block)
                    buffer[:] = 0
                    run, run_best = 0, 0.0
                    continue
                block = aec.cancel_echo(block)
                buffer = np.concatenate([buffer[len(block):], block])

                score = self._score(buffer)
                if score < self._SUSTAIN_THRESHOLD:
                    run, run_best = 0, 0.0
                    continue
                run += 1
                run_best = max(run_best, score)
                if run < self._CONSECUTIVE_HITS or run_best < self._THRESHOLD:
                    continue

                # Sounded right — but was anyone actually close enough to be
                # talking TO this machine? Rejecting here (rather than
                # capturing and sorting it out later) is what stops a distant
                # TV from starting a whole command cycle.
                peak = self._peak_energy(buffer)
                if peak < self._MIN_PEAK_RMS:
                    print(
                        f"[voice] ignored wake word: too faint to be aimed at me "
                        f"(peak {peak:.0f} < {self._MIN_PEAK_RMS:.0f})",
                        file=sys.stderr, flush=True,
                    )
                    run, run_best = 0, 0.0
                    continue
                # Remember how loud they were. Endpointing uses it to discount
                # other voices in the room, which are quieter at this mic than
                # whoever just spoke into it.
                self.last_wake_peak = peak
                return buffer[-lead_in_samples:].tobytes()

    def _peak_energy(self, window) -> float:
        """Loudest 0.2s chunk in the window.

        Peak rather than average: the wake word is a fraction of a second
        inside a 3-second buffer, so averaging would dilute it into the
        surrounding silence. It also can't use only the RECENT audio — by the
        time the model fires, the word has already slid back and the tail of
        the buffer is often silence (measured: 0 RMS in the last second at the
        exact frame that scored 0.975)."""
        chunk = int(self._ENERGY_CHUNK_SECONDS * SAMPLE_RATE)
        if chunk <= 0 or len(window) < chunk:
            return _rms(window)
        return max(_rms(window[i:i + chunk]) for i in range(0, len(window) - chunk, chunk))

    def listen_for_command(self) -> str:
        if muted.is_set() or keyboard_input.is_set():
            return ""
        lead_in = self._wait_for_wake_word()
        # None = muted mid-wait; abort without capturing or transcribing.
        if lead_in is None or muted.is_set() or keyboard_input.is_set():
            return ""
        # Same reasoning as PorcupineWakeDetector: busy only starts once the
        # wake word itself has already fired, not during the idle scan above.
        with busy_marker.busy():
            rest = record_utterance(speaker_level=self.last_wake_peak)
            if muted.is_set() or keyboard_input.is_set():
                return ""
            transcript = transcribe_pcm16(lead_in + rest)
        # The lead-in usually still contains a trailing fragment of "aanya"
        # itself (e.g. Whisper hearing it as "Anya") — strip it if present,
        # same cleanup FallbackWakeDetector does for its own transcripts.
        stripped = _strip_wake_word(transcript)
        return stripped if stripped is not None else transcript

    def close(self) -> None:
        pass


def _fuzzy_word_match(word: str) -> bool:
    return word in _WAKE_WORD_VARIANTS or difflib.SequenceMatcher(None, word, _WAKE_WORD).ratio() >= 0.7


def _strip_wake_word(transcript: str) -> str | None:
    """If `transcript` opens with something close to the wake word, return
    the remainder (the command, possibly empty). Otherwise return None."""
    text = transcript.strip()
    if not text:
        return None

    lowered = text.lower()
    parts = lowered.split(None, 1)
    head = parts[0].strip(",.!?") if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if _fuzzy_word_match(head):
        return rest
    if lowered.strip(",.!? ") in _WAKE_WORD_VARIANTS:
        return ""
    return None


class FallbackWakeDetector:
    """Zero-setup, last-resort fallback: no local wake-word model at all.
    Records each utterance near the mic and transcribes it via Whisper,
    checking whether it opens with the wake word. Costs one Whisper API call
    per utterance (including ones that aren't for aanya at all) — noticeably
    higher latency/cost per idle utterance than the other detectors, but
    needs nothing installed or trained beyond what's already required.

    Known gap in the busy signal: the very first recording of each loop
    iteration (below) can't be marked busy — at the time it's captured we
    don't yet know whether it's the wake word, ordinary room noise, or a
    single "aanya, do X" utterance that turns out to BE the whole command.
    Marking every one of these busy would make this detector look permanently
    busy while idle (defeating the point of deferring reloads at all), so
    only the confirmed post-wake-word follow-up capture below is protected.
    A one-shot "aanya, do X" said in a single breath is therefore not covered
    — a rare, accepted gap, same tradeoff already documented elsewhere in
    this detector (higher latency/cost per idle utterance)."""

    def listen_for_command(self) -> str:
        while True:
            # Mute mid-listen aborts to the outer loop choke point — same as
            # the dedicated wake detectors. Without this, Fallback keeps
            # recording+transcribing every utterance while the HUD shows muted.
            if muted.is_set() or keyboard_input.is_set():
                return ""
            pcm = record_utterance()
            if muted.is_set() or keyboard_input.is_set():
                return ""
            if not pcm:
                continue
            command = _strip_wake_word(transcribe_pcm16(pcm))
            if command is None:
                continue
            if command:
                return command
            # Wake word was said alone ("aanya," <pause>) — record the follow-up.
            # Seed it with how loud they just said "aanya", so other voices in
            # the room are discounted while waiting for the actual command.
            # Wake word is confirmed by this point, so this capture IS busy.
            import numpy as np

            said_at = _rms(np.frombuffer(pcm, dtype=np.int16))
            with busy_marker.busy():
                rest = record_utterance(speaker_level=said_at)
            if muted.is_set() or keyboard_input.is_set():
                return ""
            return transcribe_pcm16(rest)

    def close(self) -> None:
        pass


def create_detector(access_key: str | None):
    if access_key:
        try:
            return PorcupineWakeDetector(access_key)
        except Exception as exc:
            print(
                f"[voice] warning: Porcupine unavailable ({exc}); trying local options instead",
                file=sys.stderr,
            )

    if _OWW_MODEL_PATH.exists():
        try:
            return OpenWakeWordDetector(str(_OWW_MODEL_PATH))
        except Exception as exc:
            print(
                f"[voice] warning: custom wake-word model unavailable ({exc}); "
                "falling back to Whisper-based wake detection",
                file=sys.stderr,
            )

    return FallbackWakeDetector()


class WakeScorer:
    """Feeds audio blocks in, reports when the wake word fires.

    Pulled out of OpenWakeWordDetector._wait_for_wake_word so barge-in can
    apply the SAME sustained-run rule (a run above the sustain level with at
    least one frame past the real threshold — a genuine "aanya" decays as it
    slides back through the window, measured 0.975 / 0.948 / 0.516, so
    requiring consecutive frames all above 0.8 would miss every one) without
    copying it. The only thing barge-in changes is the loudness bar.
    """

    def __init__(self, detector: "OpenWakeWordDetector", min_peak: float | None = None) -> None:
        import numpy as np

        self._d = detector
        self._np = np
        self.min_peak = detector._MIN_PEAK_RMS if min_peak is None else min_peak
        self.buffer = np.zeros(detector._WINDOW_SAMPLES, dtype=np.int16)
        self._run = 0
        self._run_best = 0.0
        self.last_peak = 0.0

    @property
    def step_samples(self) -> int:
        return self._d._STEP_SAMPLES

    def reset(self) -> None:
        self.buffer[:] = 0
        self._run = 0
        self._run_best = 0.0

    def feed(self, block) -> bool:
        """True when the wake word has just fired for this block."""
        self.buffer = self._np.concatenate([self.buffer[len(block):], block])
        score = self._d._score(self.buffer)
        if score < self._d._SUSTAIN_THRESHOLD:
            self._run, self._run_best = 0, 0.0
            return False
        self._run += 1
        self._run_best = max(self._run_best, score)
        if self._run < self._d._CONSECUTIVE_HITS or self._run_best < self._d._THRESHOLD:
            return False
        peak = self._d._peak_energy(self.buffer)
        self.last_peak = peak
        if peak < self.min_peak:
            self._run, self._run_best = 0, 0.0
            return False
        self._run, self._run_best = 0, 0.0
        return True

    def lead_in(self, seconds: float) -> bytes:
        return self.buffer[-int(seconds * SAMPLE_RATE):].tobytes()
