import subprocess
from pathlib import Path

from .base import Tool
from .registry import register

_TIMEOUT_SECONDS = 900


def _cursor_agent(prompt: str, workspace: str | None = None) -> str:
    cwd = None
    if workspace:
        cwd = Path(workspace).expanduser()
        if not cwd.is_dir():
            return f"error: no such directory: {workspace}"
        cwd = str(cwd)

    try:
        result = subprocess.run(
            ["cursor-agent", "-p", prompt, "--output-format", "text", "--trust"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return f"error: cursor-agent timed out after {_TIMEOUT_SECONDS}s"
    except FileNotFoundError:
        return "error: cursor-agent is not installed or not on PATH"

    if result.returncode != 0:
        return f"error: cursor-agent exited {result.returncode}: {result.stderr.strip() or result.stdout.strip()}"

    return result.stdout.strip()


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
                    "description": "Absolute path to the directory to operate in. Defaults to the current working directory if omitted.",
                },
            },
            "required": ["prompt"],
        },
        handler=_cursor_agent,
    )
)
