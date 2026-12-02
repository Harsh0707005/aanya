"""The manager keeps managing after it hands work out.

A manager turn that starts background tasks opens a *mission*: the user's
request plus the workers working on it. While any of them is still running, a
supervisor thread checks in on the manager's behalf — every SUPERVISE_EVERY
seconds, or at once when a worker finishes, fails or hits a tool error — and
only when something actually changed since the last look. Each check-in is one
short manager review with four tools:

  send_thought  steer a worker that is off track, stuck, or missing something
  start_task    start the next stage once an earlier result is in, split off a
                part that turned out to be separate, or retry a failure another way
  cancel_task   stop a worker whose work is no longer needed (duplicate, superseded)
  task_status   look closer at one worker

It reviews on status changes, new tool failures, a worker going quiet for
STALL_AFTER, and at most every QUIET_REVIEW otherwise — not on every tool
call. A review that changes nothing costs one model call and leaves no trace. Its
decisions are written onto the affected workers' activity, so they show in the
app's task view. When every worker is done, one last review decides whether a
follow-up stage is needed before the mission closes.

The review is a direct provider call, not core.run: it must not log a chat
exchange, replay history, or learn from itself — it is internal management.
AANYA_SUPERVISOR=0 turns it off.
"""

from __future__ import annotations

import contextvars
import difflib
import json
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field

SUPERVISE_EVERY = float(os.environ.get("AANYA_SUPERVISE_SECONDS", "120") or 120)
_MAX_ROUNDS = 4
# Hard backstop on how many follow-up tasks ONE mission's supervisor may
# spawn. Without it, a goal that cannot be done in this environment (a
# missing extension/login/capability) gets attacked from angle after angle
# — each new task taking real outward actions — until the user says stop.
# A real multi-stage job rarely needs more than this; past it the
# supervisor can still steer and cancel, just not start more.
# Off by default. A supervisor that starts work nobody asked for invented a
# brief ("file the complaint today, the user is away and wants decisions made
# without asking") and two forms were submitted in the person's name; the chat
# assistant never knew the task existed, so it told them nothing had been done.
# The person's own chat starts work; the supervisor only steers and cancels.
# AANYA_SUPERVISE_MAX_SPAWN=N allows N follow-up tasks per mission.
_MAX_SPAWNED_TASKS = int(os.environ.get("AANYA_SUPERVISE_MAX_SPAWN", "0") or 0)
_REVIEW_TOOLS = ("send_thought", "start_task", "cancel_task", "task_status")
_WAKE_KINDS = {"done", "failed", "cancelled", "interrupted", "tool_failed"}
_ACTIVITY_LINES = 8

_SYSTEM = """\
You are aanya, acting as the MANAGER. Earlier you split the user's request \
between background workers. This is a check-in on how they are doing; the \
user is not part of this conversation and will not see your reply.

Decide like a good manager, using your tools:
- A worker going the wrong direction, missing something the request needs, \
repeating a failing approach, or duplicating another worker: send_thought \
with a specific correction (what to do instead, and why).
- Never start work the person did not ask for, and never one that submits, \
sends, files, pays or deletes anything. Nothing here is authorised unless \
their own words said so; "the user is away" is never permission.
- A finished result that the next stage needed: start_task for that stage, \
with the facts from the result written into the request (the worker sees \
nothing else).
- A TRANSIENT failure (a timeout, a flaky step): retry it a different way \
with start_task, at most once or twice. But a STRUCTURAL blocker — the \
thing cannot be done in this environment (a missing browser extension, a \
login or tool that is not present, a feature that simply is not there, a \
page that lacks the control) — is a STOP, not a retry: do NOT start more \
tasks attacking it from other angles, and never take on a side-quest the \
user did not ask for (installing or loading software, enabling an \
extension, repeatedly claiming or creating external resources to make it \
work). Accept the limitation, leave it for the user, and say so. A retry \
stays within the original goal — never widen it into "make the \
environment able to do this".
- A worker whose work is no longer needed (superseded, duplicate): \
cancel_task, and say why.
- A worker that is progressing: leave it alone. Do not micromanage, do not \
restate its instructions, and do not redo finished work.
- A worker that COMPLETED its goal: that strand is DONE. Do NOT start another \
task that merely repeats the same goal (claim/fetch/do 'another' of the same \
thing). The user asks for each repetition themselves; a finished 'claim a \
task' is finished, not a cue to claim more. Only start_task for a genuine \
NEXT STAGE of the same work, never a repeat of a goal a worker already \
completed.
- Workers that need the one shared browser must not run at the same time.
- A brief you write is all the worker knows. Carry the user's standing \
instructions into it (budget, what must not be touched, that they are away \
and want decisions made without asking them), including what they said after \
the request. Do not add constraints they did not set, and do not forbid \
something without saying what to use instead, or the worker is left stuck \
waiting for the user.

When nothing needs to change, make no tool calls and reply "on track". \
Otherwise reply with one line saying what you decided.
"""

_MISSION: contextvars.ContextVar = contextvars.ContextVar("aanya_mission", default=None)
_lock = threading.Lock()
_missions: dict[str, "Mission"] = {}


@dataclass
class Mission:
    id: str
    request: str
    conversation_id: str | None
    user_id: object
    task_ids: list[str] = field(default_factory=list)
    wake: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    last_signature: str = ""
    last_review_at: float = field(default_factory=time.monotonic)
    spawned: int = 0  # follow-up tasks this mission's supervisor has started
    decisions: list[str] = field(default_factory=list)
    started: float = field(default_factory=time.time)


def enabled() -> bool:
    return os.environ.get("AANYA_SUPERVISOR", "1").strip().lower() not in ("0", "false", "no", "off")


def begin(request: str, conversation_id: str | None):
    """Open a mission for a manager turn. Returns a token for end(). The
    mission only becomes real (and only starts a thread) when the turn
    actually starts a task."""
    from .. import user_scope

    m = Mission(
        id=uuid.uuid4().hex[:8],
        request=request,
        conversation_id=conversation_id,
        user_id=user_scope.current_user_id(),
    )
    return _MISSION.set(m)


def end(token) -> None:
    try:
        _MISSION.reset(token)
    except Exception:
        pass


def attach(task) -> None:
    """Called by runner.dispatch: put a newly started task under the mission
    of the manager turn (or supervisor review) that started it."""
    m = _MISSION.get()
    if m is None or not enabled():
        return
    task.mission_id = m.id
    with _lock:
        m.task_ids.append(task.id)
        _missions[m.id] = m
        if m.thread is None or not m.thread.is_alive():
            m.thread = threading.Thread(target=_supervise, args=(m,), daemon=True,
                                        name=f"aanya-supervisor-{m.id}")
            m.thread.start()
    m.wake.set()  # a new worker is a change worth a look once it gets going


def notify(kind: str, task) -> None:
    """Called for every task event: wake the mission's supervisor on the
    events that can call for a decision."""
    if kind not in _WAKE_KINDS:
        return
    m = _missions.get(getattr(task, "mission_id", None) or "")
    if m is not None:
        m.wake.set()


def _log(msg: str) -> None:
    try:
        from .. import ui

        ui.write_line(f"  ◆ manager: {msg}")
    except Exception:
        print(f"  ◆ manager: {msg}", file=sys.stderr, flush=True)


def _tasks(m: Mission) -> list:
    from .runner import registry

    reg = registry()
    out = []
    for tid in list(m.task_ids):
        t = reg.get(tid)
        if t is not None:
            out.append(t)
    return out


# What counts as "something changed". It used to include the length of each
# worker's activity log, which grows on every tool call, so a busy mission got
# a full model review every SUPERVISE_EVERY seconds for as long as anything
# ran. Now: a status change, a new tool failure, or a running worker going
# quiet for STALL_AFTER. Plus one check-in at most every QUIET_REVIEW so a
# long run that is quietly drifting still gets looked at.
STALL_AFTER = float(os.environ.get("AANYA_SUPERVISE_STALL_SECONDS", "600") or 600)
QUIET_REVIEW = float(os.environ.get("AANYA_SUPERVISE_QUIET_SECONDS", "1200") or 1200)


def _last_ts(t, failures_only: bool = False) -> float:
    last = 0.0
    for a in t.activity or []:
        msg = a.get("message", "")
        if failures_only and " failed — " not in msg:
            continue
        last = max(last, float(a.get("ts") or 0))
    return last


def _signature(tasks, now: float | None = None) -> str:
    now = now or time.time()
    parts = []
    for t in tasks:
        status = str(t.status.value)
        stalled = False
        if not t.is_terminal() and not getattr(t, "waiting_input", None):
            since = _last_ts(t) or (getattr(t, "started_at", None) or 0)
            stalled = bool(since) and now - since > STALL_AFTER
        parts.append((t.id, status, round(_last_ts(t, failures_only=True), 3), stalled))
    return json.dumps(parts)


def _snapshot(m: Mission, tasks) -> str:
    lines = [f"The user's request:\n{m.request.strip()[:3000]}", "", "Workers:"]
    now = time.time()
    for t in tasks:
        status = t.status.value
        started = getattr(t, "started_at", None) or getattr(t, "created_at", None)
        age = f", {int((now - started) / 60)} min" if started else ""
        lines.append(f"\n[{t.id}] {t.title} — {status}{age}")
        lines.append(f"  brief: {(t.request or '').strip()[:600]}")
        if getattr(t, "waiting_input", None):
            lines.append(f"  WAITING for the person to answer: {t.waiting_input[:300]} (don't steer or cancel it for being quiet)")
        recent = [a.get("message", "") for a in (t.activity or [])][-_ACTIVITY_LINES:]
        if recent:
            lines.append("  recent steps:")
            lines += [f"    - {r[:200]}" for r in recent if r]
        if t.result:
            lines.append(f"  result: {str(t.result)[:1500]}")
        if t.error:
            lines.append(f"  error: {str(t.error)[:600]}")
    try:
        from ..memory import history

        later = [q for q in history.user_messages_since(m.conversation_id, m.started - 5, limit=8)
                 if q.strip() != m.request.strip()]
    except Exception:
        later = []
    if later:
        lines.append("\nWhat the user said after the request (overrides it where they conflict):")
        lines += [f"  - {q.strip()[:500]}" for q in later]
    if m.decisions:
        lines.append("\nYour earlier decisions this mission:")
        lines += [f"  - {d}" for d in m.decisions[-6:]]
    return "\n".join(lines)


def _target(call) -> str | None:
    return (call.arguments or {}).get("task_id")


def _repeats_completed_goal(tasks, call) -> bool:
    """True if a proposed start_task just re-does a goal a worker in this mission
    already COMPLETED — the 'claim another, and another' loop. Compares the new
    title/request against each done task's title with difflib."""
    args = call.arguments or {}
    new = f"{args.get('title', '')} {args.get('request', '')}".strip().lower()
    if not new:
        return False
    for t in tasks:
        status = getattr(t, "status", None)
        status_val = str(getattr(status, "value", status) or "").lower()
        if status_val != "done":
            continue  # only a SUCCESSFULLY completed goal blocks a repeat; a
                      # failed/cancelled one may legitimately be retried
        title = (getattr(t, "title", "") or "").strip().lower()
        if title and difflib.SequenceMatcher(None, new, title).ratio() >= 0.7:
            return True
    return False


def review(m: Mission) -> str:
    """One manager check-in. Returns the manager's one-line note."""
    from ..config import load_provider
    from ..providers.base import Message
    from ..tools import all_schemas, execute
    from .runner import registry

    tasks = _tasks(m)
    schemas = [s for s in all_schemas() if s.get("name") in _REVIEW_TOOLS]
    messages = [Message(role="user", content=_snapshot(m, tasks))]
    provider = load_provider()
    note = ""
    for _ in range(_MAX_ROUNDS):
        from ..core import _complete_with_retry

        resp = _complete_with_retry(provider, messages, schemas, _SYSTEM, patient=True)
        if not resp.tool_calls:
            note = (resp.content or "").strip()
            break
        messages.append(Message(role="assistant", content=resp.content, tool_calls=resp.tool_calls))
        for call in resp.tool_calls:
            if call.name not in _REVIEW_TOOLS:
                result = f"error: {call.name} is not available during a check-in"
            elif call.name == "start_task" and _repeats_completed_goal(tasks, call):
                result = ("refused: a worker already COMPLETED this goal in this mission. A finished "
                          "single task is not a cue to start another just like it — the user asks for "
                          "each repetition. Do not re-spawn it; reply 'on track' / report and stop.")
            elif call.name == "start_task" and m.spawned >= _MAX_SPAWNED_TASKS:
                # Hard backstop against an endless retry/escalation loop — see
                # _MAX_SPAWNED_TASKS. The supervisor may still steer and cancel,
                # but not spawn more work for this mission.
                result = ("refused: this check-in has already started enough follow-up tasks "
                          f"({m.spawned}). Do not start more — if the remaining work can't be done, "
                          "accept the limitation and stop; the user will pick it up.")
            else:
                args = dict(call.arguments or {})
                if call.name == "send_thought" and args.get("thought"):
                    args["thought"] = "From the manager, reviewing your progress: " + str(args["thought"])
                result = execute(call.name, args)
                if call.name == "start_task" and not result.startswith(("error:", "refused:")):
                    m.spawned += 1
            if call.name != "task_status" and not result.startswith(("error:", "refused:")):
                what = {"send_thought": "steered", "cancel_task": "stopped",
                        "start_task": "started"}[call.name]
                detail = (call.arguments or {}).get("thought") or (call.arguments or {}).get("title") or ""
                decision = f"{what} {_target(call) or ''} {str(detail)[:140]}".replace("  ", " ").strip()
                m.decisions.append(decision)
                _log(decision)
                tid = _target(call)
                if tid:
                    registry().add_activity(tid, f"manager: {decision}")
            messages.append(Message(role="tool", content=result, tool_call_id=call.id))
    return note


def _supervise(m: Mission) -> None:
    from .. import conversations as conv_store, user_scope

    user_token = user_scope.set_current_user_id(m.user_id)
    conv_token = conv_store.set_current_id(m.conversation_id)
    mission_token = _MISSION.set(m)  # tasks it starts join this mission
    try:
        while True:
            m.wake.wait(SUPERVISE_EVERY)
            m.wake.clear()
            tasks = _tasks(m)
            if not tasks:
                return
            finished = all(t.is_terminal() for t in tasks)
            sig = _signature(tasks)
            quiet_for = time.monotonic() - m.last_review_at
            if sig == m.last_signature and not finished and quiet_for < QUIET_REVIEW:
                continue
            m.last_signature = sig
            m.last_review_at = time.monotonic()
            count = len(m.task_ids)
            try:
                review(m)
            except Exception as exc:
                print(f"[supervisor] review failed: {exc}", file=sys.stderr, flush=True)
            # Done when everything finished and the closing review started
            # nothing new.
            if finished and len(m.task_ids) == count:
                return
    finally:
        _MISSION.reset(mission_token)
        conv_store.reset_current_id(conv_token)
        user_scope.reset_current_user_id(user_token)
        with _lock:
            _missions.pop(m.id, None)
