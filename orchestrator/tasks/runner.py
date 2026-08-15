"""Runs dispatched tasks as background worker threads.

Each worker just runs the normal agent loop (core.run) on the task's request,
in its own thread, so the manager/voice loop never blocks. At most _MAX_PARALLEL
run at once; extras stay QUEUED until a slot frees.

Supervision is event-driven, not polled: a task fires an event on finish,
failure, or (once) if it runs past the watchdog threshold. IMPORTANT: the
watchdog only NOTIFIES — it never cancels. A task is cancelled only when the
user explicitly asks (cancel_task -> task.cancel_event.set()).
"""

import sys
import threading
from typing import Callable

from . import progress as task_progress
from .registry import Task, TaskRegistry, TaskStatus

_MAX_PARALLEL = 5
_WATCHDOG_SECONDS = 240  # 4 min: fire a one-shot "still working" notice, do NOT cancel

# Names of the manager-only tools workers must NOT see (no nested task-spawning).
MANAGER_ONLY_TOOLS = {"start_task", "list_tasks", "task_status", "cancel_task"}

# The reviewer + adjudication loop runs ONLY for code-specific tasks — ones
# that built a tool or changed/updated code. Those are where an independent
# review catches real bugs; running it on research/lookup answers adds cost for
# little gain. A task counts as code work if the worker used one of these.
CODE_TOOLS = {"create_tool", "cursor_agent", "claude_code"}

_registry = TaskRegistry()
_slots = threading.BoundedSemaphore(_MAX_PARALLEL)

# Event kinds passed to the sink: "started", "done", "failed", "slow",
# "cancelled", "tool_failed" (a tool call inside the task errored — fired at
# most once per task so a retry loop doesn't spam repeated notices). `detail`
# carries extra context for the kind (e.g. the failed tool's name for
# "tool_failed"); empty string when not applicable.
EventSink = Callable[[str, Task, str], None]


def _default_sink(kind: str, task: Task, detail: str = "") -> None:
    print(f"[tasks] event: {kind} — {task.id} '{task.title}' {detail}".rstrip(), file=sys.stderr, flush=True)


_event_sink: EventSink = _default_sink


def set_event_sink(sink: EventSink) -> None:
    """Install the callback that reacts to task events (the voice loop uses this
    to queue spoken announcements). Runs on the worker's thread — keep it quick
    and thread-safe (e.g. just enqueue)."""
    global _event_sink
    _event_sink = sink


def registry() -> TaskRegistry:
    return _registry


def _emit(kind: str, task: Task, detail: str = "") -> None:
    try:
        _event_sink(kind, task, detail)
    except Exception as exc:  # a bad sink must never take down a worker
        print(f"[tasks] event sink error: {exc}", file=sys.stderr, flush=True)


def dispatch(title: str, request: str, voice: bool = True, source_kind: str = "task") -> Task:
    """Create a task and start it in the background. Returns immediately.
    source_kind tags the run's `source` (default 'task'; the scheduler passes
    'schedule' so scheduled runs are attributed as scheduled, not conversation)."""
    task = _registry.create(title=title, request=request)
    # Attribute this task to any active /ask/stream session on this thread so
    # the worker's later status lines reach the thin client that spawned it.
    try:
        from .. import activity

        activity.note_task(task.id)
    except Exception:
        pass
    thread = threading.Thread(target=_run_task, args=(task, voice, source_kind), daemon=True)
    thread.start()
    return task


def _run_task(task: Task, voice: bool, source_kind: str = "task") -> None:
    import time

    # Blocks here (task stays QUEUED) until a slot frees.
    _slots.acquire()
    try:
        # Opportunistic cleanup of orphaned/idle worker sessions left behind if
        # a previous process exited hard. Best-effort — never load-bearing.
        try:
            from ..terminal.sessions import reap_stale

            reap_stale()
        except Exception:
            pass

        # If the user cancelled while it was queued, abort before doing any work.
        if task.cancel_event.is_set():
            _registry.update(task.id, status=TaskStatus.CANCELLED, finished_at=time.time())
            _emit("cancelled", task)
            return

        _registry.update(task.id, status=TaskStatus.RUNNING, started_at=time.time())
        _emit("started", task)  # terminal-only banner (not spoken); groups the worker's output
        task_progress.set_current(task.id)  # lets task_progress find this task from tool calls

        watchdog = threading.Timer(_WATCHDOG_SECONDS, _emit, args=("slow", task))
        watchdog.daemon = True
        watchdog.start()

        # Imported lazily to avoid a circular import (core -> tools -> runner).
        from ..core import run as core_run

        # Track which tools the worker used, so review runs only on code tasks.
        used_tools: set[str] = set()
        # A worker can silently try a bad/nonexistent tool, hit "error:", and
        # switch approach with nothing audible to show for it. Speak the FIRST
        # such failure per task (a heads-up, not a play-by-play — a retry loop
        # failing repeatedly shouldn't spam the user with the same notice).
        failure_announced = False

        def _on_tool_start(tool_name: str) -> None:
            used_tools.add(tool_name)
            # Live activity, for free, for every task — no worker cooperation
            # needed. task_progress (below) lets a worker add richer notes on
            # top of this, but this alone already answers "what's it doing".
            _registry.add_activity(task.id, f"using {tool_name.replace('_', ' ')}...")

        def _on_tool_result(tool_name: str, result: str) -> None:
            nonlocal failure_announced
            failed = result.startswith("error:") or result.startswith("refused:")
            snippet = result.strip().replace("\n", " ")
            if len(snippet) > 160:
                snippet = snippet[:157] + "..."
            outcome = "failed" if failed else "done"
            _registry.add_activity(task.id, f"{tool_name.replace('_', ' ')} {outcome} — {snippet}")
            if failed and not failure_announced:
                failure_announced = True
                _emit("tool_failed", task, tool_name)

        run_source = f"{source_kind}:{task.id}:{task.title}"
        try:
            result = core_run(
                task.request,
                voice=voice,
                source=run_source,
                cancel_event=task.cancel_event,
                exclude_tools=MANAGER_ONLY_TOOLS,
                on_tool_start=_on_tool_start,
                on_tool_result=_on_tool_result,
            )
        except Exception as exc:
            watchdog.cancel()
            _registry.update(
                task.id, status=TaskStatus.FAILED, error=str(exc), finished_at=time.time()
            )
            _emit("failed", task)
            return

        watchdog.cancel()
        if task.cancel_event.is_set():
            _registry.update(task.id, status=TaskStatus.CANCELLED, finished_at=time.time())
            _emit("cancelled", task)
        elif not (used_tools & CODE_TOOLS):
            # Not a code task (no tool-build / code change) — skip review; it's
            # only worth the cost on generated/changed code.
            _registry.update(task.id, status=TaskStatus.DONE, result=result, finished_at=time.time())
            _emit("done", task)
        else:
            # Code task: independent reviewer sub-agent — an unbiased pass over
            # the generated/changed code to catch bugs/failure before reporting.
            from .review import SEVERE, adjudicate, review

            _registry.add_activity(task.id, "independent review in progress...")
            _emit("reviewing", task)  # visible + spoken: the reviewer is now checking this
            verdict, severity, note = review(task.request, result)
            rechecked = False
            # Severe concern -> hand it back to aanya (developer answering a
            # reviewer) to fix or push back before the user hears the result.
            if verdict == "concerns" and severity in SEVERE:
                if task.cancel_event.is_set():
                    _registry.update(task.id, status=TaskStatus.CANCELLED, finished_at=time.time())
                    _emit("cancelled", task)
                    return
                result = adjudicate(task.request, result, note, source=run_source)
                rechecked = True
            _registry.update(
                task.id,
                status=TaskStatus.DONE,
                result=result,
                review=(verdict, severity, note),
                rechecked=rechecked,
                finished_at=time.time(),
            )
            _emit("done", task)
    finally:
        # Each background task gets its own PTY session (keyed by task id);
        # tear it down here so a long-running process started mid-task can't
        # outlive the worker. No-op if the task never opened one.
        try:
            from ..terminal.sessions import teardown_for_task

            teardown_for_task(task.id)
        except Exception as exc:
            print(
                f"[tasks] terminal session teardown error for {task.id}: {exc}",
                file=sys.stderr,
                flush=True,
            )
        task_progress.set_current(None)
        _slots.release()
