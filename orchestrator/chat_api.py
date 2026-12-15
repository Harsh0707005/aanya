"""The chat API: what a chat client needs beyond ``/ask``.

Used by the desktop app (and WhatsApp reuses ``transcribe_bytes``):
conversation threads (list, create, rename, delete, message history; stored
in ``conversations.py``), file upload and download, and push-to-talk
transcription.

Kept separate from server.py's core ``/ask`` / ``/ask/stream`` / ``/tasks``
endpoints. Auth is applied once, centrally, by ``server.py`` via
``app.include_router(router, dependencies=[Depends(_require_auth)])`` —
this module never has to know how auth works, only that every route on it
already requires it.
"""

from __future__ import annotations

import json
import os
import time
import re

from fastapi import APIRouter, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import attachments, conversations, outbound_files

from .memory.history import hide_action_notes

router = APIRouter()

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

# Whisper hallucinates plausible words ("Thank you for watching.") from room
# noise or silence. Rather than blocklist phrases (endless, and language-
# specific), use Whisper's OWN per-segment `no_speech_prob` from verbose_json.
# Measured on this setup:
#     real speech (incl. 10%-volume, and buried in heavy noise): 0.001 - 0.014
#     room noise / pure digital silence:                         0.921 - 0.943
# ~65x separation, so 0.6 sits in a very wide empty band — it cannot plausibly
# discard real speech, while catching the non-speech hallucinations.
_NO_SPEECH_THRESHOLD = 0.6


class CreateConversationRequest(BaseModel):
    title: str | None = None


class RenameConversationRequest(BaseModel):
    title: str


@router.get("/conversations")
def list_conversations(limit: int = 30, offset: int = 0) -> dict:
    """Real conversation threads only (not the voice 'day' groups — those
    are unscoped voice history the app doesn't create or need to browse).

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
    cid = conversations.create_conversation(title, source="app")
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


class _SwitchBody(BaseModel):
    exchange_id: int


@router.post("/conversations/{conversation_id}/version")
def switch_conversation_version(conversation_id: str, body: _SwitchBody) -> dict:
    """Show another version of an edited message."""
    if conversations.get_conversation(conversation_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="conversation not found")
    if not conversations.switch_version(conversation_id, body.exchange_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="message not found")
    return {"ok": True}


@router.get("/conversations/{conversation_id}/messages")
def get_conversation_messages(conversation_id: str, include_pending: bool = False,
                              limit: int | None = None, before: int | None = None,
                              lean: bool = False) -> dict:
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
    # ``processing`` tells a re-attaching client (e.g. after a sleep
    # aborted /ask/stream) whether an agent run for this conversation is
    # still going server-side — the work already continues after disconnect;
    # this flag is what lets the client wait instead of showing "load failed".
    from . import inflight, pending_turns

    messages = format_chat_messages(exchanges)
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
    # The turn being answered right now (no exchange row until it finishes).
    # Opt-in: a client that asks can keep showing the question and the live
    # reply when it reopens the conversation mid-turn; older clients would
    # render it as an empty answer.
    if include_pending:
        for turn in pending_turns.live(conversation_id):
            messages.append({
                "id": f"pending-{turn['id']}",
                "query": turn["query"],
                "response": "",
                "created_at": _iso(turn.get("started_at")),
                "pending": True,
                "steps": [],
                "tasks": [],
            })
    from . import public_surface

    # A phone on a slow link opens a long conversation a page at a time:
    # ``limit`` keeps the newest N messages (``before`` = only those older than
    # that message id) and ``lean`` drops what only the desktop draws (steps,
    # activity lines, helper logs). Omitted, the response is unchanged.
    has_more = False
    if before is not None:
        messages = [m for m in messages if isinstance(m.get("id"), int) and m["id"] < before]
    if limit is not None and limit > 0 and len(messages) > limit:
        has_more = True
        messages = messages[-min(int(limit), 200):]
    # Cleaned after the page is cut, so a long conversation is not cleaned in
    # full to show its last screen.
    if public_surface.should_scrub():
        messages = public_surface.scrub_messages(messages)
    if lean:
        messages = [_lean_message(m) for m in messages]
    return {
        "messages": messages,
        "processing": inflight.is_processing(conversation_id),
        "has_more": has_more,
    }


_LEAN_DROP = ("actions", "activity", "steps", "interjections")


_CONNECT_LINE = re.compile(r"connect app ([a-z0-9_-]+):\s*(.+?)\s*$", re.IGNORECASE)


def _connect_requests(m: dict) -> list[dict]:
    """Apps aanya asked to have connected during this message, read from its
    activity lines ("connect app gmail: Gmail · Work"), one per app + account.
    A lean client has no activity lines, so it gets this short list instead."""
    lines: list = list(m.get("activity") or [])
    for t in m.get("tasks") or []:
        lines.extend(t.get("activity") or [])
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in lines:
        text = item if isinstance(item, str) else str((item or {}).get("text") or (item or {}).get("message") or "")
        hit = _CONNECT_LINE.search(re.sub(r"\x1b\[[0-9;]*m", "", text))
        if not hit:
            continue
        parts = [p.strip() for p in re.split(r"\s+·\s+", hit.group(2))]
        req = {"slug": hit.group(1).lower(), "name": parts[0] or hit.group(1), "account": " · ".join(parts[1:]) or None}
        key = (req["slug"], (req["account"] or "").lower())
        if key not in seen:
            seen.add(key)
            out.append(req)
    return out


def _lean_message(m: dict) -> dict:
    out = {k: v for k, v in m.items() if k not in _LEAN_DROP}
    out["tasks"] = [{"id": t.get("id"), "status": t.get("status")} for t in (m.get("tasks") or [])]
    connect = _connect_requests(m)
    if connect:
        out["connect"] = connect
    return out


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


def format_chat_messages(exchanges: list[dict]) -> list[dict]:
    """Shape conversation history for a chat thread.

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
        # Terminal entries are merged later by _persist_chat_trail and can be
        # attached to the wrong exchange (title match via local id in activity
        # text). Trust them only when the message response references the
        # task title; non-terminal entries are recorded live and are fine.
        resp_l = (parent.get("response") or "").lower()
        kept: list[dict] = []
        filtered_results: list[str] = []
        # Helpers whose own lines this message's stream recorded were started
        # by this message, whatever its reply says.
        own_ids = {
            str(a.get("task_id"))
            for a in (parent.get("activity") or [])
            if isinstance(a, dict) and a.get("task_id")
        }
        for t in parent.get("tasks") or []:
            tid = t.get("id") or t.get("task_id")
            title = t.get("title") or ""
            status = (t.get("status") or "").lower()
            # The first message that names a task started it; a later message
            # that only mentions it (a redirect sent while it ran) must not
            # show it again, or its result appears once per message.
            if tid and by_task.get((str(tid), title)) not in (None, parent):
                if t.get("result"):
                    filtered_results.append(t["result"])
                continue
            if status in {"done", "failed", "cancelled", "interrupted"} and (
                not title or title.lower() not in resp_l
            ) and str(tid) not in own_ids:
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
            if task["result"] or task["error"]:
                # When it came in: a result belongs after whatever was said while it was being worked on.
                parent["outcome_at"] = _iso(ex.get("created_at"))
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
        # The system's own "[Actions I took this turn: ...]" note is for the
        # model. Older replies have a copy of it written into the text.
        cleaned = hide_action_notes(cleaned)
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
            "outcome": hide_action_notes(trace.get("outcome") or "") or None,
            "outcome_at": None,
            "attachments": list(trace.get("attachments") or []),
            # Messages the person added while this reply was still being worked on.
            "interjections": [str(x) for x in (trace.get("interjections") or []) if x],
            "user_attachments": [
                attachments.public_attachment_meta(a)
                for a in (trace.get("user_attachments") or [])
                if isinstance(a, dict)
            ],
        }
        if ex.get("version_ids") and len(ex["version_ids"]) > 1:
            item["version_ids"] = list(ex["version_ids"])
            item["version_index"] = ex.get("version_index") or 1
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
            item["outcome_at"] = item.get("outcome_at") or _iso(row.get("finished_at"))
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


def transcribe_bytes(data: bytes, filename: str, content_type: str) -> str:
    # Native mode (VOICE_STT_ENGINE=apple, macOS host): on-device Apple SpeechAnalyzer
    # instead of OpenAI. Anything it cannot read (e.g. browser WebM) or any failure
    # falls through to the normal OpenAI path below. A WAV the engine failed on yields
    # "" (nothing heard) instead, unless VOICE_STT_FALLBACK=whisper.
    from .voice import stt_apple

    from . import stage_log

    _t0 = time.monotonic()
    if stt_apple.enabled() and stt_apple.supported() and data[:4] == b"RIFF":
        native = stt_apple.transcribe_wav_bytes(data)
        if native is not None:
            stage_log.emit("transcription done", f"Apple SpeechAnalyzer (on-device) · {len(data) // 1024} KB audio",
                           (time.monotonic() - _t0) * 1000)
            return native
        stage_log.emit("transcription failed", "Apple SpeechAnalyzer", (time.monotonic() - _t0) * 1000)
        if not stt_apple.fallback_to_whisper():
            return ""
    _t0 = time.monotonic()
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
        from . import metering

        metering.record_speech(result)
    except Exception as exc:
        from . import user_errors

        detail = (
            f"transcription failed: {exc}"
            if user_errors.shows_details()
            else user_errors.for_caller(exc, user_errors.TRANSCRIPTION, where="/transcribe failed")
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=detail,
        ) from exc

    stage_log.emit("transcription done", f"OpenAI whisper-1 (cloud) · {len(data) // 1024} KB audio",
                   (time.monotonic() - _t0) * 1000)
    text = (result.text or "").strip()
    if text and _is_non_speech(result):
        return ""
    return text


@router.post("/upload")
async def upload_file(file: UploadFile = File(...), name: str | None = Form(None)) -> dict:
    """Store one uploaded file for later attachment to an /ask request. ``name``
    is what the person calls it, when the copy being sent has a made-up name
    (a phone's photo picker and clipboard do that)."""
    limit = attachments._MAX_UPLOAD_BYTES
    data = await file.read(limit + 1)  # never hold more than the limit in memory
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="empty file upload")
    try:
        meta = attachments.save_upload(
            data,
            (name or "").strip() or file.filename or "upload",
            file.content_type or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return meta


@router.get("/files/{file_id}")
def download_file(file_id: str):
    """Serve a file for the app to download or preview.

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
    # Images + PDFs must render inline in the app's preview (iframe /
    # <img>). Starlette's FileResponse defaults to content-disposition:
    # attachment whenever filename= is set, which forces a download and
    # blank iframes for application/pdf.
    inline = media_type.startswith("image/") or media_type == "application/pdf"
    return FileResponse(
        path,
        filename=display_name,
        media_type=media_type,
        content_disposition_type="inline" if inline else "attachment",
        # Whatever a person uploaded must never run as a page on our origin.
        # (Not for PDFs: a sandbox policy stops the browser's PDF viewer.)
        headers={"X-Content-Type-Options": "nosniff"} if media_type == "application/pdf" else
                {"X-Content-Type-Options": "nosniff",
                 "Content-Security-Policy": "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"},
    )


def _stored(file_id: str):
    path = outbound_files.resolve(file_id) or attachments.resolve_upload(file_id)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="file not found")
    return path


@router.get("/files/{file_id}/preview")
def preview_file(file_id: str) -> dict:
    """How to show this file in the app: page pictures, text, or nothing."""
    from . import file_preview

    path = _stored(file_id)
    return file_preview.describe(file_id, path, path.name.split("_", 1)[1] if "_" in path.name else path.name)


@router.get("/files/{file_id}/preview/{number}")
def preview_page(file_id: str, number: int):
    from . import file_preview

    _stored(file_id)                     # the same "is it yours" check as the file itself
    made = file_preview.page(file_id, number)
    if made is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no such page")
    return FileResponse(made, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})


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
    text = transcribe_bytes(data, file.filename or "utterance.webm", file.content_type or "")
    return {"text": text}
