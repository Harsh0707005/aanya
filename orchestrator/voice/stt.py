import os
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from openai import OpenAI

from . import vocabulary
from .audio import SAMPLE_RATE, pcm16_to_wav_bytes

_MODEL = "whisper-1"
_client: OpenAI | None = None

# Whisper reliably *invents* text from silence/room noise — the well-known
# artifacts are "you", ". .", "Thank you for watching.", "Please subscribe to my
# channel" (in assorted languages), etc. Without a guard those hallucinations
# reach the manager as genuine spoken commands: one was acted on in real use and
# re-dispatched a background task that was already running.
#
# Rather than blocklist phrases (endless, and language-specific), use Whisper's
# OWN per-segment `no_speech_prob` from verbose_json — the model's judgement that
# the audio contains no speech at all. Measured on this setup:
#     real speech (incl. 10%-volume, and buried in heavy noise): 0.001 - 0.014
#     room noise / pure digital silence:                         0.921 - 0.943
# ~65x separation, so 0.6 sits in a very wide empty band — it cannot plausibly
# discard real speech, while catching the non-speech hallucinations.
_NO_SPEECH_THRESHOLD = 0.6

# A 2.0s chunk is short enough that whisper-1 scores genuine quiet speech
# above the 0.6 no-speech threshold (measured 0.79-0.89) while a hallucinated
# tail can sit well below it. avg_logprob is what separates them: a decode at
# or below this floor is an invention and is dropped; one strictly above it is
# kept. When no segment carries avg_logprob, the no_speech_prob guard applies.
_SHORT_WINDOW_MIN_LOGPROB = -1.0

# Pinning the language stops auto-detect from wandering. Measured slightly
# faster, and it closes off a real failure seen in use: room noise being
# "transcribed" as Turkish or Telugu, which auto-detect happily accepted. Set
# VOICE_STT_LANGUAGE to another ISO code, or to empty for auto-detect.
_DEFAULT_LANGUAGE = "en"

# Streaming windows. 2.0s is the shortest window that still gives whisper-1
# enough context to transcribe reliably. A 0.5s overlap is longer than a
# typical spoken word (~0.3s), so the first sample of the next chunk
# guarantees every word is fully contained in the chunk that owns it. Hop
# 1.5s means one chunk completes roughly every 1.5s, so transcription
# overlaps the utterance instead of waiting for the speaker to finish.
#
# GUARD CALIBRATION DOES NOT TRANSFER TO SHORT WINDOWS (measured 2026-10-04).
# The 0.6 no_speech threshold is load-bearing and was calibrated on FULL
# utterances, where the bands are wide: real speech 0.001-0.014, room noise
# / digital silence 0.921-0.943. On 2.0s windows those bands collapse and
# overlap: genuine speech scored no_speech_prob 0.53-0.97, while a
# hallucinated chunk scored 0.23-0.31. avg_logprob overlaps too — genuine
# speech measured -0.44 to -0.89, the prompt-echo hallucination -0.89 to
# -1.75. No threshold on either signal separates them at this window size,
# which is why the batch path's separation cannot be reproduced here.
# _chunk_decode_is_unreliable() is therefore a mitigation, not a guarantee:
# it stops the measured leak (a low-no_speech_prob hallucination at
# avg_logprob -1.75), at the cost of occasionally dropping a real chunk
# whose decode falls at or below the floor. Prefer the batch path
# (transcribe_pcm16) for anything that must not hallucinate or lose words.
CHUNK_SECONDS = 2.0
OVERLAP_SECONDS = 0.5
HOP_SECONDS = CHUNK_SECONDS - OVERLAP_SECONDS  # 1.5

_CHUNK_SAMPLES = int(CHUNK_SECONDS * SAMPLE_RATE)
_HOP_SAMPLES = int(HOP_SECONDS * SAMPLE_RATE)
# A tail shorter than this is silence/cutoff, not a word. Skip it.
_MIN_FINAL_SECONDS = 0.2
_MIN_FINAL_SAMPLES = int(_MIN_FINAL_SECONDS * SAMPLE_RATE)
# Cross-chunk overlap dedup window: the worst-case timestamp disagreement
# between the two chunks that both saw the same word, which is the overlap
# itself (measured: one chunk at 2.5s, the next at 3.0s). Same-chunk repeats
# are exempt — whisper places a genuine repeat further apart than that, and
# a duplicate can only come from the overlap between two different chunks.
_DUP_WINDOW_SECONDS = OVERLAP_SECONDS
# Same ceiling as the PWA's one-shot upload cap, applied to the running buffer.
_MAX_AUDIO_BYTES = 20 * 1024 * 1024
_POOL_WORKERS = 3


class StreamAudioTooLarge(Exception):
    """Buffered PCM exceeded the 20 MB streaming ceiling."""


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set (needed for voice transcription)")
        _client = OpenAI(api_key=api_key)
    return _client


def _is_non_speech(result) -> bool:
    """True when Whisper itself reports the audio holds no speech, i.e. the
    transcript is hallucinated. Best-effort: if the field is absent or the shape
    is unexpected, return False so a real transcript is never dropped."""
    segments = getattr(result, "segments", None) or []
    probs = []
    for seg in segments:
        data = seg if isinstance(seg, dict) else getattr(seg, "__dict__", {})
        prob = data.get("no_speech_prob")
        if isinstance(prob, (int, float)):
            probs.append(float(prob))
    if not probs:
        return False
    # Require EVERY segment to look like non-speech, so a real command that
    # happens to end with a silent segment still gets through.
    return min(probs) > _NO_SPEECH_THRESHOLD


def _segment_field(seg, name):
    """One field from a verbose_json segment, dict or object.

    Dicts and instance ``__dict__`` match ``_is_non_speech``. Attributes that
    live on the object itself (not copied into the instance dict) are read
    with ``getattr``, the same way word timestamps are.
    """
    if isinstance(seg, dict):
        return seg.get(name)
    data = getattr(seg, "__dict__", {})
    if isinstance(data, dict) and name in data:
        return data[name]
    return getattr(seg, name, None)


def _segment_avg_logprobs(result) -> list[float]:
    """Numeric ``avg_logprob`` values, in segment order. Missing ones are skipped."""
    segments = getattr(result, "segments", None) or []
    logprobs = []
    for seg in segments:
        logprob = _segment_field(seg, "avg_logprob")
        if isinstance(logprob, bool) or not isinstance(logprob, (int, float)):
            continue
        logprobs.append(float(logprob))
    return logprobs


def _chunk_decode_is_unreliable(result, words) -> bool:
    """True when this chunk must not be stitched or counted as speech.

    An unconfident decode is an invention even when ``no_speech_prob`` is
    low. On a 2.0s window a hallucinated tail measured ``no_speech_prob``
    0.23 with ``avg_logprob`` -1.75, so the 0.6 guard never engaged and the
    text was stitched. Genuine short-window speech scores ``no_speech_prob``
    0.79-0.89 and stays above ``_SHORT_WINDOW_MIN_LOGPROB`` (about -0.44 to
    -0.76), so a confident decode is kept even when no-speech is high.

    When any segment carries ``avg_logprob``, that signal decides: unreliable
    when the worst of them is at or below the floor. When none does, fall
    back to ``_is_non_speech``. ``words`` is the chunk's decoded tokens; the
    decision does not depend on them.
    """
    del words
    logprobs = _segment_avg_logprobs(result)
    if logprobs:
        return min(logprobs) <= _SHORT_WINDOW_MIN_LOGPROB
    return _is_non_speech(result)


def _words_from_segments(result) -> list[tuple[str, float]]:
    """Stand-in timestamps when a chunk has text but no word list.

    One entry per segment: its full text and its ``start``. A segment with
    no numeric start or blank text is skipped. The caller feeds the result
    through the same tiling path as real word timestamps.
    """
    segments = getattr(result, "segments", None) or []
    out: list[tuple[str, float]] = []
    for seg in segments:
        start = _segment_field(seg, "start")
        text = _segment_field(seg, "text")
        if isinstance(start, bool) or not isinstance(start, (int, float)):
            continue
        if text is None:
            continue
        text = str(text)
        if not text.strip():
            continue
        out.append((text, float(start)))
    return out


def _transcription_options() -> dict:
    """Prompt and language kwargs shared by the batch and chunked paths.

    Keys are omitted in the same cases as the original batch call: no
    ``prompt`` when the vocabulary hint is empty, no ``language`` when
    ``VOICE_STT_LANGUAGE`` is empty (auto-detect).
    """
    options: dict = {}
    prompt = vocabulary.hint()
    if prompt:
        options["prompt"] = prompt
    language = os.environ.get("VOICE_STT_LANGUAGE", _DEFAULT_LANGUAGE).strip()
    if language:
        options["language"] = language
    return options


def _iter_words(result):
    """Yield ``(word, start_seconds)`` from a verbose_json transcription.

    ``start`` is relative to the clip that was sent. Dicts and SDK objects
    (``TranscriptionWord.word`` / ``.start``) are both accepted.
    """
    words = getattr(result, "words", None) or []
    for word in words:
        if isinstance(word, dict):
            text = word.get("word") or ""
            start = word.get("start")
        else:
            text = getattr(word, "word", "") or ""
            start = getattr(word, "start", None)
        if not isinstance(start, (int, float)):
            continue
        text = str(text)
        if not text.strip():
            continue
        yield text, float(start)


def _without_piled_timestamps(words: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """Drop Whisper's degenerate repetition pile, not a real repeat.

    The artifact stamps several different words with one identical ``start``.
    Words sharing a start (rounded to 1 ms) in a group of three or more are
    all dropped. A group of one or two is left alone, so a genuine
    "very very" and a two-word simultaneous timestamp both survive.
    """
    counts: dict[float, int] = {}
    for _text, start in words:
        key = round(start, 3)
        counts[key] = counts.get(key, 0) + 1
    return [
        (text, start)
        for text, start in words
        if counts[round(start, 3)] < 3
    ]


def _stitch_text(words: list[tuple[str, float]]) -> str:
    """Join owned words with single spaces, collapsing whitespace runs.

    Each entry is ``(text, g)`` or longer (emitted words also carry the
    source chunk). Only the text is read, so either shape stitches.
    """
    parts = []
    for entry in words:
        cleaned = " ".join(str(entry[0]).split())
        if cleaned:
            parts.append(cleaned)
    return " ".join(parts).strip()


def _log_transcribe_error(exc: BaseException, where: str) -> None:
    print(
        f"[voice] could not transcribe {where} ({type(exc).__name__}: "
        f"{str(exc).splitlines()[0][:80]}) — still listening.",
        file=sys.stderr,
        flush=True,
    )


def transcribe_pcm16(pcm: bytes) -> str:
    """Transcribe raw PCM16 mono audio via the OpenAI transcription API.

    Returns "" for audio Whisper reports as non-speech, so text hallucinated
    from silence/room noise never reaches the agent as a command. Every caller
    already treats "" as 'nothing was said' and keeps listening.
    """
    if not pcm:
        return ""
    wav_bytes = pcm16_to_wav_bytes(pcm)

    # Bias decoding toward the proper nouns aanya actually deals with — project
    # names, tools, and things she has memories about. Measured: without this,
    # "cadsynq" transcribes as "Biosynth" and "Veloxy" as "Uvara"; with it, both
    # are correct, at no measurable latency cost.
    options = _transcription_options()

    try:
        result = _get_client().audio.transcriptions.create(
            model=_MODEL,
            file=("utterance.wav", wav_bytes, "audio/wav"),
            response_format="verbose_json",
            **options,
        )
    except Exception as exc:
        # A dropped wifi packet must not end the session. Transcription is one
        # network call in a long-running loop, and an unhandled error here
        # killed voice mode outright (observed: openai.APIConnectionError took
        # down a running listener). Returning "" is the same signal every
        # caller already handles as "nothing was said" — so aanya simply keeps
        # listening, and the user repeats themselves.
        _log_transcribe_error(exc, "utterance")
        return ""
    text = (result.text or "").strip()
    if text and _is_non_speech(result):
        print(
            f"[voice] ignored non-speech audio (whisper hallucination): {text[:60]!r}",
            file=sys.stderr,
            flush=True,
        )
        return ""
    return text


class StreamingTranscriber:
    """Transcribe a live PCM16 stream as overlapping whisper-1 chunks.

    ``feed`` only buffers audio and submits chunk jobs — it never blocks on
    the network. A pool of ``_POOL_WORKERS`` runs the chunk calls concurrently
    so the pipeline can keep up with the speaker. A single merger thread
    consumes those results **in chunk order** (not completion order) and
    appends owned words to the stitched text.

    ``on_partial`` is invoked from that merger thread, and only when the
    stitched text actually changes. It must not call ``feed`` / ``finish`` /
    ``abort`` (those take the same lock the merger waits on).

    Call ``finish`` or ``abort`` exactly once when the stream ends so the
    pool and the merger thread are joined.
    """

    def __init__(self, on_partial: Callable[[str], None] | None = None) -> None:
        self._on_partial = on_partial
        self._buf = bytearray()
        self._next_start = 0  # sample offset of the next chunk to submit
        self._cond = threading.Condition()
        self._pending: list[tuple] = []  # (future, t_i, is_final) in emission order
        self._finishing = False
        self._aborted = False
        self._joined = False
        self._pool_shutdown = False
        # (text, global start, source chunk t_i). t_i distinguishes chunks
        # so overlap dedup never collapses a genuine repeat inside one chunk.
        self._emitted: list[tuple[str, float, float]] = []
        self._text = ""
        # True once any chunk was real speech. A failed call and a chunk
        # _chunk_decode_is_unreliable rejects do not count. finish() therefore
        # returns non_speech=False when a real utterance merely ends on a
        # silent chunk, and ("", True) only when every chunk was silence / a
        # hallucination / an unconfident decode / a failed call.
        self._any_speech = False
        self._pool = ThreadPoolExecutor(max_workers=_POOL_WORKERS, thread_name_prefix="stt")
        self._merger = threading.Thread(
            target=self._merge_loop, name="stt-merge", daemon=True
        )
        self._merger.start()

    def feed(self, pcm: bytes) -> None:
        """Append raw PCM16 and submit every chunk whose audio is complete."""
        if not pcm:
            return
        with self._cond:
            if self._aborted or self._finishing:
                return
            if len(self._buf) + len(pcm) > _MAX_AUDIO_BYTES:
                raise StreamAudioTooLarge(
                    f"audio exceeds {_MAX_AUDIO_BYTES} bytes"
                )
            self._buf.extend(pcm)
            total = len(self._buf) // 2
            while total >= self._next_start + _CHUNK_SAMPLES:
                start = self._next_start
                self._submit_locked(start, start + _CHUNK_SAMPLES, is_final=False)
                self._next_start = start + _HOP_SAMPLES
            self._cond.notify_all()

    def finish(self) -> tuple[str, bool]:
        """Block until every submitted chunk is merged. ``(text, non_speech)``."""
        with self._cond:
            if not self._finishing and not self._aborted:
                total = len(self._buf) // 2
                # The final chunk owns everything from the last hop to the
                # end of the buffer. A stub shorter than 0.2s is not a word.
                if total - self._next_start >= _MIN_FINAL_SAMPLES:
                    self._submit_locked(self._next_start, total, is_final=True)
                self._finishing = True
                self._cond.notify_all()
        self._join(wait_for_pool=True)
        return self._text, not self._any_speech

    def abort(self) -> None:
        """Cancel outstanding chunk calls and join the worker threads."""
        with self._cond:
            self._aborted = True
            if not self._finishing:
                for fut, _t_i, _is_final in self._pending:
                    fut.cancel()
            self._finishing = True
            self._cond.notify_all()
        self._join(wait_for_pool=False)

    def _submit_locked(self, start: int, end: int, *, is_final: bool) -> None:
        pcm = bytes(self._buf[start * 2 : end * 2])
        t_i = start / SAMPLE_RATE
        fut = self._pool.submit(self._transcribe_chunk, pcm, t_i)
        self._pending.append((fut, t_i, is_final))

    def _transcribe_chunk(self, pcm: bytes, t_i: float):
        """One whisper-1 call. Exceptions become an empty chunk, not a crash."""
        try:
            wav_bytes = pcm16_to_wav_bytes(pcm)
            # Both granularities: ["word"] alone returns an empty segments
            # list, which would silently disarm the no_speech guard.
            return _get_client().audio.transcriptions.create(
                model=_MODEL,
                file=("utterance.wav", wav_bytes, "audio/wav"),
                response_format="verbose_json",
                timestamp_granularities=["segment", "word"],
                **_transcription_options(),
            )
        except Exception as exc:
            _log_transcribe_error(exc, f"chunk@{t_i:.2f}s")
            return None

    def _merge_loop(self) -> None:
        idx = 0
        while True:
            with self._cond:
                while idx >= len(self._pending) and not self._finishing and not self._aborted:
                    self._cond.wait()
                if idx >= len(self._pending):
                    return
                fut, t_i, is_final = self._pending[idx]
            idx += 1
            if self._aborted:
                return
            result = self._wait_result(fut)
            if self._aborted:
                return
            self._absorb(result, t_i, is_final)

    def _wait_result(self, fut):
        # Poll so abort() can return without waiting out a whisper call that
        # already started (Future.cancel does not stop a running call).
        while not fut.done():
            if self._aborted:
                return None
            try:
                return fut.result(timeout=0.05)
            except TimeoutError:
                continue
            except Exception as exc:
                # The worker already logs and returns None. Anything else
                # (a cancelled future, an unexpected raise) is an empty chunk.
                _log_transcribe_error(exc, "chunk")
                return None
        try:
            return fut.result()
        except Exception as exc:
            _log_transcribe_error(exc, "chunk")
            return None

    def _absorb(self, result, t_i: float, is_final: bool) -> None:
        # A failed call is an empty/non-speech chunk: the rest of the
        # utterance survives, and the hallucination (or the exception)
        # never reaches the stitch. Same "still listening" signal as
        # transcribe_pcm16 returning "".
        #
        # A chunk holds speech when its decode is reliable and it actually
        # decoded something. finish() reports non_speech when no chunk held
        # speech, so an all-silence utterance is ("", True) even if a later
        # silent chunk follows real words (those words already set the
        # flag). An empty decode — no segments, no words, blank text, which
        # is what 2s of digital zeros returns — is not speech:
        # _chunk_decode_is_unreliable falls through to _is_non_speech, which
        # stays False when the score is absent, and the blank text below
        # returns before _any_speech is set.
        if result is None:
            return
        raw_words = list(_iter_words(result))
        if _chunk_decode_is_unreliable(result, raw_words):
            heard = (getattr(result, "text", None) or "").strip()
            if heard:
                reason = (
                    "unconfident decode"
                    if _segment_avg_logprobs(result)
                    else "no-speech"
                )
                print(
                    f"[voice] ignored non-speech chunk at {t_i:.2f}s "
                    f"({reason}): {heard[:60]!r}",
                    file=sys.stderr,
                    flush=True,
                )
            return
        if not raw_words:
            heard_text = (getattr(result, "text", None) or "").strip()
            if heard_text:
                raw_words = _words_from_segments(result)
        raw_words = _without_piled_timestamps(raw_words)
        heard = (getattr(result, "text", None) or "").strip()
        if not raw_words and not heard:
            return
        self._any_speech = True
        kept: list[tuple[str, float]] = []
        # Each word is emitted by the chunk that contains its start — the
        # earlier of the two overlapping chunks, which is the one guaranteed
        # to contain the whole word. That tiles the timeline: nothing is
        # dropped and nothing is emitted twice. The unreliable tail of a
        # chunk (the last OVERLAP seconds, where cut-off words and invented
        # tail-words land) sits at g >= t_i + HOP_SECONDS and is handed to
        # the next chunk, which has that audio at its head. The final chunk
        # owns everything through the end of the buffer.
        for text, start in raw_words:
            g = t_i + start
            if g < t_i:
                continue
            if not is_final and g >= t_i + HOP_SECONDS:
                continue
            kept.append((text, g))
        if self._append_words(kept, t_i):
            stitched = _stitch_text(self._emitted)
            if stitched != self._text:
                self._text = stitched
                if self._on_partial is not None and stitched:
                    try:
                        self._on_partial(stitched)
                    except Exception as exc:
                        _log_transcribe_error(exc, "partial callback")

    def _append_words(self, kept: list[tuple[str, float]], t_i: float) -> bool:
        changed = False
        for text, g in kept:
            norm = text.strip().casefold()
            if not norm:
                continue
            if self._emitted:
                prev_text, prev_g, prev_chunk = self._emitted[-1]
                # A duplicate only comes from the overlap, so the two copies
                # are always from different chunks. A repeat inside one chunk
                # ("very very") is genuine and must survive even when the gap
                # is inside the overlap window.
                if (
                    prev_text.strip().casefold() == norm
                    and prev_chunk != t_i
                    and abs(g - prev_g) <= _DUP_WINDOW_SECONDS
                ):
                    continue
            self._emitted.append((text, g, t_i))
            changed = True
        return changed

    def _join(self, *, wait_for_pool: bool) -> None:
        with self._cond:
            if self._joined:
                return
            self._joined = True
        if self._merger.is_alive() and threading.current_thread() is not self._merger:
            self._merger.join()
        with self._cond:
            if self._pool_shutdown:
                return
            self._pool_shutdown = True
            pool = self._pool
        pool.shutdown(wait=wait_for_pool, cancel_futures=True)
