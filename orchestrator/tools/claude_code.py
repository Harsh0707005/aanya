"""Delegate a dev/tech task to Claude Code (Anthropic's coding agent) headless.

This mirrors cursor_agent.py exactly in shape and blast radius — full
read/write/shell access to the workspace, no human-in-the-loop confirmation —
but uses Claude Code (`claude -p`, https://code.claude.com/docs/en/headless)
as the underlying agent instead of Cursor. cursor_agent stays the DEFAULT;
this is only for when the user explicitly asks for Claude Code.
"""

import json
import os
import subprocess
import sys
import threading
import time

from .base import Tool
from .cursor_agent import _resolve_workspace  # reuse identical workspace handling
from .registry import register

_TIMEOUT_SECONDS = 900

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


def _claude_code(prompt: str, workspace: str | None = None, model: str | None = None, cancel_event=None) -> str:
    cwd, err = _resolve_workspace(workspace)
    if err:
        return err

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
    cancelled = False

    # Polling watchdog, not a one-shot Timer — see cursor_agent.py for the full
    # rationale (same pattern, mirrored here). It must react to two independent
    # stop conditions (timeout, and cancel_event set mid-run by the user), and
    # `for line in proc.stdout` below can't itself notice cancel_event while
    # blocked on readline with the subprocess quiet.
    def _watchdog() -> None:
        nonlocal timed_out, cancelled
        deadline = time.monotonic() + _TIMEOUT_SECONDS
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                proc.kill()
                return
            if time.monotonic() >= deadline:
                timed_out = True
                proc.kill()
                return
            time.sleep(0.25)

    watchdog = threading.Thread(target=_watchdog, daemon=True)
    watchdog.start()

    result_text: str | None = None
    is_error = False
    last_assistant = None  # claude-code's own running summary, as a fallback
    last_raw = None        # last non-JSON stdout line, for diagnostics
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # non-JSON lines (e.g. a stderr warning) — keep as diagnostic
            last_raw = line
            continue

        etype = event.get("type")
        if etype == "assistant":
            desc = _describe(event)
            if desc:
                from .. import ui

                print(
                    ui.sub_status_line(ui.current_label(), f"claude-code: {desc}"),
                    file=sys.stderr,
                    flush=True,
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
        return f"error: claude-code timed out after {_TIMEOUT_SECONDS}s"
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
            },
            "required": ["prompt"],
        },
        handler=_claude_code,
        # Not concurrency-safe: spawns a long autonomous agent that mutates the workspace.
        parallel_safe=False,
    )
)
