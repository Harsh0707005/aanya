import difflib
import sys
from pathlib import Path

from .audio import record_utterance
from .stt import transcribe_pcm16

_MODELS_DIR = Path(__file__).parent / "models"
_KEYWORD_PATH = _MODELS_DIR / "aanya.ppn"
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
    that follows."""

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

    if head in _WAKE_WORD_VARIANTS or difflib.SequenceMatcher(None, head, _WAKE_WORD).ratio() >= 0.7:
        return rest
    if lowered.strip(",.!? ") in _WAKE_WORD_VARIANTS:
        return ""
    return None


class FallbackWakeDetector:
    """Zero-setup fallback: no dedicated wake-word engine. Records each
    utterance near the mic and transcribes it via Whisper, checking whether
    it opens with the wake word. Costs one Whisper call per utterance
    (including ones that aren't for aanya at all) — noticeably higher
    latency/cost per idle utterance than Porcupine, but works immediately
    with no external account."""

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
                f"[voice] warning: Porcupine unavailable ({exc}); "
                "falling back to Whisper-based wake detection",
                file=sys.stderr,
            )
    return FallbackWakeDetector()
