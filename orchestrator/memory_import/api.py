"""/memory/imports: bring memory over from another assistant.

Mounted in server.py behind the same bearer auth as the rest of /memory, so
every store call is scoped to the caller. Caddy already routes /memory*.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from . import process, store
from .prompts import TRANSFER_PROMPT

router = APIRouter()

_CHUNK = 1024 * 1024
_ALLOWED = (".zip", ".json", ".txt", ".md")
_MAX_TEXT = 600_000


def _max_bytes() -> int:
    try:
        return int(float(os.environ.get("AANYA_IMPORT_MAX_UPLOAD_MB") or 2048) * 1024 * 1024)
    except ValueError:
        return 2048 * 1024 * 1024


def _source(value: str) -> str:
    v = (value or "").strip().lower()
    if v not in store.SOURCES:
        raise HTTPException(status_code=400, detail="source must be chatgpt, claude or other")
    return v


def public(row: dict) -> dict:
    out = {k: row.get(k) for k in ("id", "source", "kind", "filename", "status", "stage", "parts_done",
                                   "parts_total", "conversations", "skipped", "found", "saved", "recent",
                                   "error", "task_id", "created_at", "updated_at", "finished_at")}
    out["name"] = process.origin_label(row)
    if store.is_orphaned(row):
        out["status"], out["stage"], out["error"] = "failed", "", store.INTERRUPTED
    out["can_retry"] = out["status"] == "failed" and process.upload_path(row["id"]) is not None
    # needs_you: the fetch in her browser hit something only the person can do.
    # `message` is the one sentence to show them; they can let her try again.
    out["message"] = row.get("error") if out["status"] == process.NEEDS_YOU else None
    if out["status"] == process.NEEDS_YOU:
        out["error"] = None
    out["can_fetch_again"] = out["status"] == process.NEEDS_YOU and row.get("source") in ("chatgpt", "claude")
    return out


class TextBody(BaseModel):
    source: str = "other"
    text: str
    label: str = ""


class BrowserBody(BaseModel):
    source: str


@router.get("/memory/imports")
def list_imports(limit: int = 30) -> dict:
    rows = [public(process.reap_waiting(r)) for r in store.list_imports(limit)]
    return {"imports": rows, "active": sum(1 for r in rows if r["status"] in store.ACTIVE)}


@router.get("/memory/imports/prompt")
def transfer_prompt() -> dict:
    return {"prompt": TRANSFER_PROMPT}


@router.get("/memory/imports/{import_id}")
def get_import(import_id: int) -> dict:
    row = store.get(import_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such import")
    return public(process.reap_waiting(row))


@router.post("/memory/imports")
async def upload_import(file: UploadFile = File(...), source: str = Form("other"), label: str = Form("")) -> dict:
    src = _source(source)
    name = Path(file.filename or "export").name
    ext = Path(name).suffix.lower()
    if ext not in _ALLOWED:
        raise HTTPException(status_code=400, detail="Upload the export as a .zip, or a .json, .txt or .md file.")
    import_id = store.create(src, kind="file", filename=name, label=re.sub(r"\s+", " ", label).strip())
    if import_id is None:
        raise HTTPException(status_code=503, detail="memory imports are unavailable right now (database not reachable)")
    folder = store.import_dir(import_id)
    folder.mkdir(parents=True, exist_ok=True)
    budget, size = _max_bytes(), 0
    try:
        with open(folder / (process.UPLOAD + ext), "wb") as fh:
            while True:
                chunk = await file.read(_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > budget:
                    raise HTTPException(status_code=413, detail="That file is too large to import.")
                fh.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="That file is empty.")
    except HTTPException:
        store.delete(import_id)
        raise
    process.start_background(import_id)
    return public(store.get(import_id) or {"id": import_id, "source": src, "status": "processing"})


@router.post("/memory/imports/text")
def text_import(body: TextBody) -> dict:
    src = _source(body.source)
    text = (body.text or "").strip()
    if len(text) < 40:
        raise HTTPException(status_code=400, detail="Paste the other assistant's whole answer first.")
    if len(text) > _MAX_TEXT:
        raise HTTPException(status_code=413, detail="That is too long to paste. Save it as a file and upload it instead.")
    import_id = process.begin_text(src, text, label=re.sub(r"\s+", " ", body.label).strip())
    if import_id is None:
        raise HTTPException(status_code=503, detail="memory imports are unavailable right now (database not reachable)")
    return public(store.get(import_id))


@router.post("/memory/imports/browser")
def browser_import(body: BrowserBody) -> dict:
    """Ask aanya to get the export herself, in her own browser."""
    src = _source(body.source)
    if src == "other":
        raise HTTPException(status_code=400, detail="aanya can fetch an export from ChatGPT or Claude only")
    for r in store.list_imports(30):
        if r["source"] == src and r["status"] == "waiting":
            return public(r)
        if r["source"] == src and r["status"] == process.NEEDS_YOU:
            process.start_fetch(r["id"], src)          # same import, another go
            return public(store.get(r["id"]))
    import_id = store.create(src, kind="browser", status="waiting", stage="asking")
    if import_id is None:
        raise HTTPException(status_code=503, detail="memory imports are unavailable right now (database not reachable)")
    process.start_fetch(import_id, src)
    return public(store.get(import_id))


@router.post("/memory/imports/{import_id}/fetch")
def fetch_again(import_id: int) -> dict:
    """The person did their part (signed in, got the code): let aanya try again."""
    row = store.get(import_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such import")
    if row["status"] == "waiting":
        return public(row)
    if row["status"] != process.NEEDS_YOU or row.get("source") not in ("chatgpt", "claude"):
        raise HTTPException(status_code=409, detail="this import is not waiting on you")
    process.start_fetch(import_id, row["source"])
    return public(store.get(import_id))


@router.post("/memory/imports/{import_id}/retry")
def retry_import(import_id: int) -> dict:
    row = store.get(import_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such import")
    if row["status"] == "processing" and not store.is_orphaned(row):
        raise HTTPException(status_code=409, detail="already running")
    if process.upload_path(import_id) is None:
        raise HTTPException(status_code=410, detail="The file for this import is gone. Upload it again.")
    store.update(import_id, status="processing", stage="queued", error=None)
    process.start_background(import_id)
    return public(store.get(import_id))


@router.delete("/memory/imports/{import_id}")
def delete_import(import_id: int, forget: bool = False) -> dict:
    """Remove an import from the list (cancelling it if it is running). With
    forget=true, also delete every memory it added."""
    row = store.get(import_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such import")
    process._stop_task(row.get("task_id") if row.get("status") == "waiting" else None)
    removed = 0
    if forget:
        from ..memory import store as memory_store

        for mid in store.memory_ids(import_id):
            if memory_store.delete_memory(mid):
                removed += 1
    store.delete(import_id)
    return {"deleted": True, "id": import_id, "memories_removed": removed}
