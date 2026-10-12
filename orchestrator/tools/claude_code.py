"""Delegate a dev/tech task to Claude Code (Anthropic's coding agent) headless.

This mirrors cursor_agent.py exactly in shape and blast radius — full
read/write/shell access to the workspace, no human-in-the-loop confirmation —
but uses Claude Code (`claude -p`, https://code.claude.com/docs/en/headless)
as the underlying agent instead of Cursor. cursor_agent stays the DEFAULT;
this is only for when the user explicitly asks for Claude Code.
"""

import json
import re
import os
import subprocess
import sys
import threading
import time
from collections import deque

from ..coding_concurrency import CodingSlotCancelled, acquire_coding_slot
from ..timeout_inspector import (
    DEFAULT_EXTENSION_GRACE_SECONDS,
    TimeoutInspectionContext,
    should_extend,
)
from .base import Tool
from .cursor_agent import _resolve_workspace  # reuse identical workspace handling
from .registry import register

# Was a flat 900s kill regardless of activity — real incident: claude-code was
# genuinely mid-edit (writing .env.example) when the clock ran out and got
# reported as "failed" even though it was working the whole time. Replaced
# with an IDLE timeout: killed only after this long with NO new output at all
# (a real hang), not on a fixed wall-clock regardless of what it's doing.
# Refreshed on every line read from the subprocess, so a long but genuinely
# active run — several minutes into a slow install/build with nothing printed
# between tool calls — survives. Mirrors cursor_agent.py exactly.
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

# Claude Code's own default is Opus 4.8 (capable but pricey). We pin Sonnet 5
# as the default for delegated dev work; a different model is used only when
# the caller passes `model` explicitly (i.e. the user asked for one).
_DEFAULT_MODEL = "claude-sonnet-5"


def _describe(event: dict) -> str | None:
    """Pull a one-line 'what it's doing now' from a Claude Code assistant event.

    Claude's stream-json assistant messages carry content blocks; tool_use
    blocks have a name (Bash/Edit/Read/Write/...) and an input dict.
    """
    message = event.get("message") or {}
    content = message.get("content") or []
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name = block.get("name") or "tool"
        args = block.get("input") or {}
        if isinstance(args, dict):
            if args.get("command"):
                return f"running: {args['command']}"
            if args.get("file_path"):
                verb = "reading" if str(name).lower() == "read" else "editing"
                return f"{verb} {args['file_path']}"
            if args.get("path"):
                return f"{name}: {args['path']}"
        return str(name)
    return None


def _assistant_text(event: dict) -> str | None:
    """The text content of a Claude Code `assistant` message event, or None —
    the agent's own running summary, kept as a fallback for when no clean
    terminal `result` event arrives."""
    content = (event.get("message") or {}).get("content") or []
    if not isinstance(content, list):
        return None
    text = "".join(
        b.get("text", "") for b in content
        if isinstance(b, dict) and b.get("type") == "text"
    ).strip()
    return text or None


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _claude_code(
    prompt: str,
    workspace: str | None = None,
    model: str | None = None,
    resume_session: str | None = None,
    cancel_event=None,
) -> str:
    cwd, err = _resolve_workspace(workspace)
    if err:
        return err
    resume = (resume_session or "").strip() or None
    if resume and not _SESSION_ID_RE.match(resume):
        return f"error: resume_session {resume_session!r} is not a Claude Code session id"

    session_out: list[str] = []
    try:
        with acquire_coding_slot(
            tool_name="claude_code",
            prompt=prompt,
            cancel_event=cancel_event,
        ):
            text = _claude_code_locked(prompt, cwd, model, cancel_event, resume, session_out)
    except CodingSlotCancelled:
        return "(cancelled)"
    # A follow-up in the SAME session keeps everything the agent already read
    # and did. Without this every follow-up (a "finish the last step", a redo
    # after a stall) started a fresh session that re-read the brief and the
    # project from scratch.
    if session_out and text != "(cancelled)":
        text += (
            f"\n\n[claude-code session {session_out[-1]}: to follow up on this same work, "
            f'call claude_code again with resume_session="{session_out[-1]}" and the same '
            "workspace; it continues with everything it already knows]"
        )
    return text


def _claude_code_locked(
    prompt: str,
    cwd: str,
    model: str | None = None,
    cancel_event=None,
    resume_session: str | None = None,
    session_out: list | None = None,
) -> str:
    chosen_model = (model or "").strip() or _DEFAULT_MODEL

    # The orchestrator loads .env (which contains ANTHROPIC_API_KEY) into
    # os.environ at startup, and Claude Code always prefers an API key env var
    # over the user's OAuth subscription login — so stripping it makes headless
    # runs bill to the user's Claude subscription instead of API credits.
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)

    try:
        proc = subprocess.Popen(
            [
                "claude",
                "-p",
                prompt,
                "--model",
                chosen_model,
                "--output-format",
                "stream-json",
                "--verbose",
                "--dangerously-skip-permissions",
                *(["--resume", resume_session] if resume_session else []),
            ],
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        return "error: claude (Claude Code) is not installed or not on PATH"

    timed_out = False
    timeout_kind: str | None = None  # "idle" or "total", set only if timed_out
    timeout_diagnosis: str = ""
    cancelled = False
    # Refreshed by the reader loop below on every line — see cursor_agent.py
    # for the full rationale (identical mechanism, mirrored here).
    last_activity = [time.monotonic()]
    recent_lines: deque[str] = deque(maxlen=_MAX_RECENT_LINES)
    progress_events: deque[str] = deque(maxlen=_MAX_RECENT_LINES)
    extensions_used = [0]
    total_deadline = [_MAX_TOTAL_SECONDS]
    # Background shell tasks Claude Code is waiting on (its stream reports them
    # as `system/background_tasks_changed`). A long build or render often gets
    # backgrounded, the agent ends its turn, and the CLI resumes it when the
    # task finishes, with nothing printed in between. That silence is waiting,
    # not a hang: before this, the idle check killed such runs (5 in two weeks,
    # 15-65 min each) and aanya then paid for a fresh session to redo the work.
    pending_background = [0]

    # Polling watchdog, not a one-shot Timer — see cursor_agent.py for the full
    # rationale (same pattern, mirrored here). It must react to THREE
    # independent stop conditions (idle timeout, the absolute ceiling, and
    # cancel_event set mid-run by the user), and `for line in proc.stdout`
    # below can't itself notice cancel_event while blocked on readline with
    # the subprocess quiet. Idle/total hits inspect via the default LLM before
    # any kill — stuck terminates, progress extends.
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
            if hit_idle and not hit_total and pending_background[0] > 0:
                # Waiting on its own background task: quiet by design. The
                # absolute ceiling still applies.
                last_activity[0] = now
                continue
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
                        f"claude-code: {kind} timeout — inspecting whether stuck or still progressing",
                    )
                )
            except Exception:
                pass

            extend, result = should_extend(
                TimeoutInspectionContext(
                    tool_name="claude_code",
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
                    extra_notes=(
                        f"workspace={cwd}; model={chosen_model}; "
                        f"background tasks still running: {pending_background[0]} "
                        "(Claude Code ends its turn while a background task runs and "
                        "resumes when it finishes, so a turn that ended 'waiting for "
                        "the notification' is normal while this is above 0)"
                    ),
                )
            )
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
                            f"claude-code: still progressing — extending "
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

    result_text: str | None = None
    is_error = False
    last_assistant = None  # claude-code's own running summary, as a fallback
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
            # non-JSON lines (e.g. a stderr warning) — keep as diagnostic
            last_raw = line
            continue

        etype = event.get("type")
        if etype == "system" and event.get("subtype") == "init" and session_out is not None:
            sid = event.get("session_id")
            if isinstance(sid, str) and sid and sid not in session_out:
                session_out.append(sid)
        if etype == "system" and event.get("subtype") == "background_tasks_changed":
            tasks = event.get("tasks")
            pending_background[0] = len(tasks) if isinstance(tasks, list) else 0
        if etype == "assistant":
            desc = _describe(event)
            if desc:
                progress_events.append(desc)
                from .. import ui

                ui.write_line(
                    ui.sub_status_line(ui.current_label(), f"claude-code: {desc}")
                )
            last_assistant = _assistant_text(event) or last_assistant
        elif etype == "result":
            result_text = event.get("result", "")
            subtype = str(event.get("subtype", ""))
            is_error = bool(event.get("is_error")) or subtype.startswith("error")

    proc.wait()

    if cancelled:
        # Deliberate cancellation, not a failure — must not read as "error:"/
        # "refused:" (that would wrongly trigger the tool-failed status/
        # announcement). core.run's own cancel_event check right after this
        # call is what actually stops the run.
        return "(cancelled)"
    if timed_out:
        diagnosis = f" — {timeout_diagnosis}" if timeout_diagnosis else ""
        if timeout_kind == "idle":
            return (
                f"error: claude-code produced no output for {_IDLE_TIMEOUT_SECONDS}s "
                f"(inspector judged it stuck{diagnosis}) and was stopped"
            )
        return (
            f"error: claude-code ran past {_MAX_TOTAL_SECONDS}s and the inspector "
            f"judged it stuck{diagnosis}; it was stopped"
        )
    if result_text is not None:
        return f"error: {result_text or 'claude-code reported an error'}" if is_error else result_text

    # No terminal `result` event — but the work may well be done. Surface
    # claude-code's own last message rather than a content-free error, so the
    # caller verifies instead of redoing the whole task. (See cursor_agent for
    # the full rationale — this mirrors it.)
    rc = proc.returncode
    if last_assistant:
        if rc not in (0, None):
            return (
                f"claude-code exited with code {rc} without a final status line, but it "
                f"DID run and reported the following about what it did:\n\n{last_assistant}\n\n"
                "The work may already be complete. VERIFY the actual state before assuming "
                "it failed — for a commit/push check `git status` and `git log -1`, otherwise "
                "read the specific files it changed. Do NOT redo the whole task from scratch, "
                "and do NOT hand-roll manual file searches to replicate its work."
            )
        return last_assistant
    tail = f" Last output: {last_raw}" if last_raw else ""
    return f"error: claude-code exited {rc} with no result.{tail}"


register(
    Tool(
        name="claude_code",
        aliases={'instruction': 'prompt', 'task': 'prompt', 'request': 'prompt', 'cwd': 'workspace', 'path': 'workspace'},
        description=(
            "Delegate a technical/dev task to Claude Code (Anthropic's coding agent) running "
            "headless on this machine, INSTEAD of Cursor. Same capabilities and autonomy as "
            "cursor_agent — full read/write/shell access to the workspace, carries out the task "
            "with no further confirmation — just backed by Claude Code rather than Cursor. "
            "IMPORTANT: cursor_agent is the DEFAULT for all technical/dev work. Only use this "
            "claude_code tool when the user EXPLICITLY asks for Claude Code (e.g. 'use claude "
            "code to ...', 'do this with claude code'). If the user did not name Claude Code, use "
            "cursor_agent, not this. Give a clear, complete instruction, and pass workspace "
            "explicitly whenever the task targets a specific project or folder (defaults to the "
            "user's home directory). By default it runs on Claude Sonnet 5; only pass the `model` "
            "argument if the user explicitly asks for a specific/different model."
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
                "model": {
                    "type": "string",
                    "description": "Which model Claude Code should run on. Defaults to claude-sonnet-5. ONLY set this when the user explicitly asks for a specific/different model (e.g. 'use opus', 'use claude-opus-4-8') — otherwise omit it and the default Sonnet 5 is used.",
                },
                "resume_session": {
                    "type": "string",
                    "description": "Continue an earlier Claude Code session instead of starting a new one. Every result ends with its session id; pass it here for any follow-up on the same work (finish a remaining step, fix what it reported, retry after it was stopped). It keeps everything it already read and did, so the prompt only needs the follow-up itself.",
                },
            },
            "required": ["prompt"],
        },
        handler=_claude_code,
        # Not concurrency-safe: spawns a long autonomous agent that mutates the workspace.
        parallel_safe=False,
    )
)
