import json
import subprocess
import sys
import threading
from pathlib import Path

from .base import Tool
from .registry import register

_TIMEOUT_SECONDS = 900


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
    cwd = Path(workspace).expanduser() if workspace else Path.home()
    if not cwd.is_dir():
        return f"error: no such directory: {workspace}"
    cwd = str(cwd)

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
                    print(f"    ↳ cursor-agent: {desc}", file=sys.stderr, flush=True)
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
            "Delegate a technical/development task to Cursor's autonomous coding agent. "
            "Use this whenever the request involves creating, updating, deleting, or reading "
            "files; implementing new code, features, or functionality; installing or "
            "uninstalling applications or packages on the device; or any other "
            "software-development or dev-tooling task. The agent has full read/write/shell "
            "access to the target workspace and carries out the task autonomously with no "
            "further confirmation, so give it a clear, complete instruction."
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
