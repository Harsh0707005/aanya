import difflib
import sys
from pathlib import Path

from .audio import SAMPLE_RATE, record_utterance, speaking
from .stt import transcribe_pcm16

_MODELS_DIR = Path(__file__).parent / "models"
_KEYWORD_PATH = _MODELS_DIR / "aanya.ppn"
_OWW_MODEL_PATH = _MODELS_DIR / "aanya.onnx"
_WAKE_WORD = "aanya"
_WAKE_WORD_VARIANTS = ("aanya", "anya", "ania", "onya", "arnia", "anaya")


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

    def _wait_for_wake_word(self) -> None:
        import sounddevice as sd

        with sd.InputStream(
            samplerate=self._porcupine.sample_rate,
            channels=1,
            dtype="int16",
            blocksize=self._porcupine.frame_length,
        ) as stream:
            while True:
                block, _overflow = stream.read(self._porcupine.frame_length)
                if self._porcupine.process(block.reshape(-1)) >= 0:
                    return

    def listen_for_command(self) -> str:
        self._wait_for_wake_word()
        return transcribe_pcm16(record_utterance())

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

        embedding = self._features.embed_clips(np.stack([window]), batch_size=1).astype("float32")
        return float(self._session.run(None, {self._input_name: embedding})[0].flatten()[0])

    def _wait_for_wake_word(self) -> bytes:
        """Blocks until the wake word fires; returns the trailing
        `_LEAD_IN_SECONDS` of the rolling buffer at that moment, as raw
        PCM16 bytes — this is the part that would otherwise be silently
        lost."""
        import numpy as np
        import sounddevice as sd

        buffer = np.zeros(self._WINDOW_SAMPLES, dtype=np.int16)
        lead_in_samples = int(self._LEAD_IN_SECONDS * SAMPLE_RATE)
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=self._STEP_SAMPLES,
        ) as stream:
            while True:
                block, _overflow = stream.read(self._STEP_SAMPLES)
                block = block.reshape(-1)
                # While aanya is speaking, drain the mic but keep the buffer
                # clean and don't score — so aanya's own voice (a reply or a
                # task announcement) can never trigger the wake word or get
                # captured as a command.
                if speaking.is_set():
                    buffer[:] = 0
                    continue
                buffer = np.concatenate([buffer[len(block):], block])
                if self._score(buffer) >= self._THRESHOLD:
                    return buffer[-lead_in_samples:].tobytes()

    def listen_for_command(self) -> str:
        lead_in = self._wait_for_wake_word()
        rest = record_utterance()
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
    needs nothing installed or trained beyond what's already required."""

    def listen_for_command(self) -> str:
        while True:
            pcm = record_utterance()
            if not pcm:
                continue
            command = _strip_wake_word(transcribe_pcm16(pcm))
            if command is None:
                continue
            if command:
                return command
            # Wake word was said alone ("aanya," <pause>) — record the follow-up.
            return transcribe_pcm16(record_utterance())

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
