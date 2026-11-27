"""Turn the uploaded pieces of a conversation into a transcript and notes.

While listening: each piece is transcribed as it arrives (``submit_segment``),
so ``lines(session_id)`` always gives what has been said so far.

When listening stops (``finalize``): wait for the last pieces, merge both
tracks into one transcript, write notes with the cheap model, save the lot to
the knowledge corpus (later chats recall it without being told to look), join
the audio into one recording in the person's own folder.

Two tracks give two speakers for free: the microphone is the person, the
computer's own sound is everyone else on the call. With loudspeakers the
microphone also hears the others, so a microphone line that repeats what the
computer just played is dropped. A conversation with nothing on the computer
track (people talking in a room) has no speaker labels: one microphone cannot
tell them apart.
"""
from __future__ import annotations

import concurrent.futures
import datetime as _dt
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from .. import user_scope
from . import store

_MODEL = "whisper-1"
_NO_SPEECH = 0.6          # same bar as voice mode: above this the piece is noise, not words
_WAIT_FOR_PIECES_S = 600  # how long finalize waits for the last transcriptions
_MAX_NOTE_CHARS = 90_000  # transcript handed to the notes model in one go
_FACT_LIMIT = 5

_pool = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="listen-stt")

# Things Whisper writes when a piece holds no speech at all.
_HALLUCINATIONS = re.compile(
    r"^\W*(thanks? (you )?(for|so much for) watching|thank you\.?|subscribe( to (my|the) channel)?|"
    r"please subscribe|you|bye\.?|\.+|subtitles by.*|amara\.org.*)\W*$", re.I)


# ── transcription of one piece ────────────────────────────────────────────

def _language() -> str:
    # Empty = let the model detect it: conversations are often not in English.
    return os.environ.get("AANYA_LISTEN_LANGUAGE", "").strip()


# ── when exactly something was said ───────────────────────────────────────
#
# The model's own timestamps cannot be trusted across silence: a piece that
# opens with 14 quiet seconds came back with its first sentence at 0.0, which
# put a person's question in the middle of what the other side had said a
# quarter of a minute earlier. So the timing comes from the audio. The quiet
# stretches are found first, only the stretches with sound are sent for
# transcription (joined, with a short gap between them), and each line's time
# is mapped back to where that sound really was.

_SR = 16000
_SILENCE_DB = -42        # quieter than this is silence
_SILENCE_MIN_S = 0.6     # for at least this long
_PAD_S = 0.2             # kept either side of speech so no word is clipped
_JOIN_GAP_S = 0.45       # quiet put between two stretches in what the model hears
_MIN_SPAN_S = 0.3


def _ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def speech_spans(path: Path) -> tuple[float, list[tuple[float, float]]] | None:
    """(duration, [(start, end)]) in seconds: where there is sound in the
    file. None when ffmpeg is missing or cannot read it."""
    ff = _ffmpeg()
    if not ff:
        return None
    try:
        res = subprocess.run(
            [ff, "-hide_banner", "-nostats", "-i", str(path), "-af",
             f"silencedetect=noise={_SILENCE_DB}dB:d={_SILENCE_MIN_S}", "-f", "null", "-"],
            capture_output=True, text=True, timeout=300)
    except Exception:  # noqa: BLE001
        return None
    err = res.stderr or ""
    times = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if res.returncode != 0 or not times:
        return None
    h, m, sec = times[-1]
    duration = int(h) * 3600 + int(m) * 60 + float(sec)
    quiet: list[list[float]] = []
    for kind, value in re.findall(r"silence_(start|end): (-?\d+(?:\.\d+)?)", err):
        if kind == "start":
            quiet.append([max(0.0, float(value)), duration])
        elif quiet:
            quiet[-1][1] = float(value)
    spans, at = [], 0.0
    for q0, q1 in quiet:
        if q0 > at:
            spans.append([at, q0])
        at = max(at, q1)
    if at < duration:
        spans.append([at, duration])
    out: list[list[float]] = []
    for s0, s1 in spans:
        if s1 - s0 < _MIN_SPAN_S:
            continue
        s0, s1 = max(0.0, s0 - _PAD_S), min(duration, s1 + _PAD_S)
        if out and s0 - out[-1][1] < 0.3:
            out[-1][1] = s1
        else:
            out.append([s0, s1])
    return duration, [(a, b) for a, b in out]


def _decode(path: Path):
    """The file as 16 kHz mono samples (numpy int16), or None."""
    import numpy as np

    ff = _ffmpeg()
    if not ff:
        return None
    try:
        res = subprocess.run([ff, "-loglevel", "error", "-i", str(path), "-f", "s16le", "-ac", "1",
                              "-ar", str(_SR), "-"], capture_output=True, timeout=300)
    except Exception:  # noqa: BLE001
        return None
    if res.returncode != 0 or not res.stdout:
        return None
    return np.frombuffer(res.stdout, dtype=np.int16)


def _compact(samples, spans):
    """Only the stretches with sound, joined with a short quiet gap.
    Returns (wav bytes, table) where table rows are
    (start in the joined audio, end in the joined audio, real start)."""
    import io
    import wave

    import numpy as np

    gap = np.zeros(int(_JOIN_GAP_S * _SR), dtype=np.int16)
    parts, table, at = [], [], 0.0
    for s0, s1 in spans:
        chunk = samples[int(s0 * _SR):int(s1 * _SR)]
        if not len(chunk):
            continue
        if parts:
            parts.append(gap)
            at += _JOIN_GAP_S
        length = len(chunk) / _SR
        table.append((at, at + length, s0))
        parts.append(chunk)
        at += length
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_SR)
        w.writeframes(np.concatenate(parts).tobytes() if parts else b"")
    return buf.getvalue(), table


def real_time(t: float, table, edge: str = "start") -> float:
    """A time in the joined audio → the time it really happened. A time that
    falls in the quiet put between two stretches belongs to the NEXT stretch
    when it is where a line starts, and to the previous one when it ends."""
    rows = sorted(table)
    pick = rows[0] if edge == "start" else rows[-1]
    if edge == "start":
        for row in rows:
            pick = row
            if t < row[1]:
                break
    else:
        for row in reversed(rows):
            pick = row
            if t > row[0]:
                break
    c0, c1, r0 = pick
    return r0 + min(max(t - c0, 0.0), c1 - c0)


def _keep(text: str, nsp: float, logprob: float) -> bool:
    # A line is noise only when the model is ALSO unsure of the words.
    # no_speech alone is not evidence: real speech after eight seconds of
    # silence came back at no_speech 0.61 with avg_logprob -0.25, and
    # dropping it lost fifteen seconds of a real conversation. Measured
    # noise: " you" at 0.45 / -2.44, " Thank you." at 0.80 / -0.87.
    if not text or logprob < -1.0 or (nsp > _NO_SPEECH and logprob < -0.5):
        return False
    return not _HALLUCINATIONS.match(text)


def _ask_model(file_tuple, prompt: str):
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("transcription is not set up on this server")
    from openai import OpenAI

    options: dict = {}
    if prompt:
        options["prompt"] = prompt[-800:]
    if _language():
        options["language"] = _language()
    return OpenAI(api_key=api_key).audio.transcriptions.create(
        model=_MODEL, file=file_tuple, response_format="verbose_json",
        timestamp_granularities=["word", "segment"], **options)


# Sometimes the model answers in a flat style: no capitals, no full stops,
# every "uh" kept. Seen on two real recordings, on some runs and not others.
# A piece that comes back like that is asked for once more with a short
# neutral example of the style wanted; the retry is used only when it is
# written properly and has not lost words.
_STYLE_PROMPT = "Okay. Yes, I think so. Let's begin, then."


def _plain_words(result) -> list[str]:
    text = " ".join(str(_field(seg, "text") or "") for seg in (getattr(result, "segments", None) or []))
    return text.split()


def looks_flat(words: list[str]) -> bool:
    if len(words) < 12:
        return False
    marks = sum(1 for w in words if w[-1:] in ".?!,")
    caps = sum(1 for w in words if w[:1].isupper())
    return marks / len(words) < 0.04 and caps / len(words) < 0.06


def _ask_well(file_tuple, prompt: str):
    result = _ask_model(file_tuple, prompt)
    words = _plain_words(result)
    if prompt or not looks_flat(words):
        return result
    try:
        again = _ask_model(file_tuple, _STYLE_PROMPT)
    except Exception:  # noqa: BLE001
        return result
    w2 = _plain_words(again)
    echoed = "let's begin, then" in " ".join(w2).lower()
    if not looks_flat(w2) and len(w2) >= 0.85 * len(words) and not echoed:
        return again
    return result


def _field(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _read_result(result, table) -> list[dict]:
    words = [(float(_field(w, "start") or 0), float(_field(w, "end") or 0))
             for w in (getattr(result, "words", None) or [])]
    out: list[dict] = []
    segs = getattr(result, "segments", None) or []
    for seg in segs:
        text = str(_field(seg, "text") or "").strip()
        if not _keep(text, float(_field(seg, "no_speech_prob") or 0.0), float(_field(seg, "avg_logprob") or 0.0)):
            continue
        s0, s1 = float(_field(seg, "start") or 0), float(_field(seg, "end") or 0)
        # The first and last word inside the segment are tighter than its own edges.
        inside = [w for w in words if w[0] >= s0 - 0.15 and w[1] <= s1 + 0.15]
        if inside:
            s0, s1 = inside[0][0], inside[-1][1]
        if table:
            s0, s1 = real_time(s0, table, "start"), real_time(s1, table, "end")
        out.append({"start_ms": int(s0 * 1000), "end_ms": int(max(s0, s1) * 1000), "text": text})
    if not out and not segs:
        text = str(getattr(result, "text", "") or "").strip()
        if text and not _HALLUCINATIONS.match(text):
            start = table[0][2] if table else 0.0
            out.append({"start_ms": int(start * 1000), "end_ms": int(start * 1000), "text": text})
    return out


_UNHEARD_MIN_S = 2.0


def unheard(spans, rows: list[dict]) -> list[tuple[float, float]]:
    """Stretches with sound that no line covers. The model sometimes leaves
    out the last seconds of a piece that ends while someone is still talking
    (measured: five seconds of a sentence, gone, on a piece cut at 60.0)."""
    out = []
    for s0, s1 in spans:
        at = s0
        for ln in sorted(rows, key=lambda r: r["start_ms"]):
            a, b = ln["start_ms"] / 1000 - 0.3, ln["end_ms"] / 1000 + 0.3
            if b <= at or a >= s1:
                continue
            if a - at >= _UNHEARD_MIN_S:
                out.append((at, a))
            at = max(at, b)
        if s1 - at >= _UNHEARD_MIN_S:
            out.append((at, s1))
    return out


def transcribe_file(path: Path, *, prompt: str = "") -> list[dict]:
    """[{start_ms, end_ms, text}] for one audio file, times relative to its
    start and taken from where the sound really is in it."""
    found = speech_spans(path)
    samples = _decode(path) if found else None
    if found is None or samples is None:
        # No ffmpeg: the model hears the file as it is and its own times are used.
        with open(path, "rb") as fh:
            return _read_result(_ask_well((path.name, fh.read(), "audio/webm"), prompt), None)
    _, spans = found
    if not spans:
        return []              # nothing but silence: the model is not asked at all
    wav, table = _compact(samples, spans)
    if not table:
        return []
    rows = _read_result(_ask_well(("piece.wav", wav, "audio/wav"), prompt), table)
    # One more go at whatever has sound but came back with no words.
    missed = unheard(spans, rows)
    if missed:
        try:
            wav2, table2 = _compact(samples, missed)
            if table2:
                rows += _read_result(_ask_well(("piece.wav", wav2, "audio/wav"), prompt), table2)
                rows.sort(key=lambda r: r["start_ms"])
        except Exception as exc:  # noqa: BLE001
            print(f"[listen] warning: second pass failed: {exc}", file=sys.stderr)
    return rows


def _hint(session_id: int, source: str) -> str:
    """No prompt at all, on purpose. Given the previous lines, the model wrote
    the last sentence out again three times over a quiet start of the next
    piece. Given the list of names and terms voice mode uses, it copied the
    list's style and stopped writing capitals and full stops half way through
    a real conversation. AANYA_LISTEN_PROMPT sets a fixed one if wanted."""
    return os.environ.get("AANYA_LISTEN_PROMPT", "").strip()


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", (text or "").lower()))


def clean_lines(rows: list[dict], prompt: str = "") -> list[dict]:
    """Drop what the model made up rather than heard: a line that is the
    prompt read back, and the same sentence repeated straight after itself."""
    out: list[dict] = []
    hint = _norm(prompt)
    for ln in rows:
        t = _norm(ln["text"])
        if not t:
            continue
        if hint and len(t.split()) >= 4 and t in hint:
            continue
        if out:
            prev = _norm(out[-1]["text"])
            if len(t.split()) >= 4 and (t == prev or difflib.SequenceMatcher(None, t, prev).ratio() >= 0.85):
                out[-1]["end_ms"] = max(out[-1]["end_ms"], ln["end_ms"])
                continue
        out.append(ln)
    return out


_REF_WAIT_S = 25.0          # how long a microphone piece waits for the computer's sound to arrive
_REF_LEAD_S = 0.7           # the reference is read this much before and after the piece
_NO_SYSTEM: dict[int, float] = {}  # session -> when it was found to have no computer-sound track
_NO_SYSTEM_FOR_S = 300.0
_CLEAN_SUFFIX = ".clean.wav"


def _system_reference(session_id: int, start_ms: int, duration_ms: int, wait: bool):
    """The computer's own sound for the stretch a microphone piece covers
    (plus a little either side) as 16 kHz samples, and the number of samples
    before the piece's start. None when there is no such track. With ``wait``
    the call holds, up to _REF_WAIT_S, for pieces still on their way."""
    import numpy as np

    if time.monotonic() - _NO_SYSTEM.get(session_id, -1e9) < _NO_SYSTEM_FOR_S:
        return None
    lead = int(_REF_LEAD_S * 1000)
    want_from, want_to = start_ms - lead, start_ms + duration_ms + lead
    deadline = time.monotonic() + (_REF_WAIT_S if wait else 0.0)
    while True:
        segs = [g for g in store.segments(session_id) if g["source"] == "system"]
        covered = max((g["start_ms"] + g["duration_ms"] for g in segs), default=0)
        if segs and covered >= want_to - 1000:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    if not segs:
        if wait:
            _NO_SYSTEM[session_id] = time.monotonic()
        return None
    d = store.session_dir(session_id)
    n = int((want_to - want_from) / 1000 * _SR)
    buf = np.zeros(n, dtype=np.float32)
    found = False
    for g in segs:
        if g["silent"] or not g["file"] or g["start_ms"] + g["duration_ms"] < want_from or g["start_ms"] > want_to:
            continue
        f = d / g["file"]
        if not f.is_file():
            continue
        x = _decode(f)
        if x is None:
            continue
        at = int((g["start_ms"] - want_from) / 1000 * _SR)
        a, b = max(0, at), min(n, at + len(x))
        if b > a:
            buf[a:b] = x[a - at:b - at]
            found = True
    if not found:
        return None
    return buf, int(lead / 1000 * _SR)


def _echo_free(seg: dict, path: Path, wait: bool = True) -> Path | None:
    """For a microphone piece: a copy with the computer's sound taken out, or
    None when the microphone did not hear any (a headset) or it cannot be done."""
    if seg["source"] != "mic" or not _ffmpeg():
        return None
    out = path.with_name(path.name + _CLEAN_SUFFIX)
    if out.is_file():
        return out
    try:
        from . import echo

        ref = _system_reference(seg["session_id"], int(seg["start_ms"]), int(seg["duration_ms"]), wait)
        mic = _decode(path)
        if ref is None or mic is None:
            return None
        cleaned, gain = echo.cancel(mic, ref[0], lead=ref[1])
        if gain <= 0:
            return None
        import wave

        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(_SR)
            w.writeframes(cleaned.tobytes())
        return out
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: echo removal skipped: {exc}", file=sys.stderr)
        return None


def _transcribe_segment(segment_id: int) -> None:
    seg = store.segment(segment_id)
    if seg is None or seg["status"] != "pending":
        return
    path = store.session_dir(seg["session_id"]) / seg["file"]
    try:
        prompt = _hint(seg["session_id"], seg["source"])
        heard = _echo_free(seg, path) or path
        raw = clean_lines(transcribe_file(heard, prompt=prompt), prompt)
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: piece {segment_id} not transcribed: {exc}", file=sys.stderr)
        store.finish_segment(segment_id, status="failed", error=str(exc))
        return
    base = int(seg["start_ms"])
    lines = [{"start_ms": base + ln["start_ms"], "end_ms": base + (ln["end_ms"] or ln["start_ms"]),
              "text": ln["text"]} for ln in raw]
    store.finish_segment(segment_id, status="done", lines=lines)


_queued: set[int] = set()
_queued_lock = threading.Lock()


def submit_segment(segment_id: int, user_id=None) -> None:
    """Queue one piece for transcription; a piece already queued or running in
    this process is left alone, so it is never transcribed (and paid for) twice."""
    uid = user_id if user_id is not None else user_scope.current_user_id()
    with _queued_lock:
        if segment_id in _queued:
            return
        _queued.add(segment_id)

    def run() -> None:
        from .. import busy_marker

        busy_marker.enter()
        try:
            with user_scope.acting_as(uid):
                _transcribe_segment(segment_id)
        finally:
            with _queued_lock:
                _queued.discard(segment_id)
            busy_marker.leave()

    _pool.submit(run)


# ── one transcript from two tracks ────────────────────────────────────────

def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", (text or "").lower())


def _is_echo(mic_line: dict, system_lines: list[dict]) -> bool:
    """True when the microphone only picked up what the computer was playing."""
    mw = _words(mic_line["text"])
    if len(mw) < 2:
        return False
    lo, hi = mic_line["start_ms"] - 5000, mic_line["end_ms"] + 5000
    near = [w for ln in system_lines if ln["end_ms"] >= lo and ln["start_ms"] <= hi for w in _words(ln["text"])]
    if not near:
        return False
    pool = set(near)
    overlap = sum(1 for w in mw if w in pool) / len(mw)
    if overlap >= 0.75:
        return True
    return difflib.SequenceMatcher(None, " ".join(mw), " ".join(near)).ratio() >= 0.6


_FIX_SYSTEM = """You are checking a speech-to-text transcript for names and terms the machine misheard.

Return ONLY a JSON object: {"fixes": [{"heard": "...", "meant": "..."}]}

A fix is for a product, company, person, place or technical term where the context makes the intended word certain, for example "clod code" meant "Claude Code", or "wipe coding" meant "vibe coding". "heard" must be copied exactly from the transcript and be specific enough that replacing it everywhere is safe: give a short phrase rather than one ordinary word that could also be meant literally somewhere else.

Do not rephrase, fix grammar, add punctuation or change anything that is merely informal. If you are not sure, leave it out. At most 15 fixes; an empty list is the usual answer."""


def find_corrections(transcript: str) -> list[dict]:
    """Names and terms the transcription clearly misheard, as replacements.
    The words people said are otherwise left exactly as transcribed."""
    from ..providers.base import Message

    try:
        r = _provider().complete([Message(role="user", content=transcript[:_MAX_NOTE_CHARS])], system=_FIX_SYSTEM)
        raw = _parse_json(r.content or "").get("fixes") or []
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: term check failed: {exc}", file=sys.stderr)
        return []
    low = transcript.lower()
    out = []
    for f in raw:
        if not isinstance(f, dict):
            continue
        heard, meant = str(f.get("heard") or "").strip(), str(f.get("meant") or "").strip()
        if not (3 <= len(heard) <= 40 and 2 <= len(meant) <= 40) or heard.lower() == meant.lower():
            continue
        if heard.lower() not in low:
            continue
        out.append({"heard": heard, "meant": meant})
    return out[:15]


def apply_corrections(text: str, fixes: list[dict]) -> str:
    for f in sorted(fixes or [], key=lambda f: -len(f.get("heard") or "")):
        heard, meant = f.get("heard") or "", f.get("meant") or ""
        if heard and meant:
            text = re.sub(r"(?<![^\W_])" + re.escape(heard) + r"(?![^\W_])", lambda m: meant, text, flags=re.I)
    return text


def lines(session_id: int, fix: bool = True) -> list[dict]:
    """What has been said so far, in order: [{start_ms, end_ms, who, text}].
    ``who`` is "You", "Others" or "" (no way to tell)."""
    segs = store.segments(session_id)
    mic = [dict(ln) for s in segs if s["source"] == "mic" for ln in s.get("lines") or []]
    system = [dict(ln) for s in segs if s["source"] == "system" for ln in s.get("lines") or []]
    two_sided = bool(system)
    out = []
    for ln in system:
        ln["who"] = "Others"
        out.append(ln)
    for ln in mic:
        if two_sided and _is_echo(ln, system):
            continue
        ln["who"] = "You" if two_sided else ""
        out.append(ln)
    out.sort(key=lambda ln: (ln["start_ms"], ln["who"]))
    row = store.get(session_id) if fix else None
    fixes = ((row or {}).get("notes") or {}).get("corrections") or []
    if fixes:
        for ln in out:
            ln["text"] = apply_corrections(ln["text"], fixes)
    merged: list[dict] = []
    for ln in out:
        prev = merged[-1] if merged else None
        if prev and prev["who"] == ln["who"] and ln["start_ms"] - prev["end_ms"] < 1500 \
                and len(prev["text"]) < 400:
            prev["text"] = (prev["text"] + " " + ln["text"]).strip()
            prev["end_ms"] = max(prev["end_ms"], ln["end_ms"])
        else:
            merged.append(dict(ln))
    return merged


def clock(ms: int) -> str:
    s = max(0, int(ms // 1000))
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def render(rows: list[dict]) -> str:
    return "\n".join(
        f"[{clock(ln['start_ms'])}] " + (f"{ln['who']}: " if ln.get("who") else "") + ln["text"] for ln in rows)


def progress(session_id: int) -> dict:
    segs = store.segments(session_id)
    return {"pieces": len(segs), "waiting": sum(1 for s in segs if s["status"] == "pending"),
            "failed": sum(1 for s in segs if s["status"] == "failed")}


# ── notes ─────────────────────────────────────────────────────────────────

_NOTES_SYSTEM = """You write the notes for a conversation that was recorded and transcribed. The reader was in the conversation, or wants to know what happened in it.

Speaker labels: "You" is the person these notes are for; "Others" is everyone else on the call. Lines without a label come from one microphone in a room and may be several people. Transcription makes mistakes: use context to read past a wrong word, and never invent a name, number or decision that is not in the transcript.

Return ONLY a JSON object:
{
 "title": "a specific name for this conversation, under 9 words, no date",
 "kind": "meeting | call | lecture | interview | talk | video | chat | other",
 "summary": "what it was about and how it ended, 2 to 5 plain sentences",
 "topics": ["each thing discussed, a short phrase"],
 "decisions": ["each thing that was decided, one sentence each"],
 "action_items": [{"text": "what has to be done", "owner": "who, as said in the transcript, or null", "due": "when, as said, or null"}],
 "open_questions": ["anything left unanswered"],
 "people": ["names of people who spoke or were talked about"],
 "facts": ["at most 5 lasting facts about the person, their work or the people they deal with that are worth remembering in months; none for small talk, and nothing that is only true today"]
}
Use empty lists where there is nothing. Write in the language the notes' reader used when speaking ("You" lines); if unsure, English."""


def _provider():
    try:
        from ..config import provider_for_role

        return provider_for_role("utility")
    except Exception:
        from ..config import load_provider

        return load_provider()


def _parse_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        v = json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return {}
        try:
            v = json.loads(m.group(0))
        except ValueError:
            return {}
    return v if isinstance(v, dict) else {}


def _condense(transcript: str) -> str:
    """A transcript too long for one call is cut into parts, each reduced to
    detailed notes, and the notes are what the final call reads."""
    from ..providers.base import Message

    parts, buf, size = [], [], 0
    for line in transcript.splitlines():
        buf.append(line)
        size += len(line) + 1
        if size >= _MAX_NOTE_CHARS:
            parts.append("\n".join(buf))
            buf, size = [], 0
    if buf:
        parts.append("\n".join(buf))
    out = []
    for i, part in enumerate(parts, 1):
        try:
            r = _provider().complete(
                [Message(role="user", content=part)],
                system=("This is part %d of %d of a conversation transcript. Write detailed notes of this part: "
                        "everything discussed, every decision, every task with who and when, every name and "
                        "number, in order, keeping the [time] of each. Plain text." % (i, len(parts))))
            out.append(f"--- part {i} ---\n{(r.content or '').strip()}")
        except Exception as exc:  # noqa: BLE001
            print(f"[listen] warning: condensing part {i} failed: {exc}", file=sys.stderr)
            out.append(part[: _MAX_NOTE_CHARS // len(parts)])
    return "\n\n".join(out)


def write_notes(transcript: str, title_hint: str = "", event: dict | None = None) -> dict:
    from ..providers.base import Message

    body = transcript if len(transcript) <= _MAX_NOTE_CHARS else _condense(transcript)
    ask = f"The person called this conversation: {title_hint}\n\n" if title_hint else ""
    if event:
        who = ", ".join(event.get("attendees") or [])
        ask += (f"Their calendar shows this meeting at that time: \"{event.get('title') or 'untitled'}\""
                + (f", with {who}" if who else "") + ". The people on the invitation are probably the "
                "\"Others\"; do not guess which of them said what.\n\n")
    ask += body
    try:
        r = _provider().complete([Message(role="user", content=ask)], system=_NOTES_SYSTEM)
        notes = _parse_json(r.content or "")
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: notes failed: {exc}", file=sys.stderr)
        notes = {}

    def strs(key, n=40):
        return [str(x).strip() for x in (notes.get(key) or []) if str(x).strip()][:n]

    items = []
    for it in notes.get("action_items") or []:
        if isinstance(it, str):
            it = {"text": it}
        if isinstance(it, dict) and str(it.get("text") or "").strip():
            items.append({"text": str(it["text"]).strip(),
                          "owner": (str(it.get("owner")).strip() if it.get("owner") else None),
                          "due": (str(it.get("due")).strip() if it.get("due") else None)})
    return {
        "title": str(notes.get("title") or "").strip()[:120],
        "kind": str(notes.get("kind") or "").strip()[:20],
        "summary": str(notes.get("summary") or "").strip(),
        "topics": strs("topics"), "decisions": strs("decisions"), "action_items": items[:40],
        "open_questions": strs("open_questions"), "people": strs("people"),
        "facts": strs("facts", _FACT_LIMIT),
    }


def document(row: dict, notes: dict, transcript: str) -> str:
    """The conversation as one markdown document for the knowledge corpus."""
    when = (row.get("started_at") or "")[:16].replace("T", " ")
    out = [f"# {notes.get('title') or row.get('title') or 'Conversation'}", "",
           f"A conversation aanya listened to on {when} ({clock(row.get('duration_ms') or 0)} long).", ""]
    event = notes.get("calendar") or {}
    if event:
        out[2] += (f" On the calendar it was \"{event.get('title')}\""
                   + (f", with {', '.join(event['attendees'])}" if event.get("attendees") else "") + ".")
    if notes.get("summary"):
        out += ["## Summary", notes["summary"], ""]
    for key, head in (("decisions", "Decisions"), ("open_questions", "Open questions"),
                      ("topics", "Topics"), ("people", "People")):
        if notes.get(key):
            out += [f"## {head}"] + [f"- {x}" for x in notes[key]] + [""]
    if notes.get("action_items"):
        out += ["## Action items"]
        for it in notes["action_items"]:
            tail = ", ".join(x for x in (it.get("owner"), it.get("due")) if x)
            out.append(f"- {it['text']}" + (f" ({tail})" if tail else ""))
        out.append("")
    out += ["## Transcript", transcript]
    return "\n".join(out)


def _save_knowledge(session_id: int, row: dict, notes: dict, transcript: str) -> dict:
    saved: dict = {"doc_id": None, "memory_ids": []}
    day = (row.get("started_at") or "")[:10]
    try:
        from ..memory import knowledge

        res = knowledge.ingest_document(
            f"Conversation #{session_id}: {notes.get('title') or 'untitled'} ({day})",
            document(row, notes, transcript), topic="conversations", origin="listen")
        if res.get("ok"):
            saved["doc_id"] = res.get("doc_id")
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: knowledge save failed: {exc}", file=sys.stderr)
    if os.environ.get("AANYA_NO_LEARN") == "1":
        return saved
    try:
        from ..memory import consolidate

        for fact in notes.get("facts") or []:
            mid, _ = consolidate._store_fact(None, {"type": "project", "content": fact, "confidence": 0.7,
                                                    "entities": notes.get("people") or []})
            if mid:
                saved["memory_ids"].append(mid)
                store.link_memory(mid, session_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: fact save failed: {exc}", file=sys.stderr)
    return saved


def forget_saved(saved: dict | None) -> None:
    """Remove what a conversation put into the corpus and memory."""
    s = saved or {}
    try:
        if s.get("doc_id"):
            from ..memory import knowledge

            knowledge.forget_doc(int(s["doc_id"]))
    except Exception:
        pass
    try:
        from ..memory import store as mem

        for mid in s.get("memory_ids") or []:
            mem.delete_memory(int(mid))
    except Exception:
        pass


# ── the audio, kept ───────────────────────────────────────────────────────

def join_audio(session_id: int) -> bool:
    """Join the pieces into one recording (both tracks mixed) and drop the
    pieces. Without ffmpeg, or if it fails, the pieces simply stay."""
    ff = shutil.which("ffmpeg")
    d = store.session_dir(session_id)
    if not ff or not d.is_dir():
        return False
    if (d / store.RECORDING).is_file():
        # Already joined: these pieces were cut FROM the recording (a redo).
        shutil.rmtree(d / _REDO_DIR, ignore_errors=True)
        return True
    # Every piece goes in at the moment it was recorded, not straight after the
    # one before it: the two tracks are cut at different pauses, so laying
    # each track end to end made them drift apart (and with speakers the
    # room's echo then sounded doubled and out of step).
    inputs: list[tuple[Path, int]] = []
    pieces: list[Path] = []
    for g in sorted(store.segments(session_id), key=lambda s: (s["start_ms"], s["source"])):
        f = d / g["file"] if g["file"] else None
        if not f or not f.is_file():
            continue
        pieces.append(f)
        heard = f
        if g["source"] == "mic":
            clean = f.with_name(f.name + _CLEAN_SUFFIX)
            if clean.is_file():
                heard = clean
        inputs.append((heard, max(0, int(g["start_ms"]))))
    if not inputs:
        return False
    out = d / store.RECORDING
    cmd = [ff, "-y", "-loglevel", "error"]
    chains = []
    for i, (f, at) in enumerate(inputs):
        cmd += ["-i", str(f)]
        chains.append(f"[{i}:a]aformat=channel_layouts=mono,aresample=48000,adelay={at}:all=1[a{i}]")
    chains.append("".join(f"[a{i}]" for i in range(len(inputs)))
                  + f"amix=inputs={len(inputs)}:duration=longest:normalize=0[mixed]")
    script = d / "join.filter"
    script.write_text(";\n".join(chains))
    cmd += ["-filter_complex_script", str(script), "-map", "[mixed]", "-ac", "1",
            "-c:a", "libopus", "-b:a", "32k", str(out)]
    try:
        ok = subprocess.run(cmd, cwd=str(d), capture_output=True, timeout=1800).returncode == 0
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: joining audio failed: {exc}", file=sys.stderr)
        ok = False
    script.unlink(missing_ok=True)
    ok = ok and out.is_file() and out.stat().st_size > 0
    for f in pieces:
        f.with_name(f.name + _CLEAN_SUFFIX).unlink(missing_ok=True)
        if ok:
            f.unlink(missing_ok=True)
    if not ok:
        out.unlink(missing_ok=True)
    return ok


_REDO_DIR = "redo"


def redo_from_recording(session_id: int) -> bool:
    """Transcribe a finished conversation again from its kept recording. The
    two tracks are one by then, so the result has no You / Others labels."""
    ff = shutil.which("ffmpeg")
    d = store.session_dir(session_id)
    rec = d / store.RECORDING
    if not ff or not rec.is_file():
        return False
    parts = d / _REDO_DIR
    shutil.rmtree(parts, ignore_errors=True)
    parts.mkdir(parents=True)
    cmd = [ff, "-y", "-loglevel", "error", "-i", str(rec), "-f", "segment", "-segment_time", "60",
           "-c:a", "libopus", "-b:a", "32k", str(parts / "part-%05d.webm")]
    try:
        if subprocess.run(cmd, capture_output=True, timeout=1800).returncode != 0:
            return False
    except Exception:  # noqa: BLE001
        return False
    files = sorted(parts.glob("part-*.webm"))
    if not files:
        return False
    store.clear_segments(session_id)
    for i, f in enumerate(files):
        seg_id = store.add_segment(session_id, "mic", i, start_ms=i * 60_000, duration_ms=60_000,
                                   silent=False, file=f"{_REDO_DIR}/{f.name}")
        if seg_id and seg_id > 0:
            submit_segment(seg_id)
    return True


# ── when listening stops ──────────────────────────────────────────────────

def finalize(session_id: int) -> None:
    row = store.get(session_id)
    if row is None:
        return
    store.update(session_id, status=store.PROCESSING, stage="finishing the transcript", error=None, ended_at="now")
    # A piece left pending by a restart has no worker any more: start it again.
    for seg in store.segments(session_id):
        if seg["status"] == "pending":
            submit_segment(seg["id"])
    deadline = time.monotonic() + _WAIT_FOR_PIECES_S
    while time.monotonic() < deadline and progress(session_id)["waiting"]:
        time.sleep(1.0)
    rows = lines(session_id, fix=False)
    transcript = render(rows)
    if not transcript.strip():
        prog = progress(session_id)
        join_audio(session_id)
        if prog["failed"]:
            store.update(session_id, status=store.FAILED, stage="",
                         error="The audio could not be turned into text. It is kept, so you can try again.")
        else:
            store.update(session_id, status=store.READY, stage="", transcript="",
                         title=row.get("title") or "Nothing was said",
                         summary="aanya listened, but nobody spoke.", notes={})
        return
    store.update(session_id, stage="writing notes", transcript=transcript)
    fixes = find_corrections(transcript)
    if fixes:
        transcript = apply_corrections(transcript, fixes)
        store.update(session_id, transcript=transcript)
    forget_saved(row.get("saved"))  # a second run replaces what the first one saved
    row = store.get(session_id) or row
    event = None
    try:
        from . import calendar as _calendar

        event = _calendar.match(row.get("started_at"), row.get("ended_at"))
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: calendar match failed: {exc}", file=sys.stderr)
    notes = write_notes(transcript, row.get("title") or "", event)
    notes["corrections"] = fixes
    if event:
        notes["calendar"] = event
    title = row.get("title") or (event or {}).get("title") or notes.get("title") or \
        ("Conversation on " + _dt.datetime.now().strftime("%d %b, %H:%M"))
    notes["title"] = title
    row = store.get(session_id) or row
    saved = _save_knowledge(session_id, row, notes, transcript)
    store.update(session_id, stage="saving the audio")
    join_audio(session_id)
    store.update(session_id, status=store.READY, stage="", title=title, summary=notes.get("summary") or "",
                 notes=notes, saved=saved)


def start_finalize(session_id: int, user_id=None) -> threading.Thread:
    uid = user_id if user_id is not None else user_scope.current_user_id()

    def run() -> None:
        from .. import busy_marker

        busy_marker.enter()
        try:
            with user_scope.acting_as(uid):
                try:
                    finalize(session_id)
                except Exception as exc:  # noqa: BLE001
                    print(f"[listen] warning: finalize {session_id} failed: {exc}", file=sys.stderr)
                    store.update(session_id, status=store.FAILED, stage="",
                                 error="Something went wrong while writing the notes. Try again.")
        finally:
            busy_marker.leave()

    t = threading.Thread(target=run, name=f"listen-{session_id}", daemon=True)
    t.start()
    return t


def resume_unfinished() -> int:
    """Finish every conversation a restart or a lost app left half done."""
    todo = store.unfinished()
    for sid, uid in todo:
        start_finalize(sid, uid)
    return len(todo)
