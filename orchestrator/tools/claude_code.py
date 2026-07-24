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


def _claude_code(prompt: str, workspace: str | None = None, model: str | None = None) -> str:
    cwd, err = _resolve_workspace(workspace)
    if err:
        return err

    chosen_model = (model or "").strip() or _DEFAULT_MODEL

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
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        return "error: claude (Claude Code) is not installed or not on PATH"

    timed_out = False

    def _kill_on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        proc.kill()

    timer = threading.Timer(_TIMEOUT_SECONDS, _kill_on_timeout)
    timer.start()

    result_text: str | None = None
    is_error = False
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                # non-JSON lines (e.g. a stderr warning) — ignore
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
            elif etype == "result":
                result_text = event.get("result", "")
                subtype = str(event.get("subtype", ""))
                is_error = bool(event.get("is_error")) or subtype.startswith("error")

        proc.wait()
    finally:
        timer.cancel()

    if timed_out:
        return f"error: claude-code timed out after {_TIMEOUT_SECONDS}s"
    if result_text is None:
        return f"error: claude-code exited {proc.returncode} with no result"
    if is_error:
        return f"error: {result_text or 'claude-code reported an error'}"
    return result_text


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
    )
)
