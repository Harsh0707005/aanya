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

from . import spec as spec_mod
from . import store

_POLL_SECONDS = 20


_PRECHECK_TIMEOUT_SECONDS = 120
_PRECHECK_FAILURES_BEFORE_SURFACING = 3
_PRECHECK_BRIEF_CHARS = 4000


def _dispatch(job: dict, request: str) -> None:
    from ..tasks import runner as task_runner

    print(f"[schedule] dispatching '{job['title']}' (#{job['id']}) as a background worker",
          file=sys.stderr, flush=True)
    # The fired run's outcome lands in the durable task shadow under
    # source 'schedule:<id>:<title>' — that IS the run history the read-only
    # /monitors API reads back (see schedules/store.runs_for).
    from .. import user_scope

    # Dispatch AS the job's owner: tasks/runner.dispatch captures the current
    # identity, so without this a scheduled job of any user would run as the
    # scheduler loop's own identity (the owner) — reading the owner's memory
    # and using the owner's credentials on a shared server.
    with user_scope.acting_as(job.get("user_id")):
        task_runner.dispatch(title=job["title"], request=request, source_kind="schedule",
                             conversation_id=job.get("conversation_id"))


def run_precheck_tool(tool: str, args: dict, timeout: float = _PRECHECK_TIMEOUT_SECONDS, user_id=None) -> str:
    """Execute the precheck's tool call directly through the registry — no
    model involved — bounded by a timeout so a hung integration can't stall
    the poll loop. A timeout or exception comes back as an `error:` string,
    which the decision logic treats as 'did not fire, keep the baseline'."""
    from ..tools import load_tools
    from ..tools import registry

    result: dict = {}

    def _work():
        try:
            load_tools()
            result["out"] = registry.execute(tool, dict(args or {}))
        except Exception as exc:  # noqa: BLE001 — surfaced as an error string
            result["out"] = f"error: precheck {tool} raised {type(exc).__name__}: {exc}"

    import contextvars

    from .. import user_scope

    # The check runs on its own thread: bind the job owner's identity there
    # (a bare thread starts with an empty context), so the check uses THEIR
    # credentials and device, subject to the same tool policy as any call.
    def _bound():
        with user_scope.acting_as(user_id):
            _work()

    t = threading.Thread(target=contextvars.copy_context().run, args=(_bound,), daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return f"error: precheck {tool} did not finish within {int(timeout)}s"
    return str(result.get("out", ""))


def _run_job(job: dict) -> bool:
    """Fire a due schedule as a BACKGROUND WORKER (via the task runner) rather
    than running it inline — so a long scheduled job never blocks the poll loop
    or anything else, multiple due jobs run concurrently (capped by the worker
    pool), and it gets the worker infrastructure (cancellation, review, and
    result surfacing through whatever's listening). Tagged source_kind='schedule'
    so it's attributed as a scheduled run, and returns immediately.

    With a precheck on the job (spec['precheck'], see spec.py), the worker is
    dispatched ONLY when the zero-LLM check says the watched state changed /
    appeared / matched; otherwise this records the fingerprint and returns
    without spending a single model call. Returns True when a worker was
    dispatched."""
    precheck = job.get("precheck") or (job.get("spec") or {}).get("precheck")
    if not precheck:
        _dispatch(job, job["request"])
        return True

    output = run_precheck_tool(precheck["tool"], precheck.get("args") or {}, user_id=job.get("user_id"))
    previous = job.get("last_check_fingerprint")
    fire, fingerprint, reason = spec_mod.evaluate_precheck(precheck, output, previous)

    if spec_mod.is_error_output(output):
        failures = int(job.get("check_failures") or 0) + 1
        head = (output.strip().splitlines() or [output])[0][:200]
        if failures >= _PRECHECK_FAILURES_BEFORE_SURFACING:
            # A persistently broken precheck must not silently mute the
            # monitor: hand the worker the error once, then start counting
            # again from zero.
            print(f"[schedule] precheck for '{job['title']}' (#{job['id']}) failed {failures}x in a row; "
                  f"dispatching the worker to surface it: {head}", file=sys.stderr, flush=True)
            store.record_check(job["id"], None, failed=False, fired=True)
            _dispatch(job, job["request"] + (
                "\n\nNOTE: this job's automatic precheck "
                f"({precheck['tool']}) has failed {failures} times in a row with: {head}\n"
                "Do the check yourself this run, and if the precheck itself is misconfigured, fix it "
                "with update_schedule (or report what is wrong)."
            ))
            return True
        print(f"[schedule] precheck for '{job['title']}' (#{job['id']}) errored ({failures}x): {head}",
              file=sys.stderr, flush=True)
        store.record_check(job["id"], None, failed=True)
        return False

    store.record_check(job["id"], fingerprint, failed=False, fired=fire)
    if not fire:
        print(f"[schedule] '{job['title']}' (#{job['id']}): precheck {reason} — no worker dispatched",
              file=sys.stderr, flush=True)
        return False

    print(f"[schedule] '{job['title']}' (#{job['id']}): precheck {reason}", file=sys.stderr, flush=True)
    brief = job["request"] + (
        f"\n\nPrecheck result (already fetched by {precheck['tool']}, {reason}; "
        "do not re-run the same read):\n" + output[:_PRECHECK_BRIEF_CHARS]
    )
    _dispatch(job, brief)
    return True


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
    """Run every job that's currently due (non-blocking). Returns how many actually
    dispatched a worker (a precheck that found nothing new counts as zero)."""
    fired = 0
    while True:
        job = store.claim_due()
        if job is None:
            return fired
        if _run_job(job):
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
