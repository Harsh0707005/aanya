"""workspace_shell: run a command inside the person's own folder on the
shared server.

On the shared server `run_shell` and `terminal` run on the person's computer,
and the coding agents run here in the person's workspace. Between the two
there was nothing: a helper that had just cloned a repository or made a file
here could not run `ls`, a test, a converter or a build on it. In 30 days of
real use it tried anyway 274 times (run_shell with where='server') and was
refused each time.

This is that missing shell. The command runs in the SAME sandbox the coding
agents use (orchestrator/agent_sandbox.py): it sees the system read-only, the
person's workspace read-write and nothing else of the host; it gets a minimal
environment with no server secrets and no agent credentials; its memory is
capped (agent_cgroup). It fails closed: no sandbox, no command.

Offered to the model only for a person with a server workspace (core.run
hides it otherwise): in dev, and for the owner, run_shell already runs where
the files are, and calling this just runs that.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading

from .. import agent_cgroup, agent_sandbox, user_workspace
from .base import Tool
from .registry import register

_DEFAULT_TIMEOUT = 120
_MAX_TIMEOUT = 900
_MAX_CHARS = 20_000


def _clip(text: str) -> str:
    if len(text) <= _MAX_CHARS:
        return text
    head, tail = text[: _MAX_CHARS // 4], text[-(_MAX_CHARS * 3 // 4):]
    return f"{head}\n… [{len(text) - _MAX_CHARS} characters left out] …\n{tail}"


def _sandboxed(command: str, cwd: str, user_id=None) -> tuple[list[str] | None, dict | None, str | None]:
    """The bubblewrap command for one shell line, or an error. Never runs a
    confined person's command outside the sandbox."""
    if not (agent_sandbox.enabled() and agent_sandbox.available()):
        return None, None, (
            "error: a shell in the workspace is not available on this server right now (its sandbox "
            "is not installed), so nothing was run. Use read_file / make_file for files here, or a "
            "coding agent for a build."
        )
    workspace = user_workspace.root(user_id)
    home = agent_sandbox.agent_home(user_id)
    env = agent_sandbox.sandbox_env("shell", home)
    argv = agent_sandbox.bwrap_argv("shell", ["/bin/bash", "-lc", command], cwd, workspace, home, env)
    return argv, env, None


def _workspace_shell(command: str, cwd: str = "", timeout_seconds: int = _DEFAULT_TIMEOUT) -> str:
    command = (command or "").strip()
    if not command:
        return "error: command is empty."
    try:
        timeout = max(5, min(_MAX_TIMEOUT, int(timeout_seconds or _DEFAULT_TIMEOUT)))
    except (TypeError, ValueError):
        timeout = _DEFAULT_TIMEOUT

    if re.search(r"\brembg\b|\bu2net", command):
        return ("error: not run. Cutting a subject out of a photo is edit_file(files=[the original photo], steps=[{\"do\": \"remove_background\"}]): a better model, "
                "10 to 20 seconds, the people's own pixels untouched, and it attaches the result. Add {\"background\": \"#FFD6E0\"} for a colour or a picture behind them.")

    if not user_workspace.confined():
        # The owner, or a one-person dev setup: the files are on this machine
        # and run_shell is the same thing.
        from .run_shell import _run_shell

        return _run_shell(command, cwd or None)

    root = user_workspace.root()
    workdir, err = user_workspace.confine(cwd or None, default=root)
    if err or workdir is None:
        return f"error: {err or 'that folder cannot be used'}"
    if not workdir.is_dir():
        return f"error: no such folder in the workspace: {workdir}"

    argv, env, err = _sandboxed(command, str(workdir))
    if err:
        return err

    allowance = agent_cgroup.Allowance("shell")
    try:
        proc = subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", start_new_session=True, preexec_fn=allowance.preexec_fn(),
        )
    except OSError as exc:
        allowance.finish()
        return f"error: could not start the command: {exc}"

    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    timer = threading.Timer(timeout, kill)
    timer.daemon = True
    timer.start()
    try:
        out, _ = proc.communicate()
    finally:
        timer.cancel()
    killed_for_memory = allowance.finish()

    out = _clip((out or "").rstrip())
    if timed_out.is_set():
        return (f"error: timed out after {timeout}s and was stopped. Output so far:\n{out}" if out
                else f"error: timed out after {timeout}s and was stopped.")
    if killed_for_memory:
        return ("error: the command used more memory than one run is allowed here and was stopped."
                + (f" Output so far:\n{out}" if out else ""))
    if proc.returncode != 0:
        return f"[exit code {proc.returncode}]\n{out}" if out else f"[exit code {proc.returncode}]"
    return out or "(no output)"


register(
    Tool(
        name="workspace_shell",
        aliases={"cmd": "command", "workdir": "cwd", "workspace": "cwd", "timeout": "timeout_seconds"},
        description=(
            "Run a shell command HERE on the server, inside this person's own working folder (the "
            "one in your request context: files/, projects/, out/). Use it for anything done to "
            "files that live in that folder: list or inspect them, run a script or the tests of a "
            "cloned repository, convert a file, build a document, install a package for a script "
            "(pip/npm install into the folder). It is sandboxed: it sees only that folder, has "
            "internet access, and has none of the person's computer and no credentials. "
            "run_shell and terminal are different: they run on the person's OWN computer, and "
            "cannot see this folder. Git with the person's GitHub goes through git_repo, not this. "
            "A long build or a multi-file change is still a coding agent's job. Give cwd as a path "
            "inside the workspace (default: its top). Default timeout 120 s, up to 900."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The shell command to run (bash)."},
                "cwd": {"type": "string", "description": "Folder inside the workspace to run in. Default: the workspace's top folder."},
                "timeout_seconds": {"type": "integer", "description": "Stop the command after this many seconds (default 120, max 900)."},
            },
            "required": ["command"],
        },
        handler=_workspace_shell,
        parallel_safe=False,
    )
)
