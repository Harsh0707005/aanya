"""API surface used only by the PWA client (the Next.js ``web/`` app).

Deliberately separate from server.py's core ``/ask`` / ``/ask/stream`` /
``/tasks`` endpoints — this module only adds what the browser client
specifically needs: browsing durable conversation history (reusing
``conversations.py``, the same store the TUI already reads/writes) and
push-to-talk transcription. Auth is applied once, centrally, by ``server.py``
via ``app.include_router(router, dependencies=[Depends(_require_auth)])`` —
HTTP routes on ``router`` never have to know how auth works.

``ws_router`` is the exception. A WebSocket route cannot take that HTTP
bearer dependency (there is no ``Request``), so ``/transcribe/stream`` lives
on its own router and authenticates inside the handler, the same way ``/ws``
does. ``server.py`` mounts it with no ``dependencies=``.

Static asset serving (the PWA shell itself — index.html/manifest/sw.js/icons)
is mounted directly in server.py via ``StaticFiles``; nothing here serves
files.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import sys

from fastapi import APIRouter, File, HTTPException, UploadFile, WebSocket, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.websockets import WebSocketDisconnect

from . import attachments, conversations, outbound_files

router = APIRouter()

# Not on `router`: that router is mounted with an HTTPBearer dependency, and
# a WebSocket scope has no Request, so HTTPBearer.__call__ raises at connect
# time ("missing 1 required positional argument: 'request'"). Auth is done
# inside the handler instead.
ws_router = APIRouter()

# Dispatch-ack phrasing used when the manager stream was aborted (trace NULL)
# and we must recover the dispatcher by scanning response text.
# Keep tight: bare "started"/"running"/"working on" must NOT match status
# chatter like "Still running — ~30 minutes in".
_DISPATCH_ACK_HINT_RE = re.compile(
    r"\bbackground\b|"
    r"dispatch(?:ed|ing)?|"
    r"kicked off|"
    r"^\s*started\b|"
    r"\bstarted (?:a|the|an|it) task\b|"
    r"\btask[\w '\-]{0,40}?\brunning\b|"
    r"running in the background|"
    r"i'?ve started|i started",
    re.IGNORECASE | re.MULTILINE,
)

# Raw start_task tool echo + internal instruction tail (stored in manager
# exchange responses when the model doesn't rewrite them).
_START_TASK_ECHO_RE = re.compile(
    r'Started background task (t\d+)\s*:\s*"([^"]*)"\s*\.?\s*'
    r"It is running now in the background\s*[.—\-–]*",
    re.IGNORECASE,
)
_START_TASK_INSTRUCTION_RE = re.compile(
    r"Tell the user briefly that you've started it;\s*"
    r"do NOT report a result yet\s*[—\-–-]\s*"
    r"you'll be notified when it finishes\s*\.?",
    re.IGNORECASE,
)
_DO_NOT_DISPATCH_AGAIN_RE = re.compile(r"Do NOT dispatch this work again\s*\.?", re.IGNORECASE)

# A push-to-talk clip is a few seconds to ~a minute of compressed opus/aac —
# comfortably under a megabyte in practice. This is a generous ceiling against
# a runaway client, not a tuned expectation.
_MAX_AUDIO_BYTES = 20 * 1024 * 1024

# Mirrors voice/stt.py's own calibration (see its module docstring for the
# measured separation): real speech scores 0.001-0.014, non-speech/silence
# scores 0.92+. Duplicated rather than imported — this endpoint deliberately
# does not touch the voice/ package (the always-listening HUD pipeline);
# it only shares the *idea*, via OpenAI's own per-segment signal.
_NO_SPEECH_THRESHOLD = 0.6


class CreateConversationRequest(BaseModel):
    title: str | None = None


class RenameConversationRequest(BaseModel):
    title: str


@router.get("/conversations")
def list_conversations(limit: int = 30, offset: int = 0) -> dict:
    """Real conversation threads only (not the voice 'day' groups — those
    are unscoped voice history the PWA doesn't create or need to browse).

    Paginated for the drawer's infinite scroll: the client requests
    ?limit=N&offset=M and stops when ``has_more`` is false. ``total`` lets
    the client reason about the full list without fetching it.
    """
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    rows = conversations.list_conversations(limit=limit, offset=offset)
    real = [r for r in rows if r.get("kind") == "conversation"]
    total = conversations.count_conversations()
    return {
        "conversations": real,
        "total": total,
        "has_more": offset + len(real) < total,
    }


@router.post("/conversations")
def create_conversation(payload: CreateConversationRequest) -> dict:
    title = (payload.title or "").strip() or conversations._PLACEHOLDER_TITLE
    cid = conversations.create_conversation(title, source="pwa")
    if cid is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="conversation store unavailable (is DATABASE_URL reachable?)",
        )
    return {"id": cid, "title": title}


@router.patch("/conversations/{conversation_id}")
def rename_conversation(
    conversation_id: str, payload: RenameConversationRequest
) -> dict:
    title = (payload.title or "").strip()
    if not title or len(title) > 120:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="title must be 1–120 characters",
        )
    if conversations.get_conversation(conversation_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="conversation not found",
        )
    if not conversations.set_conversation_title(
        conversation_id, title, source="user"
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="conversation store unavailable (is DATABASE_URL reachable?)",
        )
    return {
        "id": conversation_id,
        "title": title,
        "title_source": "user",
    }


@router.delete("/conversations/{conversation_id}")
def delete_conversation(conversation_id: str) -> dict:
    result = conversations.delete_conversation(conversation_id)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="conversation store unavailable (is DATABASE_URL reachable?)",
        )
    deleted, detached = result
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="conversation not found",
        )
    return {
        "deleted": True,
        "id": conversation_id,
        "detached_exchanges": detached,
    }


@router.get("/conversations/{conversation_id}/messages")
def get_conversation_messages(conversation_id: str) -> dict:
    # Ownership check FIRST. conversation_exchanges() reads the raw exchange
    # log by conversation id alone (the `exchanges` table has no user_id and
    # the query has no scope clause), so without this any authenticated user
    # could read any thread's full history just by knowing its id.
    # get_conversation() IS scope-aware (user_scope.scope_clause()), so a
    # thread outside the caller's scope simply isn't found. Synthetic voice
    # "day:" groups aren't rows in `conversations` at all, so they keep their
    # existing (empty) behaviour.
    if not conversation_id.startswith("day:") and conversations.get_conversation(conversation_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="conversation not found",
        )
    exchanges = conversations.conversation_exchanges(conversation_id)
    # ``processing`` tells a re-attaching PWA client (e.g. after iOS suspend
    # aborted /ask/stream) whether an agent run for this conversation is
    # still going server-side — the work already continues after disconnect;
    # this flag is what lets the client wait instead of showing "load failed".
    from . import inflight, pending_turns

    messages = format_pwa_messages(exchanges)
    # A turn that was sent but whose process died before answering (the app
    # was closed mid-reply): show the user's own text so it is not lost and
    # can be resent, instead of a conversation that looks empty/unopenable.
    for turn in pending_turns.interrupted(conversation_id):
        messages.append({
            "id": f"pending-{turn['id']}",
            "query": turn["query"],
            "response": "",
            "created_at": _iso(turn.get("started_at")),
            "interrupted": True,
            "steps": [],
            "tasks": [],
        })
    return {
        "messages": messages,
        "processing": inflight.is_processing(conversation_id),
    }


def _iso(stamp) -> str | None:
    if stamp is None:
        return None
    if hasattr(stamp, "isoformat"):
        return stamp.isoformat()
    return str(stamp)


def _parse_trace(raw) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def _parse_task_source(source: str | None) -> tuple[str, str] | None:
    source = source or ""
    if source.startswith("task:") or source.startswith("schedule:"):
        parts = source.split(":", 2)
        if len(parts) >= 2:
            return parts[1], (parts[2] if len(parts) > 2 else "")
    return None


def _steps_from_action_rows(rows: list[dict]) -> list[dict]:
    steps = []
    for row in rows:
        status = (row.get("status") or "ok").lower()
        failed = status in ("error", "refused", "failed")
        name = row.get("tool_name") or ""
        args = row.get("args_preview") or row.get("full_args") or ""
        output = row.get("result_preview") or ""
        steps.append(
            {
                "kind": "tool-fail" if failed else "tool",
                "name": name,
                "args": args,
                "output": output,
                "icon": "✗" if failed else "⚙",
                "status": "failed" if failed else "done",
            }
        )
    return steps


def _actions_by_exchange(exchange_ids: list[int]) -> dict[int, list[dict]]:
    if not exchange_ids:
        return {}
    try:
        from .memory import store as memory_store

        rows = memory_store.actions_for_exchanges(exchange_ids)
    except Exception:
        return {}
    grouped: dict[int, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row.get("exchange_id"), []).append(row)
    return grouped


def _strip_start_task_chatter(response: str) -> tuple[str, str | None]:
    """Remove raw start_task tool echo + internal instruction from a manager
    response. Returns (cleaned_response, thought_line_or_None). Idempotent."""
    text = response or ""
    ack: str | None = None
    m = _START_TASK_ECHO_RE.search(text)
    if m:
        ack = f"started background task {m.group(1)} — {m.group(2)}"
        text = _START_TASK_ECHO_RE.sub("", text)
    text = _START_TASK_INSTRUCTION_RE.sub("", text)
    text = _DO_NOT_DISPATCH_AGAIN_RE.sub("", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, ack


def _activity_has_ack_line(activity: list, ack: str) -> bool:
    for entry in activity or []:
        text = entry if isinstance(entry, str) else (entry or {}).get("text") or ""
        if text.strip() == ack:
            return True
    return False


def format_pwa_messages(exchanges: list[dict]) -> list[dict]:
    """Shape conversation history for the PWA chat thread.

    User-facing manager turns become chat messages. Background-worker
    exchanges (source ``task:…`` / ``schedule:…``) are attached to the
    manager turn that dispatched that task (matched by task id + title on
    the persisted trace), not blindly to whichever message happens to be
    last — a follow-up while the worker was still running used to steal the
    result. Local task ids (t1, t2, …) collide across dispatches, so the
    parent map is keyed by ``(task_id, title)``. A persisted ``trace``
    (activity lines written by /ask/stream) is passed through so
    thoughts/tool steps re-render identically.
    """
    ids = [ex.get("id") for ex in exchanges if ex.get("id") is not None]
    actions = _actions_by_exchange(ids)
    out: list[dict] = []
    by_task: dict[tuple[str, str], dict] = {}

    def _index_tasks(parent: dict) -> None:
        # Only structured trace tasks — activity-text mentions of "t1" used
        # to hijack the map onto unrelated follow-ups.
        # Terminal entries are merged later by _persist_pwa_trail and can be
        # attached to the wrong exchange (title match via local id in activity
        # text). Trust them only when the message response references the
        # task title; non-terminal entries are recorded live and are fine.
        resp_l = (parent.get("response") or "").lower()
        kept: list[dict] = []
        filtered_results: list[str] = []
        for t in parent.get("tasks") or []:
            tid = t.get("id") or t.get("task_id")
            title = t.get("title") or ""
            status = (t.get("status") or "").lower()
            if status in {"done", "failed", "cancelled", "interrupted"} and (
                not title or title.lower() not in resp_l
            ):
                if t.get("result"):
                    filtered_results.append(t["result"])
                continue
            kept.append(t)
            if tid:
                by_task[(str(tid), title)] = parent
        parent["tasks"] = kept
        outcome = parent.get("outcome")
        if outcome and (
            (not kept and filtered_results) or outcome in filtered_results
        ):
            parent["outcome"] = None

    def _predates(parent: dict, worker_created) -> bool:
        pc = parent.get("_created_at_raw")
        if pc is not None and worker_created is not None:
            try:
                return pc < worker_created
            except TypeError:
                return True
        return True

    def _conflicts(parent: dict, task_id: str, title: str) -> bool:
        # Same local id already claimed on this message under a different
        # title → belongs to another dispatch; do not attach/merge here.
        return any(
            (t.get("id") or t.get("task_id")) == task_id
            and (t.get("title") or "") != title
            for t in (parent.get("tasks") or [])
        )

    def _parent_for(task_id: str, title: str, worker_created):
        title = title or ""
        key = (str(task_id), title)
        if key in by_task:
            parent = by_task[key]
            if not _conflicts(parent, task_id, title):
                return parent

        # Stream aborted (trace NULL) / missing structured tasks: scan
        # newest→oldest among messages that predate the worker exchange.
        candidates = [p for p in reversed(out) if _predates(p, worker_created)]
        title_l = title.lower()

        def _resp(p: dict) -> str:
            return p.get("response") or ""

        def _has_hint(p: dict) -> bool:
            return bool(_DISPATCH_ACK_HINT_RE.search(_resp(p)))

        def _has_title(p: dict) -> bool:
            return bool(title_l) and title_l in _resp(p).lower()

        def _pick(pred) -> dict | None:
            for p in candidates:
                if _conflicts(p, task_id, title):
                    continue
                if pred(p):
                    return p
            return None

        return (
            _pick(lambda p: _has_title(p) and _has_hint(p))
            or _pick(lambda p: _has_hint(p))
            or _pick(lambda p: _has_title(p))
            or _pick(lambda _p: True)
        )

    for ex in exchanges:
        parsed = _parse_task_source(ex.get("source"))
        if parsed:
            task_id, title = parsed
            # Prefer the durable task-shadow's real final status/result over
            # assuming "done" -- a task's own exchange gets logged on ANY
            # terminal outcome (success, a caught exception, a turn-limit
            # failure), so hardcoding "done" here mislabeled a genuinely
            # failed task as successful in the chat UI. tasks/store.py
            # (built for cross-restart resumability) already tracks the
            # real status/error, so reuse it instead of re-deriving.
            status_val, result_val, error_val = "done", ex.get("response") or "", ""
            try:
                from .tasks import store as tasks_store

                row = tasks_store.find_by_local_id(task_id)
                ex_created = ex.get("created_at")
                # local_id (e.g. "t1") is only unique WITHIN one process
                # lifetime -- guard against matching an unrelated row from a
                # later process that happened to reuse the same id.
                stale = bool(ex_created and row and row.get("created_at") and row["created_at"] > ex_created)
                if row and not stale and row.get("status") in {"done", "failed", "cancelled", "interrupted"}:
                    status_val = row["status"]
                    result_val = row.get("result") or result_val
                    error_val = row.get("error") or ""
            except Exception:
                pass
            task = {
                "id": task_id,
                "title": title or task_id,
                "status": status_val,
                "result": result_val,
                "error": error_val,
                "activity": _parse_trace(ex.get("trace")).get("activity") or [],
                "attachments": _parse_trace(ex.get("trace")).get("attachments") or [],
                "steps": _steps_from_action_rows(actions.get(ex.get("id"), [])),
            }
            parent = _parent_for(task_id, title, ex.get("created_at"))
            if parent is None:
                continue
            # Merge only into an existing same-(id, title) entry (started→done
            # lifecycle). Same local id with a different title is a foreign
            # task — never overwrite its outcome.
            matched = None
            for t in parent.get("tasks") or []:
                if (t.get("id") or t.get("task_id")) == task_id and (
                    t.get("title") or ""
                ) == (title or ""):
                    matched = t
                    break
            if matched is None:
                parent.setdefault("tasks", []).append(task)
            elif task["result"] or task["error"]:
                t = matched
                t["result"] = t.get("result") or task["result"]
                t["error"] = t.get("error") or task["error"]
                # The freshly-derived status (from tasks_store, when
                # available) is authoritative -- don't let a stale
                # placeholder status from earlier in this same loop
                # (e.g. from the trace) win over it.
                t["status"] = task["status"]
                if task["activity"] and not t.get("activity"):
                    t["activity"] = task["activity"]
                if task["steps"] and not t.get("steps"):
                    t["steps"] = task["steps"]
            # A failed task has no `result` but must still surface something
            # in the chat bubble instead of leaving it stuck on the manager's
            # original "started in the background" ack forever.
            if task["result"]:
                parent["outcome"] = task["result"]
            elif task["error"]:
                parent["outcome"] = f"Task failed: {task['error']}"
            if task["activity"]:
                parent["activity"] = list(parent.get("activity") or []) + list(task["activity"])
            if task["steps"]:
                parent.setdefault("steps", []).extend(task["steps"])
            if task["attachments"]:
                existing_files = list(parent.get("attachments") or [])
                seen_ids = {f.get("id") for f in existing_files if isinstance(f, dict)}
                for f in task["attachments"]:
                    if isinstance(f, dict) and f.get("id") and f["id"] not in seen_ids:
                        existing_files.append(f)
                        seen_ids.add(f["id"])
                parent["attachments"] = existing_files
            by_task[(str(task_id), title or "")] = parent
            continue

        trace = _parse_trace(ex.get("trace"))
        raw_query = ex.get("query") or ""
        raw_response = ex.get("response") or ""
        cleaned, ack = _strip_start_task_chatter(raw_response)
        activity = list(trace.get("activity") or [])
        if ack and not _activity_has_ack_line(activity, ack):
            activity = [ack] + activity
        if ack and not cleaned.strip() and not trace.get("outcome"):
            # ack is "started background task <id> — <title>"
            cleaned = f"Started background task {ack[len('started background task '):]} (running in the background)."
        item = {
            "id": ex.get("id"),
            # Strip auto-injected [Attached File: …] vision/text blocks —
            # those are for the model, not the chat bubble.
            "query": attachments.display_query(raw_query),
            "response": cleaned,
            "created_at": _iso(ex.get("created_at")),
            "source": ex.get("source"),
            "actions": ex.get("actions"),
            "activity": activity,
            "tasks": list(trace.get("tasks") or []),
            "steps": list(trace.get("steps") or []),
            "outcome": trace.get("outcome"),
            "attachments": list(trace.get("attachments") or []),
            "user_attachments": [
                attachments.public_attachment_meta(a)
                for a in (trace.get("user_attachments") or [])
                if isinstance(a, dict)
            ],
        }
        if not item["steps"]:
            item["steps"] = _steps_from_action_rows(actions.get(ex.get("id"), []))
        item["_created_at_raw"] = ex.get("created_at")
        out.append(item)
        _index_tasks(item)

    _catch_up_interrupted_tasks(out)
    for item in out:
        item.pop("_created_at_raw", None)
    return out


def _catch_up_interrupted_tasks(out: list[dict]) -> None:
    """A task INTERRUPTED by its process dying mid-work never logs its own
    exchange (core.run() only logs on completion), so the main loop above
    never sees it and a manager's "started in the background" bubble would
    otherwise stay stuck forever with nothing to catch up to -- there's no
    later exchange for it to merge in. Close that gap directly from the
    durable task-shadow store (tasks/store.py), which tracks a task's real
    final status even when it never got to log anything itself. Best-effort:
    any failure here just leaves those bubbles as they were (still correct,
    just not caught up).

    local_id (e.g. "t1") is only unique WITHIN one process lifetime (see
    tasks/store.py's own docstring), so an unguarded lookup could match a
    completely unrelated, LATER task that happened to reuse the same id in
    a future process. A genuine match is always dispatched (and so already
    exists in tasks_store) BEFORE the manager's own "started in the
    background" exchange gets logged -- dispatch happens mid-turn, the
    exchange logs only once that whole turn finishes -- so the matched
    row's created_at can never legitimately be AFTER the exchange's. Reject
    it if it is."""
    try:
        from .tasks import store as tasks_store
    except Exception:
        return
    for item in out:
        parent_created = item.get("_created_at_raw")
        for t in item.get("tasks") or []:
            if t.get("status") in {"done", "failed", "cancelled", "interrupted"}:
                continue
            tid = t.get("id") or t.get("task_id")
            if not tid:
                continue
            try:
                row = tasks_store.find_by_local_id(str(tid))
            except Exception:
                row = None
            if not row or row.get("status") not in {"done", "failed", "cancelled", "interrupted"}:
                continue
            if parent_created and row.get("created_at") and row["created_at"] > parent_created:
                continue
            t["status"] = row["status"]
            if row.get("result"):
                t["result"] = row["result"]
                item["outcome"] = item.get("outcome") or row["result"]
            elif row.get("error"):
                t["error"] = row["error"]
                item["outcome"] = item.get("outcome") or f"Task failed: {row['error']}"
            elif row["status"] == tasks_store.INTERRUPTED:
                item["outcome"] = item.get("outcome") or (
                    "This task was interrupted before it finished (the server restarted "
                    "mid-work) and hasn't been resumed."
                )


def _is_non_speech(result) -> bool:
    segments = getattr(result, "segments", None) or []
    probs = []
    for seg in segments:
        data = seg if isinstance(seg, dict) else getattr(seg, "__dict__", {})
        prob = data.get("no_speech_prob")
        if isinstance(prob, (int, float)):
            probs.append(float(prob))
    if not probs:
        return False
    return min(probs) > _NO_SPEECH_THRESHOLD


def _transcribe_bytes(data: bytes, filename: str, content_type: str) -> str:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="transcription unavailable: OPENAI_API_KEY is not set",
        )
    from openai import OpenAI

    from .voice import vocabulary

    options: dict = {}
    prompt = vocabulary.hint()
    if prompt:
        options["prompt"] = prompt
    language = os.environ.get("VOICE_STT_LANGUAGE", "en").strip()
    if language:
        options["language"] = language

    try:
        client = OpenAI(api_key=api_key)
        result = client.audio.transcriptions.create(
            model="whisper-1",
            file=(filename, data, content_type or "application/octet-stream"),
            response_format="verbose_json",
            **options,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"transcription failed: {exc}",
        ) from exc

    text = (result.text or "").strip()
    if text and _is_non_speech(result):
        return ""
    return text


@router.post("/upload")
async def upload_file(file: UploadFile = File(...)) -> dict:
    """Store one uploaded file for later attachment to an /ask request."""
    data = await file.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="empty file upload")
    try:
        meta = attachments.save_upload(
            data,
            file.filename or "upload",
            file.content_type or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return meta


@router.get("/files/{file_id}")
def download_file(file_id: str):
    """Serve a file for the PWA to download or preview.

    Looks up outbound files first (aanya → user via send_file), then inbound
    uploads (user → aanya via POST /upload) so a reloaded conversation can
    still show image thumbnails for the user's own attachments.

    Auth is the standard Bearer-token dependency on this whole router — the
    client fetches this with fetch()+Authorization and turns the response
    into a Blob URL, rather than a plain <a href> navigation, specifically
    because a browser can't attach a custom header to a plain link click (the
    same reason /ws takes its token as a query param — but a query-param
    token would sit in server logs/browser history for a FILE URL a user
    might share, so fetch()-then-Blob is the better fit here instead).
    """
    path = outbound_files.resolve(file_id)
    if path is None:
        path = attachments.resolve_upload(file_id)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="file not found")
    # Strip the "<uuid>_" prefix save_outbound / save_upload added, so the
    # browser's Save dialog offers the original filename, not the internal
    # storage name.
    display_name = path.name.split("_", 1)[1] if "_" in path.name else path.name
    media_type = outbound_files.guess_content_type(display_name)
    # Images + PDFs must render inline in the PWA's preview modal (iframe /
    # <img>). Starlette's FileResponse defaults to content-disposition:
    # attachment whenever filename= is set, which forces a download and
    # blank iframes for application/pdf.
    inline = media_type.startswith("image/") or media_type == "application/pdf"
    return FileResponse(
        path,
        filename=display_name,
        media_type=media_type,
        content_disposition_type="inline" if inline else "attachment",
    )


@router.post("/transcribe")
async def transcribe(file: UploadFile = File(...)) -> dict:
    """Push-to-talk: one recorded clip in, transcribed text out.

    Deliberately does not also run the agent — the client sends the returned
    text through the normal ``/ask/stream`` flow, so voice and typed input
    share one code path and one conversation history from here on.
    """
    data = await file.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="empty audio upload")
    if len(data) > _MAX_AUDIO_BYTES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="audio clip too large")
    text = _transcribe_bytes(data, file.filename or "utterance.webm", file.content_type or "")
    return {"text": text}


async def _pump_transcript_partials(websocket: WebSocket, bridge: queue.Queue) -> None:
    """Forward merger-thread partials onto the socket as soon as they exist.

    ``bridge.get`` blocks on a worker thread; the event loop stays free to
    keep receiving PCM frames while a partial is in flight.
    """
    while True:
        item = await asyncio.to_thread(bridge.get)
        if item is None:
            return
        await websocket.send_json({"type": "partial", "text": item})


def _ws_close_code(exc: HTTPException) -> int:
    if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
        return 4408
    if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return 4503
    return 4401


async def _reject_transcribe_ws(websocket: WebSocket, exc: HTTPException) -> None:
    # Accept-then-close so the client gets a real WebSocket close with an
    # error payload, not a failed HTTP upgrade. Same shape as /ws.
    await websocket.accept()
    try:
        await websocket.send_json({"type": "error", "error": str(exc.detail)})
    except Exception:
        pass
    await websocket.close(code=_ws_close_code(exc))


async def _send_stream_error(websocket: WebSocket, message: str, code: int = 1003) -> None:
    try:
        await websocket.send_json({"type": "error", "error": message})
    except Exception:
        return
    try:
        await websocket.close(code=code)
    except Exception:
        pass


@ws_router.websocket("/transcribe/stream")
async def transcribe_stream(websocket: WebSocket) -> None:
    """Progressive transcription of raw PCM16 (mono, 16 kHz).

    Client sends binary frames, then one text frame ``{"type":"end"}``.
    Server sends ``{"type":"partial","text":...}`` as the stitch grows, then
    exactly one ``{"type":"final","text":...,"non_speech":...}``.

    MEASURED / RE-MEASURED (2026-10-04) — correct, and latency-NEUTRAL: it
    does not deliver the latency win it was built for, but it is not a
    regression either. Decide on that basis.
    Driven with real 16 kHz PCM, the wire contract above behaves exactly as
    documented (partials arrive before ``end``, then exactly one final; auth
    and malformed frames rejected). On the same 6.0s utterance, time-to-final
    against one-shot ``/transcribe`` was statistically a tie and swung both
    ways across repeat runs:
        streaming 1.03-2.69s (median ~1.4s) vs batch 1.10-3.09s (median ~2.3s)
    Individual calls on BOTH paths are unstable (a batch call took 3.1s; a
    3.0s clip once took 6-9s) and the ranges overlap. An earlier 10.6-17.0s
    reading was a transient API spike on this box, not a property of
    chunking. The stitched final also matched the batch text on the test
    utterance — the only differences were Whisper's own per-window
    punctuation and the wake-word spelling "anya" vs "aanya"; overlap
    stitching neither duplicated nor dropped words across boundaries.

    WHY IT DOES NOT CUT LATENCY: whisper-1's per-call latency is ~FLAT with
    clip length (measured ~1.4-2.3s for every duration from 0.5s to 6.0s), so
    overlapping cannot lower the floor. The final chunk and tail can only be
    sent once the speaker stops, and that last call costs a full ~1.5s, the
    same as the single batch call it replaces. Concurrency is not throttled
    (3 concurrent calls ran no slower than one alone).
    The real cost is API calls: ~4 per 6.0s utterance (2.0s window / 1.5s hop)
    vs 1 for the batch path — ~4x the transcription spend for the same
    time-to-final. The real benefit is PROGRESSIVE PARTIALS: partial text is
    available while the speaker is still talking (first partial measured at
    3.4-4.5s of a 6.0s utterance), which the batch path cannot offer at all.
    Enable it only if live partial text is worth ~4x the calls; do not expect
    it to reduce time-to-final. No client is wired to it yet (separate task).
    """
    # Lazy: server.py imports this module at load, so a top-level import of
    # server would cycle.
    from .server import _client_ip, _resolve_token, _ws_token
    from .voice.stt import StreamAudioTooLarge, StreamingTranscriber
    from . import user_scope

    ip = _client_ip(websocket)
    try:
        resolved = _resolve_token(ip, _ws_token(websocket))
    except HTTPException as exc:
        await _reject_transcribe_ws(websocket, exc)
        return

    # /ws bypasses the HTTP middleware that binds user_scope; this socket
    # does too. Bind the caller for the life of the connection.
    user_token = user_scope.set_current_user_id(resolved.user_id)
    await websocket.accept()
    bridge: queue.Queue = queue.Queue()
    transcriber = StreamingTranscriber(on_partial=bridge.put)
    pump = asyncio.create_task(_pump_transcript_partials(websocket, bridge))
    try:
        try:
            while True:
                msg = await websocket.receive()
                data = msg.get("bytes")
                if data:
                    try:
                        transcriber.feed(data)
                    except StreamAudioTooLarge:
                        await _send_stream_error(
                            websocket, "audio clip too large", code=1009
                        )
                        return
                    continue
                text = msg.get("text")
                if text is None:
                    continue
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    await _send_stream_error(websocket, "malformed JSON")
                    return
                if not isinstance(payload, dict):
                    await _send_stream_error(websocket, "malformed JSON")
                    return
                kind = payload.get("type")
                if kind == "end":
                    break
                print(
                    f"[voice] ignoring unknown transcribe frame type: {kind!r}",
                    file=sys.stderr,
                    flush=True,
                )
        except WebSocketDisconnect:
            transcriber.abort()
            return

        try:
            final_text, non_speech = await asyncio.to_thread(transcriber.finish)
        except Exception as exc:
            print(
                f"[voice] streaming transcription failed ({type(exc).__name__}: "
                f"{str(exc).splitlines()[0][:80]})",
                file=sys.stderr,
                flush=True,
            )
            await _send_stream_error(websocket, "transcription failed", code=1011)
            return
        # finish() has joined the merger, so every partial is already in
        # `bridge` (or already sent). Drain those before the final frame.
        bridge.put(None)
        await pump
        pump = None
        await websocket.send_json(
            {"type": "final", "text": final_text, "non_speech": non_speech}
        )
        await websocket.close()
    finally:
        transcriber.abort()
        if pump is not None and not pump.done():
            bridge.put(None)
            pump.cancel()
            try:
                await pump
            except (asyncio.CancelledError, Exception):
                pass
        user_scope.reset_current_user_id(user_token)
