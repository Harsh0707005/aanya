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


def transcribe_file(path: Path, *, prompt: str = "") -> list[dict]:
    """[{start_ms, end_ms, text}] for one audio file, times relative to its start."""
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("transcription is not set up on this server")
    from openai import OpenAI

    options: dict = {}
    if prompt:
        options["prompt"] = prompt[-800:]
    if _language():
        options["language"] = _language()
    with open(path, "rb") as fh:
        result = OpenAI(api_key=api_key).audio.transcriptions.create(
            model=_MODEL, file=(path.name, fh, "audio/webm"), response_format="verbose_json", **options)
    segs = getattr(result, "segments", None) or []
    out: list[dict] = []
    for s in segs:
        get = (lambda k, d=None: s.get(k, d)) if isinstance(s, dict) else (lambda k, d=None: getattr(s, k, d))
        text = str(get("text") or "").strip()
        nsp = float(get("no_speech_prob") or 0.0)
        logprob = float(get("avg_logprob") or 0.0)
        # A line is noise only when the model is ALSO unsure of the words.
        # no_speech alone is not evidence: real speech after eight seconds of
        # silence came back at no_speech 0.61 with avg_logprob -0.25, and
        # dropping it lost fifteen seconds of a real conversation. Measured
        # noise: " you" at 0.45 / -2.44, " Thank you." at 0.80 / -0.87.
        if not text or logprob < -1.0 or (nsp > _NO_SPEECH and logprob < -0.5):
            continue
        if _HALLUCINATIONS.match(text):
            continue
        out.append({"start_ms": int(float(get("start") or 0) * 1000),
                    "end_ms": int(float(get("end") or 0) * 1000), "text": text})
    if not segs:
        text = str(getattr(result, "text", "") or "").strip()
        if text and not _HALLUCINATIONS.match(text):
            out.append({"start_ms": 0, "end_ms": 0, "text": text})
    return out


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


def _transcribe_segment(segment_id: int) -> None:
    seg = store.segment(segment_id)
    if seg is None or seg["status"] != "pending":
        return
    path = store.session_dir(seg["session_id"]) / seg["file"]
    try:
        prompt = _hint(seg["session_id"], seg["source"])
        raw = clean_lines(transcribe_file(path, prompt=prompt), prompt)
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


def lines(session_id: int) -> list[dict]:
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
    merged: list[dict] = []
    for ln in out:
        prev = merged[-1] if merged else None
        if prev and prev["who"] == ln["who"] and ln["start_ms"] - prev["end_ms"] < 2500 \
                and len(prev["text"]) < 600:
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


def write_notes(transcript: str, title_hint: str = "") -> dict:
    from ..providers.base import Message

    body = transcript if len(transcript) <= _MAX_NOTE_CHARS else _condense(transcript)
    ask = (f"The person called this conversation: {title_hint}\n\n" if title_hint else "") + body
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
    tracks = []
    for source in store.SOURCES:
        files = [d / s["file"] for s in sorted(store.segments(session_id), key=lambda s: s["seq"])
                 if s["source"] == source and s["file"] and (d / s["file"]).is_file()]
        if not files:
            continue
        lst = d / f"{source}.txt"
        lst.write_text("".join(f"file '{f.name}'\n" for f in files))
        tracks.append((lst, files))
    if not tracks:
        return False
    out = d / store.RECORDING
    cmd = [ff, "-y", "-loglevel", "error"]
    for lst, _ in tracks:
        cmd += ["-f", "concat", "-safe", "0", "-i", str(lst)]
    if len(tracks) > 1:
        cmd += ["-filter_complex", f"amix=inputs={len(tracks)}:duration=longest:normalize=0"]
    cmd += ["-ac", "1", "-c:a", "libopus", "-b:a", "32k", str(out)]
    try:
        ok = subprocess.run(cmd, cwd=str(d), capture_output=True, timeout=1800).returncode == 0
    except Exception as exc:  # noqa: BLE001
        print(f"[listen] warning: joining audio failed: {exc}", file=sys.stderr)
        ok = False
    ok = ok and out.is_file() and out.stat().st_size > 0
    for lst, files in tracks:
        lst.unlink(missing_ok=True)
        if ok:
            for f in files:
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
    rows = lines(session_id)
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
    forget_saved(row.get("saved"))  # a second run replaces what the first one saved
    notes = write_notes(transcript, row.get("title") or "")
    title = row.get("title") or notes.get("title") or \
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
