"""/listen/sessions — the desktop app uploads a conversation piece by piece;
the person reads, plays back, renames and deletes what aanya heard.

Included in server.py with the same bearer-auth dependency as the chat API
routes; the auth middleware binds the caller, so every store call here is
scoped to that person.
"""
from __future__ import annotations

import os
import re

from fastapi import APIRouter, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import process, store

router = APIRouter()

_CHUNK = 1024 * 1024


def _max_piece_bytes() -> int:
    try:
        return int(float(os.environ.get("AANYA_LISTEN_MAX_PIECE_MB") or 20) * 1024 * 1024)
    except ValueError:
        return 20 * 1024 * 1024


def has_audio(session_id: int) -> bool:
    return (store.session_dir(session_id) / store.RECORDING).is_file()


def public(row: dict, *, full: bool) -> dict:
    out = {k: row.get(k) for k in ("id", "title", "status", "stage", "error", "device", "started_at",
                                   "ended_at", "duration_ms", "summary", "notes", "updated_at")}
    out["has_audio"] = has_audio(row["id"])
    notes = row.get("notes") or {}
    out["people"] = list((notes.get("calendar") or {}).get("attendees") or notes.get("people") or [])[:12]
    out["kind"] = notes.get("kind") or ""
    if full:
        out["lines"] = process.lines(row["id"])
        out["progress"] = process.progress(row["id"])
    return out


class StartBody(BaseModel):
    title: str = ""
    device: str = ""


class TitleBody(BaseModel):
    title: str


def _own(session_id: int) -> dict:
    row = store.get(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such conversation")
    return row


@router.post("/listen/sessions")
def start_session(body: StartBody) -> dict:
    title = re.sub(r"\s+", " ", body.title or "").strip()[:200]
    sid = store.create(title, body.device)
    if sid is None:
        raise HTTPException(status_code=503, detail="listening is unavailable (database not reachable)")
    store.session_dir(sid).mkdir(parents=True, exist_ok=True)
    return {"id": sid, "status": store.LISTENING}


@router.post("/listen/sessions/{session_id}/segments")
async def upload_segment(
    session_id: int,
    audio: UploadFile = File(...),
    source: str = Form(...),
    seq: int = Form(...),
    start_ms: int = Form(0),
    duration_ms: int = Form(0),
    silent: bool = Form(False),
) -> dict:
    row = _own(session_id)
    if source not in store.SOURCES:
        raise HTTPException(status_code=400, detail="source must be mic or system")
    if row["status"] not in (store.LISTENING, store.PROCESSING):
        raise HTTPException(status_code=409, detail="this conversation has already ended")
    d = store.session_dir(session_id)
    d.mkdir(parents=True, exist_ok=True)
    name = f"{source}-{int(seq):05d}.webm"
    tmp = d / (name + ".part")
    n, cap = 0, _max_piece_bytes()
    try:
        with open(tmp, "wb") as fh:
            while True:
                chunk = await audio.read(_CHUNK)
                if not chunk:
                    break
                n += len(chunk)
                if n > cap:
                    raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                                        detail="this piece of audio is too large")
                fh.write(chunk)
    except HTTPException:
        tmp.unlink(missing_ok=True)
        raise
    seg_id = store.add_segment(session_id, source, seq, start_ms=start_ms, duration_ms=duration_ms,
                               silent=silent or n == 0, file=name)
    if seg_id is None:
        tmp.unlink(missing_ok=True)
        raise HTTPException(status_code=503, detail="listening is unavailable (database not reachable)")
    if seg_id < 0:   # the same piece again (a retry): keep the first copy
        tmp.unlink(missing_ok=True)
        return {"id": -seg_id, "duplicate": True}
    tmp.replace(d / name)
    if not (silent or n == 0):
        process.submit_segment(seg_id)
    return {"id": seg_id, "duplicate": False}


@router.post("/listen/sessions/{session_id}/finish")
def finish_session(session_id: int) -> dict:
    row = _own(session_id)
    if row["status"] == store.LISTENING:
        store.update(session_id, status=store.PROCESSING, stage="finishing the transcript", ended_at="now")
        process.start_finalize(session_id)
    return {"id": session_id, "status": store.PROCESSING if row["status"] == store.LISTENING else row["status"]}


@router.post("/listen/sessions/{session_id}/reprocess")
def reprocess_session(session_id: int) -> dict:
    row = _own(session_id)
    if row["status"] == store.LISTENING:
        raise HTTPException(status_code=409, detail="still listening")
    d = store.session_dir(session_id)
    have_pieces = any((d / s["file"]).is_file() for s in store.segments(session_id) if s["file"])
    if have_pieces:
        for seg_id in store.retry_failed(session_id):
            process.submit_segment(seg_id)
    elif not process.redo_from_recording(session_id):
        raise HTTPException(status_code=410, detail="the audio for this conversation is gone")
    store.update(session_id, status=store.PROCESSING, stage="finishing the transcript", error=None)
    process.start_finalize(session_id)
    return {"id": session_id, "status": store.PROCESSING}


_STALE_S = 20 * 60


def _finish_if_abandoned(row: dict) -> dict:
    """A conversation still marked listening with no audio for a long while:
    the app quit or lost its connection. Write its notes from what arrived."""
    if row.get("status") != store.LISTENING:
        return row
    import datetime as dt

    try:
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(row["updated_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return row
    if age < _STALE_S:
        return row
    store.update(row["id"], status=store.PROCESSING, stage="finishing the transcript", ended_at="now")
    process.start_finalize(row["id"])
    return store.get(row["id"]) or row


def _when(value: str | None, name: str):
    if not value:
        return None
    import datetime as dt

    try:
        d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} must be a date or date and time (ISO 8601)")
    return d if d.tzinfo else d.astimezone()


@router.get("/listen/sessions")
def list_sessions(limit: int = 100, since: str | None = None, until: str | None = None,
                  q: str | None = None) -> dict:
    """Newest first. ``since`` / ``until`` are ISO times bounding when the
    conversation started ([since, until)); ``q`` searches what was said."""
    rows = store.list_sessions(limit, since=_when(since, "since"), until=_when(until, "until"), query=q)
    return {"sessions": [public(_finish_if_abandoned(r), full=False) for r in rows]}


@router.get("/listen/sessions/{session_id}")
def get_session(session_id: int) -> dict:
    return public(_own(session_id), full=True)


@router.patch("/listen/sessions/{session_id}")
def rename_session(session_id: int, body: TitleBody) -> dict:
    _own(session_id)
    title = re.sub(r"\s+", " ", body.title or "").strip()[:200]
    if not title:
        raise HTTPException(status_code=400, detail="a name is needed")
    store.update(session_id, title=title)
    return public(_own(session_id), full=False)


@router.get("/listen/sessions/{session_id}/audio")
def session_audio(session_id: int):
    _own(session_id)
    path = store.session_dir(session_id) / store.RECORDING
    if not path.is_file():
        raise HTTPException(status_code=404, detail="no recording is kept for this conversation")
    return FileResponse(str(path), media_type="audio/webm", content_disposition_type="inline")


@router.delete("/listen/sessions/{session_id}")
def delete_session(session_id: int) -> dict:
    row = _own(session_id)
    process.forget_saved(row.get("saved"))
    if not store.delete(session_id):
        raise HTTPException(status_code=404, detail="no such conversation")
    return {"deleted": True, "id": session_id}
