"""Background processing of one uploaded learn session.

  1. privacy-scrub the event log (and overwrite the stored copy with it)
  2. transcribe the narration with timestamps (Apple on-device when
     VOICE_STT_ENGINE=apple and available, else whisper-1 segments)
  3. merge events + narration into one timeline, pick <= 40 keyframes
  4. pull just those frames from the video with ffmpeg (downscaled JPEG)
  5. one vision call per chunk of frames (+ a merge call if several)
  6. write the knowledge into site_memory / app_memory / workflows / memory
  7. delete the raw video/audio unless AANYA_LEARN_KEEP_RAW=1

Runs on a daemon thread (start_background); the upload request returns at once.
The run is bound to the uploading user's identity and holds the reload busy
marker so a dev auto-reload does not kill it halfway.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from .. import user_scope
from . import extract as _extract
from . import ground as _ground
from . import persist as _persist
from . import privacy, store, timeline

VIDEO = "screen.mp4"
AUDIO = "audio.m4a"
EVENTS = "events.jsonl"
META = "meta.json"
FRAME_EDGE = 1280
MIN_ACTIONS_WITHOUT_NARRATION = 3


def _log(msg: str) -> None:
    print(f"[learn] {msg}", file=sys.stderr, flush=True)


def _keep_raw() -> bool:
    return (os.environ.get("AANYA_LEARN_KEEP_RAW") or "").strip().lower() in ("1", "true", "yes", "on")


def _ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def _duration_ms(path: Path) -> int:
    probe = shutil.which("ffprobe")
    if not probe or not path.exists():
        return 0
    out = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, timeout=30)
    try:
        return int(float(out.stdout.strip()) * 1000)
    except ValueError:
        return 0


def _has_audio(path: Path) -> bool:
    probe = shutil.which("ffprobe")
    if not probe or not path.exists():
        return False
    out = subprocess.run([probe, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=30)
    return bool(out.stdout.strip())


def _extract_wav(src: Path, dst: Path) -> bool:
    ff = _ffmpeg()
    if not ff or not src.exists():
        return False
    out = subprocess.run([ff, "-loglevel", "error", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
                          "-c:a", "pcm_s16le", str(dst)], capture_output=True, text=True, timeout=600)
    return out.returncode == 0 and dst.exists() and dst.stat().st_size > 1000


def transcribe(wav: Path) -> list[dict]:
    """Timestamped narration segments [{start, end, text}] in seconds; [] if none."""
    engine = (os.environ.get("VOICE_STT_ENGINE") or "").strip().lower()
    if engine == "apple":
        try:
            from ..voice import stt_apple

            segs = stt_apple.transcribe_segments(str(wav))
            if segs is not None:
                return segs
        except Exception as exc:
            _log(f"Apple transcription failed: {exc}")
    if not os.environ.get("OPENAI_API_KEY"):
        _log("no transcription engine available; narration skipped")
        return []
    from openai import OpenAI

    client = OpenAI()
    with open(wav, "rb") as fh:
        res = client.audio.transcriptions.create(
            model="whisper-1", file=fh, response_format="verbose_json",
            language=(os.environ.get("VOICE_STT_LANGUAGE") or "en").strip() or None,
        )
    from .. import metering

    metering.record_speech(res)
    out = []
    for seg in getattr(res, "segments", None) or []:
        d = seg if isinstance(seg, dict) else getattr(seg, "__dict__", {}) or {}
        text = str(d.get("text") or getattr(seg, "text", "") or "").strip()
        if not text or float(d.get("no_speech_prob") or 0) > 0.6:
            continue
        out.append({"start": float(d.get("start") or getattr(seg, "start", 0) or 0),
                    "end": float(d.get("end") or getattr(seg, "end", 0) or 0), "text": text})
    return out


def grab_frames(video: Path, frames: list[dict], out_dir: Path) -> dict[int, str]:
    """{t_ms: base64 jpeg} for each requested moment that ffmpeg could read."""
    ff = _ffmpeg()
    if not ff or not video.exists():
        return {}
    out_dir.mkdir(parents=True, exist_ok=True)
    result: dict[int, str] = {}
    for f in frames:
        t = f["t_ms"]
        dst = out_dir / f"{t:08d}.jpg"
        proc = subprocess.run(
            [ff, "-loglevel", "error", "-y", "-ss", f"{t / 1000:.3f}", "-i", str(video), "-frames:v", "1",
             "-vf", f"scale='min({FRAME_EDGE},iw)':-2", "-q:v", "5", str(dst)],
            capture_output=True, text=True, timeout=60)
        if proc.returncode == 0 and dst.exists() and dst.stat().st_size > 0:
            result[t] = base64.b64encode(dst.read_bytes()).decode("ascii")
    return result


def _saved_frames(frames_dir: Path) -> dict[int, str]:
    """{t_ms: base64 jpeg} from the keyframes a previous run kept on disk."""
    out: dict[int, str] = {}
    if not frames_dir.is_dir():
        return out
    for f in sorted(frames_dir.glob("*.jpg")):
        try:
            out[int(f.stem)] = base64.b64encode(f.read_bytes()).decode("ascii")
        except (ValueError, OSError):
            continue
    return out


def process_session(session_id: int, *, provider=None) -> dict | None:
    """Run the whole pipeline synchronously. Returns the stored knowledge or None."""
    d = store.session_dir(session_id)
    meta = {}
    try:
        meta = json.loads((d / META).read_text())
    except Exception:
        pass
    topic = str(meta.get("topic") or "")
    try:
        store.update(session_id, status="processing", stage="reading the recording")
        raw_events = timeline.parse_events((d / EVENTS).read_bytes() if (d / EVENTS).exists() else b"")
        events = privacy.scrub_events(raw_events)
        with open(d / EVENTS, "w") as fh:  # never keep the unscrubbed log
            for ev in events:
                fh.write(json.dumps(ev) + "\n")

        # A re-learn replaces what this session taught before.
        previous = (store.get(session_id) or {}).get("knowledge")
        if previous:
            _persist.unlearn(previous)

        video = d / VIDEO
        audio_src = d / AUDIO if (d / AUDIO).exists() else (video if _has_audio(video) else None)
        segments: list[dict] = []
        if audio_src is None and (d / "narration.json").exists():
            # Re-learning after the raw recording was deleted: reuse the
            # narration already transcribed for it.
            try:
                segments = json.loads((d / "narration.json").read_text()) or []
            except Exception:
                segments = []
        elif audio_src is not None:
            store.update(session_id, stage="transcribing your narration")
            wav = d / "narration.wav"
            if _extract_wav(audio_src, wav):
                segments = transcribe(wav)
                wav.unlink(missing_ok=True)
        (d / "narration.json").write_text(json.dumps(segments))

        duration = int(meta.get("duration_ms") or 0) or _duration_ms(video)
        actions = sum(1 for e in events if e.get("type") in ("click", "typed", "url", "shortcut", "key"))
        if not segments and actions < MIN_ACTIONS_WITHOUT_NARRATION:
            # Nothing was demonstrated: a model shown an idle screen will still
            # "find" something, and saving that would teach aanya noise.
            store.update(session_id, status="failed", stage="",
                         error=("Nothing to learn: no narration was heard and almost nothing was clicked "
                                "or typed. Try again and talk her through it as you go."))
            if not _keep_raw():
                for name in (VIDEO, AUDIO):
                    (d / name).unlink(missing_ok=True)
            return None
        items = timeline.merge(events, segments)
        frames = timeline.select_keyframes(items, duration)
        store.update(session_id, stage=f"looking at {len(frames)} key moments")
        images = grab_frames(video, frames, d / "keyframes") if video.exists() else _saved_frames(d / "keyframes")
        if not video.exists():
            frames = [f for f in frames if f["t_ms"] in images] or [
                {"t_ms": t, "reason": "saved keyframe"} for t in sorted(images)]
        chunk_list = timeline.chunks(items, [f for f in frames if f["t_ms"] in images])
        (d / "timeline.txt").write_text(timeline.render(items))

        # Learn-time references: if the narration told aanya to consult a file,
        # codebase or URL ("to understand this better, refer to ..."), read it
        # NOW and feed it into understanding — it informs the lesson but never
        # becomes a step repeated on every run.
        references_block = ""
        try:
            from . import references as _references
            narration_text = " ".join(seg.get("text", "") for seg in segments)
            refs = _references.detect(narration_text)
            if refs:
                store.update(session_id, stage=f"reading the {len(refs)} thing(s) you referred me to")
                gathered = _references.gather(refs)
                references_block = _references.render(gathered)
                knowledge_refs = [{"raw": g["raw"], "kind": g["kind"], "ok": bool(g.get("ok"))}
                                  for g in gathered]
            else:
                knowledge_refs = []
        except Exception as exc:
            _log(f"session {session_id}: reference gathering failed (non-fatal): {exc}")
            knowledge_refs = []

        store.update(session_id, stage="working out what you taught")
        knowledge = _extract.extract(chunk_list, images, topic=topic, provider=provider,
                                     references=references_block)
        # Addresses are checked against what the browser actually visited.
        knowledge = _ground.ground(knowledge, events)
        store.update(session_id, stage="saving what was learned")
        saved = _persist.persist(knowledge, session_id=session_id)
        knowledge["saved"] = saved
        if knowledge_refs:
            knowledge["references"] = knowledge_refs
        knowledge["narration_segments"] = len(segments)
        knowledge["keyframes"] = len(images)
        store.update(session_id, status="learned", stage="", title=knowledge.get("title") or topic,
                     summary=knowledge.get("summary") or "", knowledge=knowledge, error=None)
        if not _keep_raw():
            for name in (VIDEO, AUDIO):
                (d / name).unlink(missing_ok=True)
        _log(f"session {session_id} learned: {saved}")
        return knowledge
    except Exception as exc:
        _log(f"session {session_id} failed: {type(exc).__name__}: {exc}")
        store.update(session_id, status="failed", stage="", error=f"{type(exc).__name__}: {str(exc)[:400]}")
        return None


def start_background(session_id: int, user_id=None) -> threading.Thread:
    uid = user_id if user_id is not None else user_scope.current_user_id()

    def run() -> None:
        from .. import busy_marker

        busy_marker.enter()
        try:
            with user_scope.acting_as(uid):
                process_session(session_id)
        finally:
            busy_marker.leave()

    t = threading.Thread(target=run, name=f"learn-{session_id}", daemon=True)
    t.start()
    return t


def _merge_knowledge(base: dict, add: dict) -> dict:
    """Fold a re-teach (``add``) into the original (``base``), the way a person
    would combine two lessons about the same thing: keep everything, let the
    newer teaching win where they overlap. The runnable workflows/landmarks are
    ALREADY consolidated on disk by the save-time supersede logic; this merges
    the human-readable record so the parent session reflects both recordings."""
    base, add = base or {}, add or {}

    def _union_by(key_list_a, key_list_b, keyfn, mergefn):
        out, index = [], {}
        for item in list(key_list_a or []) + list(key_list_b or []):
            k = keyfn(item)
            if k in index:
                mergefn(index[k], item)
            else:
                index[k] = dict(item)
                out.append(index[k])
        return out

    def _merge_site(dst, src):
        notes = {n.get("note") for n in dst.get("landmarks", [])}
        dst["landmarks"] = list(dst.get("landmarks", [])) + [
            lm for lm in src.get("landmarks", []) if lm.get("note") not in notes]

    def _merge_app(dst, src):
        notes = {n.get("note") for n in dst.get("notes", [])}
        dst["notes"] = list(dst.get("notes", [])) + [
            n for n in src.get("notes", []) if n.get("note") not in notes]

    sites = _union_by(base.get("sites"), add.get("sites"), lambda s: (s.get("host") or "").lower(), _merge_site)
    apps = _union_by(base.get("apps"), add.get("apps"), lambda a: (a.get("app") or "").lower(), _merge_app)

    # procedures: the newer (add) version of a same-titled procedure wins
    procs, seen = [], {}
    for proc in list(add.get("procedures") or []) + list(base.get("procedures") or []):
        k = (proc.get("title") or "").strip().lower()
        if k and k not in seen:
            seen[k] = True
            procs.append(proc)

    facts = list(dict.fromkeys((base.get("facts") or []) + (add.get("facts") or [])))
    summary = base.get("summary") or ""
    if add.get("summary") and add["summary"] not in summary:
        summary = (summary + " Also taught: " + add["summary"]).strip()
    saved = {
        "workflows": (base.get("saved") or {}).get("workflows", []) + (add.get("saved") or {}).get("workflows", []),
        "memory_ids": list(dict.fromkeys(
            ((base.get("saved") or {}).get("memory_ids") or []) + ((add.get("saved") or {}).get("memory_ids") or []))),
    }
    refs = (base.get("references") or []) + (add.get("references") or [])
    return {
        "title": base.get("title") or add.get("title") or "Learned session",
        "summary": summary[:1600],
        "topic": base.get("topic") or add.get("topic") or "",
        "sites": sites, "apps": apps, "procedures": procs, "facts": facts[:30],
        "saved": saved, "references": refs,
    }


def process_extend(parent_id: int, child_id: int, *, provider=None) -> dict | None:
    """Process a re-teach recording (``child_id``) and fold it into the original
    session (``parent_id``). The child persists its own knowledge first — so the
    save-time supersede/merge logic updates the live workflows and landmarks —
    then we merge the human-readable record into the parent and drop the child
    row. The UI watches the PARENT go processing -> learned the whole time."""
    try:
        child_knowledge = process_session(child_id, provider=provider)
        parent = store.get(parent_id) or {}
        if child_knowledge is None:
            # The re-teach itself failed; leave the original exactly as it was,
            # just surface why. (process_session already recorded the detail on
            # the child, which we're about to delete, so copy it up.)
            child = store.get(child_id) or {}
            store.update(parent_id, status="learned", stage="",
                         error=f"Re-teach didn't add anything: {child.get('error') or 'nothing new was learned'}")
            return None
        merged = _merge_knowledge(parent.get("knowledge") or {}, child_knowledge)
        store.update(parent_id, status="learned", stage="",
                     title=merged.get("title") or parent.get("title") or "",
                     summary=merged.get("summary") or "", knowledge=merged, error=None)
        _log(f"extend: folded session {child_id} into {parent_id}")
        return merged
    except Exception as exc:
        _log(f"extend {child_id}->{parent_id} failed: {type(exc).__name__}: {exc}")
        store.update(parent_id, status="learned", stage="",
                     error=f"Re-teach failed: {type(exc).__name__}: {str(exc)[:200]}")
        return None
    finally:
        # The child's artifacts are the live, merged ones — delete only the row
        # and its bundle, never unlearn.
        store.delete(child_id)


def start_extend(parent_id: int, child_id: int, user_id=None) -> threading.Thread:
    uid = user_id if user_id is not None else user_scope.current_user_id()

    def run() -> None:
        from .. import busy_marker

        busy_marker.enter()
        try:
            with user_scope.acting_as(uid):
                process_extend(parent_id, child_id)
        finally:
            busy_marker.leave()

    t = threading.Thread(target=run, name=f"learn-extend-{child_id}", daemon=True)
    t.start()
    return t
