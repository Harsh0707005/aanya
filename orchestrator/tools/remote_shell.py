"""remote_shell: work on a server through ONE kept-open shell.

The machine is one the person saved with `machines` (an SSH server, or a
machine running aanya's agent). The shell stays open between calls, so `cd`,
environment variables and running programs persist, and a command costs the
time it takes to run, not a new login each time.

  run        type a command into the shell and wait for it (up to timeout)
  read       collect more output from a command that outlived its timeout
  interrupt  stop what is running (the shell is reopened; cwd resets)
  put / get  copy a file between your working folder and the machine
  close      drop the connection

SSH goes out from aanya's server (remote_exec.py); for an agent machine the
same actions travel over its device link (the agent's `shell_session`).
"""

from __future__ import annotations

from pathlib import Path

from .. import machines, remote_exec, ui
from .base import Tool
from .registry import register

_DEFAULT_TIMEOUT = 120
_MAX_TIMEOUT = 1800
_MAX_GET_BYTES = 200 * 1024 * 1024


def _beat(name: str):
    def on_wait(buffered: str) -> None:
        tail = " ".join((buffered or "").strip().splitlines()[-1:])[-160:]
        ui.write_line(ui.sub_status_line(ui.current_label(), f"{name}: still running" + (f" — {tail}" if tail else "")))

    return on_wait


def _known(m: dict) -> str:
    notes = machines.render_notes(m)
    return f"\n[what you already know about {m['name']}]\n{notes}\n" if notes else ""


def _format(m: dict, res: dict, timeout: int) -> str:
    name = m["name"]
    if res.get("busy"):
        return (f"error: a command is still running in the shell on {name}. Use action='read' to collect "
                "its output, or action='interrupt' to stop it, before sending another.")
    if res.get("idle"):
        return f"Nothing is running on {name}; there is no more output to read."
    out = (res.get("output") or "").strip("\n")
    head = f"[on {name}" + (f", {m.get('os')}" if m.get("os") else "") + "]"
    if res.get("fresh_shell"):
        head += " (new shell: it starts in the home directory)" + _known(m)
    code = res.get("exit_code")
    if code is None and not res.get("shell_closed"):
        return (f"{head}\n{remote_exec._clip(out) or '(no output yet)'}\n"
                f"[still running after {timeout}s — it keeps going. Call action='read' to collect more, "
                "or action='interrupt' to stop it.]")
    if res.get("shell_closed"):
        return f"{head}\n{remote_exec._clip(out)}\n[the shell on the machine closed; the next call opens a new one]"
    body = remote_exec._clip(out) or "(no output)"
    if code == 0:
        return f"{head}\n{body}"
    return f"{head}\n{body}\n[exit code {code}]"


def _agent_device(m: dict):
    from ..device_registry import registry

    if not m.get("device_id"):
        return None
    owner = machines._owner()
    live = registry.list_live(owner)
    for d in live:  # a snapshot copy connects as "<id>-<suffix>"
        if d.device_id == m["device_id"]:
            return d
    return None


def _agent_call(m: dict, args: dict, timeout: float):
    from .. import device_link

    dev = _agent_device(m)
    if dev is None:
        return None, (f"error: {m['name']} is not connected right now (its agent is offline or still "
                      "starting). If the machine is stopped, start it; a new machine takes a minute or "
                      "two after boot. Check with machines(action='list').")
    if "shell_session" not in (dev.capabilities or ()):
        return None, f"error: the agent on {m['name']} is too old for a kept-open shell; use run_shell(device='{m['name']}', ...)."
    res = device_link.hub.call(dev.user_id, dev.device_id, "shell_session", args, timeout_s=timeout + 15)
    if not res.get("ok"):
        return None, f"error: {res.get('error')}"
    payload = res.get("payload") or {}
    if payload.get("still_running"):
        payload["exit_code"] = None
    return payload, None


def _remote_shell(machine: str, action: str = "run", command: str | None = None,
                  timeout_seconds: int | None = None, local_path: str | None = None,
                  remote_path: str | None = None, cancel_event=None) -> str:
    m = machines.find(machine)
    if m is None:
        names = ", ".join(x["name"] for x in machines.all_machines()) or "none saved yet"
        return (f"error: no machine called '{machine}'. Saved machines: {names}. Add one with "
                "machines(action='add', ...) for SSH, or machines(action='agent_script', ...) to install aanya's agent.")
    action = (action or "run").strip().lower()
    try:
        timeout = int(timeout_seconds or _DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = _DEFAULT_TIMEOUT
    timeout = max(5, min(timeout, _MAX_TIMEOUT))
    is_agent = m["kind"] == "agent"

    try:
        if action in ("run", "read", "interrupt", "close"):
            if action == "run" and not (command or "").strip():
                return "error: 'command' is required for action='run'."
            if is_agent:
                payload, err = _agent_call(
                    m, {"action": action, "command": command or "", "timeout": timeout}, timeout)
                if err:
                    return err
                if action in ("interrupt", "close"):
                    return f"Stopped what was running on {m['name']}; the next command starts in a new shell."
                machines.touch(m["id"])
                return _format(m, payload, timeout)
            if action == "close":
                closed = remote_exec.drop(m["id"])
                return f"Closed the connection to {m['name']}." if closed else f"No connection to {m['name']} was open."
            sess = remote_exec.session_for(m)
            if action == "interrupt":
                sess.interrupt()
                return f"Stopped what was running on {m['name']}; the next command starts in a new shell."
            if action == "read":
                res = sess.read(timeout, cancel_event, _beat(m["name"]))
            else:
                res = sess.run(command, timeout, cancel_event, _beat(m["name"]))
            m["os"] = sess.os or m.get("os")
            return _format(m, res, timeout)

        if action in ("put", "get"):
            from .. import user_workspace

            if not (remote_path or "").strip():
                return "error: 'remote_path' (the path on the machine) is required."
            if action == "put":
                src, err = user_workspace.confine(local_path or "")
                if err:
                    return err
                if src is None or not src.is_file():
                    return f"error: no such file in your working folder: {local_path}"
                if is_agent:
                    from .. import device_exec

                    dev = _agent_device(m)
                    if dev is None:
                        return f"error: {m['name']} is not connected right now."
                    saved, err = device_exec._push_chunks(dev, src, src.name, remote_path)
                    return err or f"Copied {src.name} to {m['name']}:{saved}"
                target = remote_exec.session_for(m).put(src, remote_path)
                return f"Copied {src.name} to {m['name']}:{target}"
            folder = user_workspace.subdir("files")
            name = user_workspace.safe_filename(Path(remote_path.replace("\\", "/")).name or "file")
            if local_path:
                dest, err = user_workspace.confine(local_path)
                if err:
                    return err
                if dest is not None and dest.is_dir():
                    dest = user_workspace.unique_destination(dest, name)
            else:
                dest = user_workspace.unique_destination(folder, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if is_agent:
                from .. import device_exec

                dev = _agent_device(m)
                if dev is None:
                    return f"error: {m['name']} is not connected right now."
                err = device_exec._pull_chunks(dev, remote_path, dest, 0)
                if err:
                    return err
                size = dest.stat().st_size
            else:
                size = remote_exec.session_for(m).get(remote_path, dest, _MAX_GET_BYTES)
            return f"Copied {m['name']}:{remote_path} ({size} bytes) to {dest}"

        return "error: action must be one of run, read, interrupt, put, get, close."
    except remote_exec.RemoteError as exc:
        return f"error: {exc}"
    except Exception as exc:  # a dropped connection, a missing remote file
        if not is_agent:
            remote_exec.drop(m["id"])
        return f"error: {type(exc).__name__}: {exc}"


register(Tool(
    name="remote_shell",
    aliases={"cmd": "command", "name": "machine", "server": "machine", "host": "machine",
             "timeout": "timeout_seconds", "path": "remote_path"},
    description=(
        "Work on a server or other remote machine through ONE shell that stays open: the working "
        "directory, environment and running programs persist between calls, and each command comes "
        "back as fast as the machine runs it. This is the way to do anything on a machine saved with "
        "`machines` (installing, configuring, deploying, checking logs, fixing) — prefer it over a "
        "cloud provider's run-command API, which costs a round trip per command. action='run' sends "
        "a command (bash on Linux/macOS, PowerShell on Windows) and waits up to timeout_seconds "
        "(default 120, max 1800); a command that takes longer keeps running and action='read' "
        "collects the rest; action='interrupt' stops it. Start long jobs in the background "
        "(nohup … &) and check on them. action='put' / 'get' copy a file between your working folder "
        "and the machine. What you learned about the machine before is shown when a shell opens; "
        "save new findings with machines(action='note'). Secrets are never arguments: the saved "
        "password or key is used automatically."
    ),
    parameters={
        "type": "object",
        "properties": {
            "machine": {"type": "string", "description": "The saved machine's name (see machines(action='list'))."},
            "action": {"type": "string", "enum": ["run", "read", "interrupt", "put", "get", "close"],
                       "description": "Default run."},
            "command": {"type": "string", "description": "For run: the command(s) to type into the shell. Multi-line is fine."},
            "timeout_seconds": {"type": "integer", "description": "How long to wait for run/read (default 120, max 1800)."},
            "local_path": {"type": "string", "description": "put: the file in your working folder. get: where to save it (default: your files folder)."},
            "remote_path": {"type": "string", "description": "put/get: the path on the machine (put: a folder or a full path)."},
        },
        "required": ["machine"],
    },
    handler=_remote_shell,
    parallel_safe=False,
))
