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
from typing import Callable

from . import store

_POLL_SECONDS = 20
# Scheduled runs get the full toolset EXCEPT manager/task tools — a scheduled
# job runs the work itself, it doesn't dispatch background tasks or nest.
_EXCLUDE = {"start_task", "list_tasks", "task_status", "cancel_task"}

# notifier(job: dict, result: str) — how a finished scheduled run is surfaced.
Notifier = Callable[[dict, str], None]


def _mac_notify(title: str, message: str) -> None:
    msg = (message or "").strip().replace("\n", " ")[:200] or "(done)"
    try:
        subprocess.run(
            ["osascript", "-e",
             f"display notification {json.dumps(msg)} with title {json.dumps(title)}"],
            capture_output=True, timeout=6,
        )
    except Exception:
        pass


def _default_notifier(job: dict, result: str) -> None:
    _mac_notify(f"aanya · {job['title']}", result)
    print(f"[schedule] ran '{job['title']}' (#{job['id']}): "
          f"{(result or '').strip()[:200]}", file=sys.stderr, flush=True)


_notifier: Notifier = _default_notifier


def set_notifier(notifier: Notifier) -> None:
    """Install how finished scheduled runs are surfaced (e.g. the voice loop
    speaks them). Defaults to a macOS notification + stderr line."""
    global _notifier
    _notifier = notifier


def _run_job(job: dict) -> None:
    from ..core import run as core_run

    print(f"[schedule] firing '{job['title']}' (#{job['id']})", file=sys.stderr, flush=True)
    try:
        result = core_run(
            job["request"],
            source=f"schedule:{job['id']}:{job['title']}",
            exclude_tools=_EXCLUDE,
        )
    except Exception as exc:  # a job failing must never take down the loop
        result = f"error: the scheduled task failed: {exc}"
    try:
        _notifier(job, result)
    except Exception as exc:
        print(f"[schedule] notifier error: {exc}", file=sys.stderr, flush=True)


def tick() -> int:
    """Run every job that's currently due. Returns how many fired."""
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
