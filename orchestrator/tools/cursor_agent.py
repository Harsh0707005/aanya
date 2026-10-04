import json
import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from ..coding_concurrency import CodingSlotCancelled, acquire_coding_slot
from ..timeout_inspector import (
    DEFAULT_EXTENSION_GRACE_SECONDS,
    TimeoutInspectionContext,
    should_extend,
)
from .base import Tool
from .registry import register

# Was a flat 900s kill regardless of activity — real incident: cursor-agent was
# genuinely mid-edit when the clock ran out and got reported as "failed" even
# though it was working the whole time. Replaced with an IDLE timeout: killed
# only after this long with NO new output at all (a real hang), not on a fixed
# wall-clock regardless of what it's doing. Refreshed on every line read from
# the subprocess, so a long but genuinely active run — several minutes into a
# slow install/build with nothing printed in between tool calls — survives.
#
# Hitting idle/total no longer auto-kills: the default LLM is asked whether
# the process looks stuck vs still progressing (see timeout_inspector). Stuck
# → kill; progress → grant a grace extension (no fixed extension count —
# the stuck-check is the guard).
_IDLE_TIMEOUT_SECONDS = 300
# Still bounded overall, so something that keeps printing SOMETHING forever
# (a stuck retry loop, runaway output) without ever actually finishing can't
# run indefinitely. Generous — matches the ceiling already used elsewhere in
# this project for a long-running remote job (aws_integration's ssm_run_command).
_MAX_TOTAL_SECONDS = 3600
_MAX_RECENT_LINES = 80


def _resolve_workspace(workspace: str | None) -> tuple[str | None, str | None]:
    """Resolve the workspace path to a real cwd.

    Returns (cwd, error) — exactly one is non-None. Expands `~` and env
    vars. If a value still contains unresolvable shell syntax after
    expansion (e.g. the model passed `/Users/$(whoami)`, command
    substitution, backticks, or an undefined `$VAR` that doesn't expand
    here), fall back to the default home workspace rather than erroring —
    the model was clearly reaching for "this machine", and a bogus workspace
    string shouldn't cost a whole turn. Only a syntactically-clean path that
    simply doesn't exist is treated as a real error (likely a genuine typo
    of a specific directory the model meant).
    """
    if not workspace or not workspace.strip():
        return str(Path.home()), None

    expanded = os.path.expanduser(os.path.expandvars(workspace.strip()))

    if "$" in expanded or "`" in expanded:
        return str(Path.home()), None

    path = Path(expanded)
    if not path.is_dir():
        return None, f"error: no such directory: {workspace}"
    return str(path), None


def _describe(event: dict) -> str | None:
    for kind, details in (event.get("tool_call") or {}).items():
        if not isinstance(details, dict):
            continue
        if details.get("description"):
            return details["description"]
        args = details.get("args") or {}
        if args.get("command"):
            return args["command"]
        if args.get("path"):
            verb = "reading" if "read" in kind.lower() else "editing"
            return f"{verb} {args['path']}"
        return kind
    return None


def _assistant_text(event: dict) -> str | None:
    """The text of a cursor-agent `assistant` message event, or None. With
    --stream-partial-output these arrive cumulatively, so the LAST non-empty
    one is the agent's full final message (its own summary of what it did)."""
    content = (event.get("message") or {}).get("content") or []
    if not isinstance(content, list):
        return None
    text = "".join(
        b.get("text", "") for b in content
        if isinstance(b, dict) and b.get("type") == "text"
    ).strip()
    return text or None


def _cursor_agent(prompt: str, workspace: str | None = None, cancel_event=None) -> str:
    cwd, err = _resolve_workspace(workspace)
    if err:
        return err

    try:
        with acquire_coding_slot(
            tool_name="cursor_agent",
            prompt=prompt,
            cancel_event=cancel_event,
        ):
            return _cursor_agent_locked(prompt, cwd, cancel_event)
    except CodingSlotCancelled:
        return "(cancelled)"


def _cursor_agent_locked(prompt: str, cwd: str, cancel_event=None) -> str:
    try:
        proc = subprocess.Popen(
            [
                "cursor-agent",
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--stream-partial-output",
                "--trust",
                "--force",
            ],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        return "error: cursor-agent is not installed or not on PATH"

    timed_out = False
    timeout_kind: str | None = None  # "idle" or "total", set only if timed_out
    timeout_diagnosis: str = ""
    cancelled = False
    # Refreshed by the reader loop below on every line — a single-float mutable
    # cell shared with the watchdog thread. Plain assignment/read of a float
    # reference is atomic under the GIL, so no lock is needed for this kind of
    # monitoring-only value.
    last_activity = [time.monotonic()]
    recent_lines: deque[str] = deque(maxlen=_MAX_RECENT_LINES)
    progress_events: deque[str] = deque(maxlen=_MAX_RECENT_LINES)
    extensions_used = [0]
    total_deadline = [_MAX_TOTAL_SECONDS]

    # A single polling watchdog thread, not a one-shot Timer, because it has to
    # react to THREE independent stop conditions: idle timeout, the absolute
    # ceiling, and the task's cancel_event being set by the user mid-run (e.g.
    # "cancel that, build with claude instead"). `for line in proc.stdout`
    # below blocks on readline and cannot itself notice cancel_event if
    # cursor-agent goes quiet between events — only something outside that
    # loop, polling on its own schedule, can kill the process promptly
    # regardless of how the subprocess is behaving. Checked every 0.25s so a
    # cancellation takes effect almost immediately.
    #
    # Idle/total hits no longer kill immediately: the process is left running
    # while the default LLM inspects recent output. Stuck → kill; progress →
    # extend. Cancel still kills immediately (user intent, not a timeout).
    def _watchdog() -> None:
        nonlocal timed_out, cancelled, timeout_kind, timeout_diagnosis
        start = time.monotonic()
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                proc.kill()
                return
            now = time.monotonic()
            idle_for = now - last_activity[0]
            elapsed = now - start
            hit_idle = idle_for >= _IDLE_TIMEOUT_SECONDS
            hit_total = elapsed >= total_deadline[0]
            if not (hit_idle or hit_total):
                time.sleep(0.25)
                continue

            kind = "idle" if hit_idle else "total"
            activity_before = last_activity[0]
            try:
                from .. import ui

                ui.write_line(
                    ui.sub_status_line(
                        ui.current_label(),
                        f"cursor-agent: {kind} timeout — inspecting whether stuck or still progressing",
                    )
                )
            except Exception:
                pass

            extend, result = should_extend(
                TimeoutInspectionContext(
                    tool_name="cursor_agent",
                    timeout_kind=kind,
                    elapsed_seconds=elapsed,
                    idle_seconds=idle_for if kind == "idle" else None,
                    configured_timeout_seconds=(
                        float(_IDLE_TIMEOUT_SECONDS)
                        if kind == "idle"
                        else float(_MAX_TOTAL_SECONDS)
                    ),
                    command_or_prompt=prompt,
                    recent_output="\n".join(recent_lines),
                    progress_events=list(progress_events),
                    extension_round=extensions_used[0],
                    extra_notes=f"workspace={cwd}",
                )
            )
            # Fresh output arrived while we were asking — treat as progress.
            if last_activity[0] > activity_before:
                extend = True
            if extend:
                extensions_used[0] += 1
                last_activity[0] = time.monotonic()
                total_deadline[0] = elapsed + DEFAULT_EXTENSION_GRACE_SECONDS
                try:
                    from .. import ui

                    ui.write_line(
                        ui.sub_status_line(
                            ui.current_label(),
                            f"cursor-agent: still progressing — extending "
                            f"(extension {extensions_used[0]}): {result.reason}",
                        )
                    )
                except Exception:
                    pass
                continue

            timed_out = True
            timeout_kind = kind
            timeout_diagnosis = result.reason
            proc.kill()
            return

    watchdog = threading.Thread(target=_watchdog, daemon=True)
    watchdog.start()

    result_text = None
    is_error = False
    last_assistant = None  # cursor's own running summary, as a fallback
    last_raw = None        # last non-JSON stdout line, for diagnostics
    for line in proc.stdout:
        last_activity[0] = time.monotonic()  # ANY output counts as "still working"
        line = line.strip()
        if not line:
            continue
        recent_lines.append(line)
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            last_raw = line
            continue

        etype = event.get("type")
        if etype == "tool_call" and event.get("subtype") == "started":
            desc = _describe(event)
            if desc:
                progress_events.append(desc)
                from .. import ui

                ui.write_line(
                    ui.sub_status_line(ui.current_label(), f"cursor-agent: {desc}")
                )
        elif etype == "assistant":
            last_assistant = _assistant_text(event) or last_assistant
        elif etype == "result":
            result_text = event.get("result", "")
            is_error = bool(event.get("is_error"))

    proc.wait()

    if cancelled:
        # Not an "error:"/"refused:" result — this was a deliberate user
        # cancellation, not a failure, so it must not trigger the tool-failed
        # status line/announcement. core.run's own cancel_event check (right
        # after this call returns) is what actually stops the run; this string
        # is mostly for the action log, since the model rarely sees it.
        return "(cancelled)"
    if timed_out:
        diagnosis = f" — {timeout_diagnosis}" if timeout_diagnosis else ""
        if timeout_kind == "idle":
            return (
                f"error: cursor-agent produced no output for {_IDLE_TIMEOUT_SECONDS}s "
                f"(inspector judged it stuck{diagnosis}) and was stopped"
            )
        return (
            f"error: cursor-agent ran past {_MAX_TOTAL_SECONDS}s and the inspector "
            f"judged it stuck{diagnosis}; it was stopped"
        )
    if result_text is not None:
        return f"error: {result_text}" if is_error else result_text

    # No terminal `result` event. This does NOT mean nothing happened — cursor
    # often does the work (edits, commit, push) and then exits without a clean
    # result event (e.g. a final lint/build step fails, or it just exits
    # non-zero). Discarding its own summary here is what made the caller think
    # the tool "broke" and wastefully redo the whole task / fall back to manual
    # shell searching. So surface cursor's last message instead of a
    # content-free error, and tell the caller to VERIFY rather than redo.
    rc = proc.returncode
    if last_assistant:
        if rc not in (0, None):
            return (
                f"cursor-agent exited with code {rc} without a final status line, but it "
                f"DID run and reported the following about what it did:\n\n{last_assistant}\n\n"
                "The work may already be complete. VERIFY the actual state before assuming "
                "it failed — for a commit/push check `git status` and `git log -1`, otherwise "
                "read the specific files it changed. Do NOT redo the whole task from scratch, "
                "and do NOT hand-roll manual file searches to replicate its work."
            )
        return last_assistant
    tail = f" Last output: {last_raw}" if last_raw else ""
    return f"error: cursor-agent exited {rc} with no result.{tail}"


register(
    Tool(
        name="cursor_agent",
        aliases={'instruction': 'prompt', 'task': 'prompt', 'request': 'prompt', 'cwd': 'workspace', 'path': 'workspace'},
        description=(
            "Delegate ANY technical or device-related task to Cursor's autonomous coding "
            "agent. This is the general-purpose tool for anything involving this machine's "
            "filesystem, code, shell, or operating system — not just writing code. Use it for: "
            "creating, updating, deleting, reading, listing, searching, or inspecting files and "
            "directories (including things like 'what files are here', 'how many files in X', "
            "'find files matching Y'); implementing new code, features, or functionality; "
            "running shell commands; installing, uninstalling, updating, or configuring "
            "applications, packages, or system settings; checking system/device state (disk "
            "space, running processes, OS/hardware info, etc.); or any other software "
            "development, sysadmin, or dev-tooling task. If a request needs information from or "
            "action on this actual device, use this tool to get it done yourself rather than "
            "asking the user to do it or describing how they'd do it. NOTE: for a simple, single "
            "deterministic command you already know (counting/listing/inspecting files, a quick "
            "system query, opening an app/URL/folder), prefer the faster, cheaper run_shell tool — "
            "reserve this cursor_agent tool for open-ended, multi-step, or code-writing work that "
            "actually benefits from an autonomous agent. The agent has full "
            "read/write/shell access to the target workspace and carries out the task "
            "autonomously with no further confirmation, so give it a clear, complete "
            "instruction."
        ),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "A clear, complete natural-language instruction describing exactly what to do.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Absolute path to the directory to operate in. Defaults to the user's home directory if omitted — pass this explicitly whenever the task targets a specific project or folder.",
                },
            },
            "required": ["prompt"],
        },
        handler=_cursor_agent,
        # Not concurrency-safe: spawns a long autonomous agent that mutates the workspace.
        parallel_safe=False,
    )
)
