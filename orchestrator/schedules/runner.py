"""The scheduler loop: poll for due jobs, run each through the normal agent
loop (core.run) exactly as if the user had asked, then notify the result.

Runs in two places, safely (the store's SKIP LOCKED claim prevents double-fire):
  - as a daemon thread inside aanya-voice / aanya-chat (fires while they're up),
  - as the standalone `aanya-scheduler` process (fires when nothing else is up).
"""

import json
import subprocess
import sys
import threading
import time

from . import store

_POLL_SECONDS = 20


def _run_job(job: dict) -> None:
    """Fire a due schedule as a BACKGROUND WORKER (via the task runner) rather
    than running it inline — so a long scheduled job never blocks the poll loop
    or anything else, multiple due jobs run concurrently (capped by the worker
    pool), and it gets the worker infrastructure (cancellation, review, and
    result surfacing through whatever's listening). Tagged source_kind='schedule'
    so it's attributed as a scheduled run, and returns immediately."""
    from ..tasks import runner as task_runner

    print(f"[schedule] dispatching '{job['title']}' (#{job['id']}) as a background worker",
          file=sys.stderr, flush=True)
    # The fired run's outcome lands in the durable task shadow under
    # source 'schedule:<id>:<title>' — that IS the run history the read-only
    # /monitors API reads back (see schedules/store.runs_for).
    task_runner.dispatch(title=job["title"], request=job["request"], source_kind="schedule")


def notification_sink(kind: str, task, detail: str = "") -> None:
    """A task-runner event sink for the standalone daemon: post a macOS
    notification when a scheduled worker finishes/fails (the interactive
    processes set their own sinks — speak / print — so this is daemon-only)."""
    if kind not in ("done", "failed"):
        return
    body = (task.result if kind == "done" else task.error) or ""
    body = body.strip().replace("\n", " ")[:200] or "(done)"
    try:
        subprocess.run(
            ["osascript", "-e",
             f"display notification {json.dumps(body)} with title {json.dumps('aanya · ' + task.title)}"],
            capture_output=True, timeout=6,
        )
    except Exception:
        pass
    print(f"[schedule] '{task.title}' {kind}: {body}", file=sys.stderr, flush=True)


def tick() -> int:
    """Dispatch every job that's currently due (non-blocking). Returns how many."""
    fired = 0
    while True:
        job = store.claim_due()
        if job is None:
            return fired
        _run_job(job)
        fired += 1


def run_forever() -> None:
    print("[schedule] scheduler running.", file=sys.stderr, flush=True)
    while True:
        try:
            tick()
        except Exception as exc:
            print(f"[schedule] tick error: {exc}", file=sys.stderr, flush=True)
        time.sleep(_POLL_SECONDS)


def start_background() -> None:
    """Start the scheduler as a daemon thread (for use inside aanya-voice /
    aanya-chat). Idempotent-ish: safe to run alongside the standalone daemon."""
    threading.Thread(target=run_forever, daemon=True).start()
