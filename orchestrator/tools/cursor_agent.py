import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from .base import Tool
from .registry import register

_TIMEOUT_SECONDS = 900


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


def _cursor_agent(prompt: str, workspace: str | None = None) -> str:
    cwd, err = _resolve_workspace(workspace)
    if err:
        return err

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

    def _kill_on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        proc.kill()

    timer = threading.Timer(_TIMEOUT_SECONDS, _kill_on_timeout)
    timer.start()

    result_text = None
    is_error = False
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            if event.get("type") == "tool_call" and event.get("subtype") == "started":
                desc = _describe(event)
                if desc:
                    from .. import ui

                    print(
                        ui.sub_status_line(ui.current_label(), f"cursor-agent: {desc}"),
                        file=sys.stderr,
                        flush=True,
                    )
            elif event.get("type") == "result":
                result_text = event.get("result", "")
                is_error = bool(event.get("is_error"))

        proc.wait()
    finally:
        timer.cancel()

    if timed_out:
        return f"error: cursor-agent timed out after {_TIMEOUT_SECONDS}s"
    if result_text is None:
        return f"error: cursor-agent exited {proc.returncode} with no result"
    if is_error:
        return f"error: {result_text}"
    return result_text


register(
    Tool(
        name="cursor_agent",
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
    )
)
