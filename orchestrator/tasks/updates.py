"""Progress updates nobody has to ask for.

15% of what people typed to aanya on the shared server was "what's the
status?" or "why is it taking so long?". A background task's activity log is
there the whole time, but it reads like "using run_shell..."; nobody was told,
in words, what had been done and what was left.

While a task runs, a timer wakes at AANYA_TASK_UPDATE_FIRST (35 s) and then
every AANYA_TASK_UPDATE_EVERY (60 s). Listeners that send a message (WhatsApp)
hear one only every few minutes; the apps show each in place of the last. When there is something new to say it
asks the cheap model for one or two plain sentences from the task's recent
steps, stores them on the task (`Task.update`), and tells whoever is waiting:

  - the desktop app, as a `task_update` socket event shown under the message
    that started the work (a NEW event type, so an older app ignores it
    instead of mistaking it for a task status)
  - WhatsApp and anything else that registered with `add_listener`

It never changes a task's status, never writes a chat exchange and never
blocks the worker. Any failure here just means no update that round.
`AANYA_TASK_UPDATES=0` turns it off.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from typing import Callable

from ..providers.base import Message

_SYSTEM = """You write the progress update for a person waiting on a task their assistant is doing in the background.

You get the task, how long it has run, and the assistant's recent steps (oldest first). Write ONE or TWO short sentences in plain words:
- what is finished so far, with real numbers or names when the steps show them
- what it is doing right now
- what is still to come, only if the steps make that clear

Rules:
- Say only what the steps support. No guessing, no "almost done" unless the steps show the last stage.
- No tool names, ids, file paths, byte counts, code or technical terms. "Reading each job posting", not "calling browser_evaluate".
- If something failed and another way is being tried, say so simply.
- Do not promise a time. Do not greet, apologise or offer anything. No "Update:" label.
- Speak as the assistant: "I've ...", "I'm ...".
- If the steps show nothing worth telling yet, reply with exactly: NOTHING"""

_LISTENERS: list[Callable] = []
_STEPS = 30
_LISTENER_GAP = 290.0      # seconds between updates that arrive as a message
_SKIP_PREFIXES = ("update:",)


def enabled() -> bool:
    return (os.environ.get("AANYA_TASK_UPDATES") or "1").strip().lower() not in ("0", "off", "false", "no")


def _seconds(name: str, default: float) -> float:
    try:
        return max(5.0, float(os.environ.get(name) or default))
    except ValueError:
        return default


def add_listener(fn: Callable) -> None:
    """fn(task, text) is called for every update, on the timer's thread."""
    if fn not in _LISTENERS:
        _LISTENERS.append(fn)


def _provider():
    try:
        from ..config import provider_for_role

        return provider_for_role("utility")
    except Exception:
        from ..config import load_provider

        return load_provider()


def _steps(task, since: float) -> tuple[list[str], int]:
    """Recent activity lines, and how many of them are newer than `since`."""
    lines, fresh = [], 0
    for a in list(getattr(task, "activity", None) or [])[-_STEPS:]:
        msg = " ".join(str(a.get("message") or "").split())
        if not msg or msg.startswith(_SKIP_PREFIXES):
            continue
        lines.append(msg[:220])
        if float(a.get("ts") or 0) > since:
            fresh += 1
    return lines, fresh


def compose(task, *, provider=None, since: float = 0.0) -> str | None:
    """The update text, or None when there is nothing new worth saying."""
    lines, fresh = _steps(task, since)
    if not lines or (since and fresh == 0):
        return None
    minutes = max(1, round(task.elapsed_seconds() / 60))
    prompt = (
        f"Task: {task.title}\n"
        f"What was asked: {' '.join((task.request or '').split())[:700]}\n"
        f"Running for: {minutes} min\n\n"
        "Recent steps:\n" + "\n".join(f"- {line}" for line in lines)
    )
    response = (provider or _provider()).complete([Message(role="user", content=prompt)], system=_SYSTEM)
    text = " ".join((response.content or "").split()).strip().strip('"')
    if not text or text.upper().startswith("NOTHING") or len(text) < 12:
        return None
    text = text[:400]
    try:
        from ..humanise import auto as _humanise_auto

        text = _humanise_auto.polish_short(text)
    except Exception:
        pass
    try:  # a non-owner never sees partner or tool names, same as in replies
        from .. import public_surface

        if public_surface.should_scrub(getattr(task, "user_id", None)):
            text = public_surface.scrub_answer(text)
    except Exception:
        pass
    return text


def publish(task, text: str) -> None:
    task.update = {"text": text, "at": time.time(), "elapsed_seconds": round(task.elapsed_seconds())}
    try:
        from .. import ws_hub

        ws_hub.broadcast_task_update(task, text)
    except Exception:
        pass
    try:      # the phone has no socket: it hears this on the stream of the message that started the work
        from .. import activity

        activity.publish({"type": "task_update", "task_id": task.id, "text": text}, task_id=task.id)
    except Exception:
        pass
    told = getattr(task, "_listeners_told", None)
    if task.elapsed_seconds() < _LISTENER_GAP / 2 or (told and time.time() - told < _LISTENER_GAP):
        return
    task._listeners_told = time.time()
    for fn in list(_LISTENERS):
        try:
            fn(task, text)
        except Exception as exc:
            print(f"[tasks] update listener error: {exc}", file=sys.stderr, flush=True)


def tick(task, *, provider=None) -> str | None:
    """One round: compose and publish. Returns what was sent, if anything."""
    if task.is_terminal() or getattr(task, "waiting_input", None):
        return None
    last = (getattr(task, "update", None) or {}).get("at") or 0.0
    try:
        from .. import user_scope

        with user_scope.acting_as(getattr(task, "user_id", None)):
            text = compose(task, provider=provider, since=last)
    except Exception as exc:
        print(f"[tasks] progress update failed for {task.id}: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return None
    if not text or task.is_terminal():
        return None
    publish(task, text)
    return text


def watch(task) -> Callable[[], None]:
    """Start the update timer for a running task. Returns a function that
    stops it; call it when the task ends."""
    stop = threading.Event()
    # Only work a person is waiting on: a scheduled job or a monitor's run
    # has nobody watching, and would cost a model call every few minutes.
    if not enabled() or getattr(task, "source_kind", "task") != "task":
        return stop.set

    def loop() -> None:
        wait = _seconds("AANYA_TASK_UPDATE_FIRST", 35)
        every = _seconds("AANYA_TASK_UPDATE_EVERY", 60)
        while not stop.wait(wait):
            if task.is_terminal():
                return
            tick(task)
            wait = every

    threading.Thread(target=loop, name=f"task-updates-{task.id}", daemon=True).start()
    return stop.set
