"""Wait for something to become true, in ONE tool call.

Why this exists, concretely. Without it the only way to wait is
`run_shell("sleep N")`, and that is ruinous: each wait costs a tool turn out
of MAX_TOOL_TURNS *and* two provider round trips (decide to sleep, then decide
what to do next), and run_shell's 60s timeout caps a single sleep at ~55s. So
waiting fifteen minutes for a machine to boot costs roughly sixteen turns and
thirty-odd model calls.

Measured on a real task that set up a Windows server: about 60% of its thirty
turns went on `sleep 55` and status polls, it never reached the actual install
work, and it was killed by the turn cap — while the thing it was waiting for
came online moments later. The work wasn't hard; waiting was simply
unaffordable.

One call here replaces that whole loop: poll until the condition holds, then
return. Sixteen turns become one.
"""

import re
import sys
import time

from ..tasks import live_thoughts as _live_thoughts

from ..timeout_inspector import (
    DEFAULT_EXTENSION_GRACE_SECONDS,
    TimeoutInspectionContext,
    should_extend,
)
from . import run_shell as _shell
from .base import Tool
from .registry import register

# Long enough for the things people actually wait on — a machine booting, an
# agent registering, a deploy going live, a long build. Bounded so a wrong
# condition can't tie up a worker indefinitely.
_DEFAULT_TIMEOUT = 600.0
_MAX_TIMEOUT = 1800.0
_DEFAULT_INTERVAL = 15.0
_MIN_INTERVAL = 2.0
# Each individual check gets its own, shorter cap: a check that hangs must not
# eat the entire budget in one attempt.
_CHECK_TIMEOUT = 60.0
_MAX_OUTPUT = 2000


def _collapse_ws(s: str) -> str:
    """Runs of any whitespace -> one space, trimmed."""
    return re.sub(r"\s+", " ", s).strip()


def _matches(text: str, expect: str) -> bool:
    """Substring first, then regex. Substring covers most real conditions and
    never surprises anyone with metacharacters; regex is there when the
    condition genuinely needs it.

    Both are also tried against a whitespace-COLLAPSED copy, because the exact
    run of whitespace between fields is almost never what the caller meant and
    is routinely not what they can predict. Real incident: waiting on two AWS
    snapshots with

        check  = aws ec2 describe-snapshots ... --output text
        expect = "completed completed"

    never matched and span ~20 minutes of polling, because `--output text`
    separates list values with a TAB, so the real output was
    "completed\\tcompleted". The condition had genuinely been met at the third
    check. Nothing in the output hinted at the cause — both strings render
    identically in a terminal — and the progress inspector, reading an output
    that looked correct, twice EXTENDED the wait instead of stopping it.
    Collapsing whitespace on both sides makes the intended match succeed while
    still requiring the same tokens in the same order.
    """
    if expect in text:
        return True
    flat_text, flat_expect = _collapse_ws(text), _collapse_ws(expect)
    if flat_expect and flat_expect in flat_text:
        return True
    for haystack in (text, flat_text):
        try:
            if re.search(expect, haystack, re.I | re.S) is not None:
                return True
        except re.error:
            return False  # not valid regex — plain substring was the intent
    return False


def _via_device(command: str, cwd: str | None, cancel_event) -> tuple[int, str, str, str]:
    """One poll of the check, routed through the registry so it runs on the
    user's own device (and is policy-checked like any shell call). Used on a
    shared production server for non-owners, where running the check here
    would be a shell on the server. Returns the same (returncode, stdout,
    stderr, status) shape as run_shell.execute."""
    import re as _re

    from . import registry as _registry

    args = {"command": command}
    if cwd:
        args["cwd"] = cwd
    result = _registry.execute("run_shell", args, cancel_event=cancel_event)
    if result.startswith("error:") or result.startswith("refused:"):
        return 1, "", result, "error"
    m = _re.search(r"exit_code=(-?\d+)", result) or _re.search(r"\[exit code (-?\d+)\]", result)
    code = int(m.group(1)) if m else 0
    return code, result, "", "ok"


def _wait_for(
    check: str,
    expect: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
    interval_seconds: float = _DEFAULT_INTERVAL,
    cwd: str | None = None,
    cancel_event=None,
) -> str:
    from . import policy as _policy

    remote = _policy.enforced()  # production + non-owner: the check runs on THEIR device
    workdir, err = _shell.prepare(check, None if remote else cwd)
    if err:
        return err

    try:
        timeout = min(float(timeout_seconds or _DEFAULT_TIMEOUT), _MAX_TIMEOUT)
        interval = max(float(interval_seconds or _DEFAULT_INTERVAL), _MIN_INTERVAL)
    except (TypeError, ValueError):
        return "error: timeout_seconds and interval_seconds must be numbers"
    if timeout <= 0:
        return "error: timeout_seconds must be positive"

    command = check.strip()
    started = time.monotonic()
    attempts = 0
    last = ""
    extensions_used = 0
    # Soft budget: hitting it triggers an LLM inspect rather than an immediate
    # give-up. Extended in place when the inspector says the wait is still
    # legitimate (e.g. a slow boot that hasn't crossed the finish line yet).
    budget = timeout

    while True:
        attempts += 1
        if remote:
            returncode, stdout, stderr, status = _via_device(command, cwd, cancel_event)
        else:
            returncode, stdout, stderr, status = _shell.execute(
                command, workdir, min(_CHECK_TIMEOUT, budget), cancel_event
            )
        if status == "cancelled":
            return "(cancelled)"
        combined = (stdout or "") + (stderr or "")
        last = combined.strip() or f"(no output, exit code {returncode})"

        # With `expect`, the OUTPUT decides. Without it, the exit code does —
        # which is what makes `wait_for(check="nc -z host 22")` read naturally.
        satisfied = _matches(combined, expect) if expect else (returncode == 0 and status == "ok")
        if satisfied:
            waited = time.monotonic() - started
            return (
                f"condition met after {waited:.0f}s ({attempts} check"
                f"{'s' if attempts != 1 else ''}):\n{last[:_MAX_OUTPUT]}"
            )

        elapsed = time.monotonic() - started
        # Otherwise this looks frozen until it either finishes or times out —
        # the real complaint that led to this: no visibility while something
        # waits on a remote box. One line per check, with what the check
        # actually saw, so "is it still going" is answerable by looking.
        try:
            from .. import ui

            snippet = last.replace("\n", " ")[:160]
            ui.write_line(
                ui.sub_status_line(
                    ui.current_label(),
                    f"waiting ({elapsed:.0f}s, check {attempts}) — {snippet}",
                )
            )
        except Exception:
            pass  # heartbeat is best-effort — never let it break the actual wait
        if elapsed + interval >= budget:
            extend, result = should_extend(
                TimeoutInspectionContext(
                    tool_name="wait_for",
                    timeout_kind="wait",
                    elapsed_seconds=elapsed,
                    configured_timeout_seconds=float(timeout),
                    command_or_prompt=command,
                    recent_output=last[:_MAX_OUTPUT],
                    progress_events=[
                        f"check {attempts}: exit={returncode} status={status}"
                    ],
                    extension_round=extensions_used,
                    extra_notes=(
                        f"expect={expect!r}; interval={interval}s; "
                        "this is a polling wait — STUCK means give up, "
                        "PROGRESS means keep polling longer"
                    ),
                )
            )
            if extend:
                extensions_used += 1
                budget = elapsed + DEFAULT_EXTENSION_GRACE_SECONDS
                try:
                    from .. import ui

                    ui.write_line(
                        ui.sub_status_line(
                            ui.current_label(),
                            f"waiting: still progressing — extending "
                            f"(extension {extensions_used}): {result.reason}",
                        )
                    )
                except Exception:
                    pass
                # Fall through to the interval sleep and keep polling.
            else:
                return (
                    f"error: condition not met after {elapsed:.0f}s ({attempts} checks). "
                    f"Inspector: {result.reason}. Last output was:\n{last[:_MAX_OUTPUT]}\n"
                    "Decide whether to keep waiting, check something else, or report "
                    "this as blocked — do not simply retry the identical wait."
                )

        # Sleep in slices so cancellation lands promptly rather than at the end
        # of the interval.
        slept = 0.0
        while slept < interval:
            if cancel_event is not None and cancel_event.is_set():
                return "(cancelled)"
            if _live_thoughts.pending():
                return ("stopped waiting: the person sent a message while this wait was running. "
                        "Read it (it is delivered to you now) and act on it; start the wait again "
                        "afterwards if it is still needed.")
            time.sleep(min(1.0, interval - slept))
            slept += 1.0


register(
    Tool(
        name="wait_for",
        description=(
            "Wait until a condition becomes true, polling in a SINGLE tool call. "
            "Use this instead of run_shell('sleep N') whenever you need to wait for "
            "something — a server finishing boot, an agent registering, a deploy going "
            "live, a long install completing, a file appearing. Sleeping in a loop wastes "
            "a tool turn and two model calls per wait and will exhaust your turn budget "
            "before the real work starts. "
            "Give a `check` command and either an `expect` string to look for in its "
            "output, or nothing — in which case it waits for the command to exit 0. "
            "Returns as soon as the condition holds, or reports what the last check "
            "showed if it times out. "
            "Never use this to wait for aanya's OWN running process to restart, reload, "
            "or for its own pid to die/change after you edit aanya's own source code — "
            "the auto-reloader intentionally defers restarting for as long as this task "
            "counts as busy, with no cap, so that condition can never become true while "
            "this call (or this task) is still running. It will just keep extending and "
            "going nowhere. Verify a self-edit some other way (re-read the diff, a "
            "syntax/compile check, a quick test) instead."
        ),
        parameters={
            "type": "object",
            "properties": {
                "check": {
                    "type": "string",
                    "description": (
                        "Shell command run repeatedly until the condition holds. Keep it "
                        "quick and read-only, e.g. a status query or a connectivity probe."
                    ),
                },
                "expect": {
                    "type": "string",
                    "description": (
                        "Text to look for in the check's output (substring, or a regex if "
                        "it isn't found literally). Omit to wait for exit code 0 instead."
                    ),
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": (
                        f"Give up after this long. Default {int(_DEFAULT_TIMEOUT)}, "
                        f"maximum {int(_MAX_TIMEOUT)}."
                    ),
                },
                "interval_seconds": {
                    "type": "number",
                    "description": (
                        f"Seconds between checks. Default {int(_DEFAULT_INTERVAL)}, "
                        f"minimum {int(_MIN_INTERVAL)}."
                    ),
                },
                "cwd": {
                    "type": "string",
                    "description": "Directory to run the check in. Defaults to the home directory.",
                },
            },
            "required": ["check"],
        },
        handler=_wait_for,
    )
)
