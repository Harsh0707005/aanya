"""/learn/sessions — upload a teaching recording, see what was learned, delete it.

Included in server.py with the same bearer-auth dependency as the chat API routes;
the auth middleware binds the caller, so every store call here is scoped to
that user (learn/store.py uses user_scope.scope_clause).
"""
from __future__ import annotations

import json
import os
import re

from fastapi import APIRouter, File, Form, HTTPException, UploadFile, status

from . import process, store

router = APIRouter()

_CHUNK = 1024 * 1024


def _max_bytes() -> int:
    try:
        return int(float(os.environ.get("AANYA_LEARN_MAX_UPLOAD_MB") or 1024) * 1024 * 1024)
    except ValueError:
        return 1024 * 1024 * 1024


async def _save(upload: UploadFile, dst, budget: list[int]) -> int:
    n = 0
    with open(dst, "wb") as fh:
        while True:
            chunk = await upload.read(_CHUNK)
            if not chunk:
                break
            n += len(chunk)
            budget[0] -= len(chunk)
            if budget[0] < 0:
                raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                                    detail="recording is larger than AANYA_LEARN_MAX_UPLOAD_MB")
            fh.write(chunk)
    return n


def _public(row: dict, *, full: bool) -> dict:
    out = {k: row.get(k) for k in ("id", "topic", "title", "status", "stage", "error", "summary",
                                   "duration_ms", "event_count", "device", "created_at", "updated_at")}
    k = row.get("knowledge") or {}
    out["procedures"] = [p.get("title") for p in (k.get("procedures") or [])]
    out["saved"] = k.get("saved")
    if full:
        out["knowledge"] = k
    return out


@router.post("/learn/sessions")
async def upload_session(
    events: UploadFile = File(...),
    video: UploadFile | None = File(None),
    audio: UploadFile | None = File(None),
    topic: str = Form(""),
    meta: str = Form("{}"),
    device: str = Form(""),
) -> dict:
    try:
        meta_d = json.loads(meta or "{}")
        if not isinstance(meta_d, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="meta must be a JSON object")
    topic = re.sub(r"\s+", " ", topic or str(meta_d.get("topic") or "")).strip()[:200]
    meta_d["topic"] = topic
    sid = store.create(topic, duration_ms=int(meta_d.get("duration_ms") or 0),
                       event_count=int(meta_d.get("event_count") or 0), device=device)
    if sid is None:
        raise HTTPException(status_code=503, detail="learn store unavailable (database not reachable)")
    d = store.session_dir(sid)
    d.mkdir(parents=True, exist_ok=True)
    budget = [_max_bytes()]
    try:
        await _save(events, d / process.EVENTS, budget)
        if video is not None:
            await _save(video, d / process.VIDEO, budget)
        if audio is not None:
            await _save(audio, d / process.AUDIO, budget)
        (d / process.META).write_text(json.dumps(meta_d))
    except HTTPException:
        store.delete(sid)
        raise
    store.update(sid, status="processing", stage="queued")
    process.start_background(sid)
    return {"id": sid, "status": "processing"}


@router.get("/learn/sessions")
def list_sessions(limit: int = 50) -> dict:
    return {"sessions": [_public(r, full=False) for r in store.list_sessions(limit)]}


@router.get("/learn/sessions/{session_id}")
def get_session(session_id: int) -> dict:
    row = store.get(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such learn session")
    return _public(row, full=True)


@router.delete("/learn/sessions/{session_id}")
def delete_session(session_id: int) -> dict:
    if not store.delete(session_id):
        raise HTTPException(status_code=404, detail="no such learn session")
    return {"deleted": True, "id": session_id}


@router.post("/learn/sessions/{session_id}/reprocess")
def reprocess_session(session_id: int) -> dict:
    row = store.get(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such learn session")
    if row.get("status") == "processing" and not store.is_orphaned(row):
        raise HTTPException(status_code=409, detail="already processing")
    if not (store.session_dir(session_id) / process.EVENTS).exists():
        raise HTTPException(status_code=410, detail="the recording for this session is gone")
    store.update(session_id, status="processing", stage="queued", error=None)
    process.start_background(session_id)
    return {"id": session_id, "status": "processing"}

@router.post("/learn/sessions/{session_id}/extend")
async def extend_session(
    session_id: int,
    events: UploadFile = File(...),
    video: UploadFile | None = File(None),
    audio: UploadFile | None = File(None),
    meta: str = Form("{}"),
    device: str = Form(""),
) -> dict:
    """Re-teach / extend an existing session: record MORE and merge it into the
    original. The new recording is a child row that gets folded into the parent
    and deleted; the parent is what stays visible and flips processing ->
    learned while this runs."""
    parent = store.get(session_id)
    if parent is None:
        raise HTTPException(status_code=404, detail="no such learn session")
    if parent.get("status") == "processing" and not store.is_orphaned(parent):
        raise HTTPException(status_code=409, detail="that session is already processing")
    try:
        meta_d = json.loads(meta or "{}")
        if not isinstance(meta_d, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="meta must be a JSON object")
    topic = (parent.get("topic") or parent.get("title") or "")[:200]
    meta_d["topic"] = topic
    child = store.create(topic, duration_ms=int(meta_d.get("duration_ms") or 0),
                         event_count=int(meta_d.get("event_count") or 0), device=device,
                         extends_session_id=session_id)
    if child is None:
        raise HTTPException(status_code=503, detail="learn store unavailable (database not reachable)")
    d = store.session_dir(child)
    d.mkdir(parents=True, exist_ok=True)
    budget = [_max_bytes()]
    try:
        await _save(events, d / process.EVENTS, budget)
        if video is not None:
            await _save(video, d / process.VIDEO, budget)
        if audio is not None:
            await _save(audio, d / process.AUDIO, budget)
        (d / process.META).write_text(json.dumps(meta_d))
    except HTTPException:
        store.delete(child)
        raise
    # Parent shows "processing" to the UI for the whole fold.
    store.update(session_id, status="processing", stage="re-teaching")
    store.update(child, status="processing", stage="queued")
    process.start_extend(session_id, child)
    return {"id": session_id, "child_id": child, "status": "processing"}
