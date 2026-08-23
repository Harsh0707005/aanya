"""Talking over aanya while she is speaking (barge-in).

Until now the mic was deliberately DEAF while aanya spoke — `wake.py` zeroes
its rolling buffer whenever `audio.speaking` is set — because there is no
acoustic echo cancellation anywhere in this pipeline and she would otherwise
hear herself and act on it. That made her uninterruptible: once she started a
long answer you had to wait it out.

The obvious design — listen for the wake word during playback — was MEASURED
and rejected. Her own TTS voice, scored through her own custom model:

    "aanya" alone .......................... 0.006   (no trigger)
    "Hi, I'm aanya. Aanya is ready ..." ..... 0.975   (FIRES)
    a typical reply ......................... 0.007
    a typical announcement .................. 0.030

So she reliably self-triggers whenever she says her own name inside a
sentence, which she does. The spectral gate is no help either — her TTS reads
as speech-shaped, because it IS speech.

So the wake word alone cannot be the trigger. But NOR can loudness alone:
without requiring the wake word, ordinary conversation in the room — you
talking to someone else while she happens to be speaking — would cut her off.
Interrupting has to be deliberate, exactly like waking her in the first place.

Both signals are therefore required, and each covers the other's blind spot:

  * the WAKE WORD makes it deliberate, so speech not addressed to her is
    ignored — this is the trigger;
  * LEVEL rejects her own voice, which is the only reason the wake word alone
    is unsafe. You are near-field; she arrives at the mic only after speaker
    -> room -> mic. Rather than assume a fixed number, the monitor CALIBRATES
    against her own playback: while she talks, whatever the mic hears is by
    definition mostly her, so that becomes the reference, and the bar sits a
    multiple above it. Same self-calibrating approach as the adaptive noise
    floor in `audio.py` — and the same trap avoided: the reference is only fed
    blocks that did NOT clear the bar, or the user's own voice would raise it
    above themselves (exactly the ratchet bug that made endpointing cut people
    off mid-sentence).

The wake-word scoring itself is NOT reimplemented here — `wake.WakeScorer`
carries the tuned sustained-run rule, so the interrupt detector and the idle
detector cannot drift apart.

Two backstops sit behind the level gate, because it can only ever be a
heuristic without real AEC:

  * `is_stop_phrase` — an interruption that is just "stop" / "okay" / "that's
    enough" means stop talking, not run a command.
  * `sounds_like_echo` — after transcription, compare what was heard against
    the text she was speaking at the time. We KNOW what she was saying, so if
    the transcript is largely a fragment of it, this was her own voice leaking
    in. That turns a false trigger from "acted on garbage" into "stopped
    talking a bit early", which is a far cheaper failure.
"""

import difflib
import re
import sys
import threading

from .audio import SAMPLE_RATE, _rms

# --- tuning ------------------------------------------------------------
# How much louder than the measured echo a wake word must be to count as YOU.
# A RATIO, not a level, so it is independent of speaker volume — the point of
# calibrating against her own playback rather than hardcoding a number.
# Verified against real audio at echo levels 200-2500: a genuine wake word
# always fires, while loud unrelated conversation and a distant "aanya" never
# do.
_MARGIN = 1.5

# An absolute floor as well, so that a very quiet clip (which calibrates to a
# very low reference) cannot make the bar so low that room noise clears it.
# `wake.py` measured a normal speaking voice at 2672-3407 and ambient at ~20;
# 700 sits well above ambient and below a deliberate interruption.
_MIN_ABS_RMS = 700.0

# Blocks used to bootstrap the echo reference before any trigger is allowed.
# The wake detector steps every 0.25s, so this is ~1.5s of her voice — long
# enough to measure, and an interruption inside it is the only thing missed.
_CALIBRATION_BLOCKS = 6

# Kept so the START of the interruption isn't lost — detection needs ~120ms of
# audio, by which time the first word is already spoken. Same reasoning as the
# wake detector's own lead-in, and it has to be the SAME VALUE (2.0s), not just
# similar reasoning: this shares wake.WakeScorer with the idle detector, so
# firing happens at the identical latency (0.7-1.2s after the word ends). A
# first cut used 1.5s here without checking that against wake.py's own 2.0 --
# measured against real audio, 1.5s reliably CLIPPED the wake word itself out
# of the buffer (its own comment already said the word is ~0.5-0.8s long, which
# alone eats most of a 1.5s budget once the 0.7-1.2s post-word latency is
# subtracted) -- so the follow-up command ("did any celebrity have it?")
# transcribed fine on its own, but with no wake word left to find, the whole
# interruption was misread as "stopped talking" and silently discarded. See
# `_collect_interruption`'s fallback for the second half of this fix.
_LEAD_IN_SECONDS = 2.0

# Just make her stop; don't treat these as a command to act on.
_STOP_PHRASES = {
    "stop", "stop stop", "okay", "ok", "okay okay", "ok ok", "alright",
    "thanks", "thank you", "thats enough", "enough", "quiet", "be quiet",
    "shut up", "shush", "wait", "hold on", "nevermind", "never mind",
    "got it", "okay got it", "okay thanks", "ok thanks", "yeah okay",
    "stop talking", "okay stop", "aanya stop", "stop it", "cancel",
}

_ECHO_SIMILARITY = 0.62

# Spelling variants of the wake word as they might appear in her OWN replies.
_SELF_NAME_RE = re.compile(r"\b(a+n+ya|aanya|anya|ananya)\b", re.IGNORECASE)


def can_interrupt(spoken_text: str) -> bool:
    """Whether this particular clip may be interrupted at all.

    We know something the microphone doesn't: THE TEXT SHE IS SPEAKING. She can
    only produce a wake-word hit if her own script says her name — measured, a
    typical reply scores 0.007 and a typical announcement 0.030, nowhere near
    firing. So for the overwhelming majority of clips the level gate only has to
    keep out the ROOM, which it does cleanly at every volume tested.

    For the rare clip where she DOES say "aanya", it was tried and abandoned:
    she says her own name at ordinary volume inside her own speech, so there is
    no level separation to find, and every threshold that reliably kept her out
    also kept the user out. Rather than ship a constant that works in a test and
    fails in a room, such a clip is simply not interruptible — she can never cut
    herself off BY CONSTRUCTION rather than by a tuned number. The cost is that
    a reply which happens to say her name has to be waited out.

    (Measured, for anyone tempted to reintroduce a threshold: her ratio at the
    firing frame overlaps the user's once her playback is loud. An earlier
    measurement suggesting a clean 1.23-vs-1.67 split was WRONG — it scored with
    the gate off, so it fired at a different frame than the gated loop does.)
    """
    return not _SELF_NAME_RE.search(spoken_text or "")


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()


def is_stop_phrase(text: str) -> bool:
    """"Stop" / "okay, thanks" — an instruction to stop speaking, not a task."""
    norm = _normalize(text)
    if not norm:
        return True  # heard something, transcribed to nothing: just stop
    if norm in _STOP_PHRASES:
        return True
    # Tolerate a leading wake word ("aanya, okay") and trailing filler.
    words = norm.split()
    if words and words[0] in ("aanya", "anya", "ananya", "aniya"):
        rest = " ".join(words[1:])
        if not rest or rest in _STOP_PHRASES:
            return True
    return False


def sounds_like_echo(transcript: str, spoken: str) -> bool:
    """Was this her own voice coming back through the mic?

    We know exactly what she was saying, so a transcript that is substantially
    a piece of it is echo rather than a new instruction. Checked against the
    best-matching run of the spoken text, not the whole thing, because the mic
    only catches whatever fragment was playing at that moment.
    """
    heard, said = _normalize(transcript), _normalize(spoken)
    if not heard or not said or len(heard.split()) < 2:
        return False
    if heard in said:
        return True
    heard_words, said_words = heard.split(), said.split()
    span = len(heard_words)
    # Slide a same-length window over what she said and take the best match.
    best = 0.0
    for i in range(max(1, len(said_words) - span + 1)):
        window = " ".join(said_words[i:i + span])
        best = max(best, difflib.SequenceMatcher(None, heard, window).ratio())
    return best >= _ECHO_SIMILARITY


class BargeInMonitor:
    """Watches the mic while aanya speaks and cuts her off when talked over.

    Runs on its own thread with its own input stream (verified two concurrent
    streams are fine on this machine), so it works both for a foreground reply
    — where the main loop is blocked inside speak() — and for a background-task
    announcement, where the wake detector already holds a stream of its own.
    """

    def __init__(self, spoken_text: str = "", detector=None) -> None:
        self.spoken_text = spoken_text
        self.detector = detector
        self.triggered = threading.Event()
        self.lead_in = b""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def _watch(self) -> None:
        # Master toggle — single choke point before any interrupt work.
        # Default off; any error reading the flag also means do not interrupt.
        try:
            from .audio import is_barge_in_enabled
            if not is_barge_in_enabled():
                return
        except Exception:
            return

        # Only the locally-trained model can score frames cheaply enough to run
        # continuously. Without it (Porcupine / the Whisper fallback), speaking
        # simply stays uninterruptible rather than guessing.
        scorer_factory = getattr(self.detector, "scorer", None)
        if scorer_factory is None:
            return
        if not can_interrupt(self.spoken_text):
            return  # she is saying her own name; she must not hear herself
        try:
            import numpy as np
            import sounddevice as sd
        except Exception:
            return

        from . import tts

        scorer = scorer_factory(min_peak=float("inf"))  # nothing passes until calibrated
        step = scorer.step_samples
        echo_levels: list[float] = []
        try:
            with sd.InputStream(samplerate=SAMPLE_RATE, channels=1,
                                dtype="int16", blocksize=step) as stream:
                while not self._stop.is_set():
                    # Mute / keyboard mode means do not listen — including
                    # over TTS (same abort shape as wake detectors).
                    from .audio import keyboard_input, muted
                    if muted.is_set() or keyboard_input.is_set():
                        return
                    data, _overflow = stream.read(step)
                    data = data.reshape(-1)
                    energy = _rms(data)

                    if len(echo_levels) < _CALIBRATION_BLOCKS:
                        # Still learning how loud she is here. Keep the window
                        # fed so a wake word spoken during calibration is still
                        # in the buffer, but don't let anything fire yet.
                        echo_levels.append(energy)
                        scorer.feed(data)
                        continue

                    ref = float(np.percentile(echo_levels[-200:], 75))
                    scorer.min_peak = max(ref * _MARGIN, _MIN_ABS_RMS)

                    if scorer.feed(data):
                        self.lead_in = scorer.lead_in(_LEAD_IN_SECONDS)
                        self.triggered.set()
                        tts.stop_playback()
                        print(
                            f"[voice] barge-in: heard the wake word over myself "
                            f"(peak {scorer.last_peak:.0f} vs my echo ~{ref:.0f})",
                            file=sys.stderr, flush=True,
                        )
                        return

                    # Only blocks that did NOT clear the bar update the
                    # reference — otherwise the user's own voice raises it above
                    # themselves and the trigger can never fire again.
                    if energy < scorer.min_peak:
                        echo_levels.append(energy)
        except Exception as exc:  # a mic problem must never break speaking
            print(f"[voice] barge-in monitor unavailable: {exc}",
                  file=sys.stderr, flush=True)
