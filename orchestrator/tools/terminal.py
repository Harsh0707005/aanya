"""terminal — a persistent, PTY-backed shell session, distinct from run_shell.

run_shell is deliberately hermetic: a fresh, isolated process per call, gone
the instant it returns. That's right for one-off deterministic commands but
wrong for anything that needs state to carry over (a changed directory, an
exported env var, an activated virtualenv) or that outlives a single call (a
dev server, an SSH tunnel, a file watcher, an interactive REPL like psql or
python). This tool is a real terminal you keep typing into across many calls
— it's PTY-backed (not a plain pipe), so interactive programs get a genuine
tty and behave as they would in an actual terminal window.

Sessions are scoped automatically, never by an argument the model passes:
inside a background task, `owner` resolves to that task's id (via
tasks.progress's ContextVar, the same mechanism task_note uses); in the
foreground manager it resolves to 'manager'. This is what keeps sessions
"strictly scoped, never sharing state" by construction rather than by the
model remembering to pass the right id — the manager gets one long-lived
session that survives across turns, each background task gets its own,
destroyed automatically when the task ends (see tasks/runner.py).
"""

from ..terminal import sessions
from .base import Tool
from .registry import register

_ACTIONS = ("create", "run", "read", "list", "signal", "reset", "destroy")


def _terminal(
    action: str,
    command: str | None = None,
    blocking: bool = True,
    timeout_seconds: float = 30.0,
    run_id: str | None = None,
    position: int | None = None,
    sig: str | None = None,
    cancel_event=None,
) -> str:
    action = (action or "").strip().lower()
    if action not in _ACTIONS:
        return f"error: unknown action '{action}'. Valid actions: {', '.join(_ACTIONS)}"

    owner = sessions.current_owner()

    if action == "create":
        session = sessions.get_or_create(owner)
        return f"session ready for '{owner}' (status: {session.snapshot()['status']})"

    if action == "run":
        if not command or not command.strip():
            return "error: 'command' is required for action='run'"
        result = sessions.run_in_session(
            owner, command, blocking=bool(blocking),
            timeout_seconds=timeout_seconds, cancel_event=cancel_event,
        )
        if "error" in result:
            return f"error: {result['error']}"
        header = f"[run_id={result['run_id']} status={result['status']}"
        header += f" exit_code={result['exit_code']}]" if result["exit_code"] is not None else "]"
        if result["status"] == "running":
            header += " — still running; poll with action='read', run_id='" + result["run_id"] + "'"
        return header + "\n" + (result["output"] or "(no output yet)")

    if action == "read":
        result = sessions.read_session(owner, run_id=run_id, position=position)
        if "error" in result:
            return f"error: {result['error']}"
        if run_id is not None:
            header = f"[run_id={result['run_id']} status={result['status']}"
            header += f" exit_code={result['exit_code']}]" if result["exit_code"] is not None else "]"
            return header + "\n" + (result["output"] or "(no output)")
        return f"[position={result['position']}]\n" + (result["output"] or "(no new output)")

    if action == "list":
        listing = sessions.list_sessions()
        if not listing:
            return "no active sessions"
        lines = []
        for s in listing:
            line = f"- owner={s['owner']} status={s['status']}"
            if s["running_command"]:
                line += f" running='{s['running_command']}'"
            line += f" idle={s['last_activity_seconds_ago']}s"
            lines.append(line)
            tail = (s["recent_output"] or "").strip()
            if tail:
                snippet = tail[-300:]
                lines.append(f"    tail: {snippet}")
        return "\n".join(lines)

    if action == "signal":
        return sessions.signal_session(owner, sig or "SIGINT")

    if action == "reset":
        return sessions.reset_session(owner)

    if action == "destroy":
        destroyed = sessions.destroy_session(owner)
        return f"session for '{owner}' destroyed" if destroyed else f"no session for '{owner}' to destroy"

    return f"error: unhandled action '{action}'"  # unreachable, kept defensive


register(
    Tool(
        name="terminal",
        description=(
            "A persistent, PTY-backed terminal session — for anything run_shell can't do "
            "because it needs state to carry over between calls (a `cd`, an exported env var, "
            "an activated virtualenv), needs to keep running after the call returns (a dev "
            "server, an SSH tunnel, a file watcher, a REPL like psql/python/node), OR because a "
            "SINGLE command might just take a while to finish — run_shell has a hard 60s "
            "timeout (it kills the command and returns only a timeout error with partial output), so a big directory scan/hash, a slow download, or a "
            "heavy build/install belongs here too, with timeout_seconds set generously (e.g. "
            "180-300), even though there's nothing interactive or backgrounded about it. It's a "
            "real pseudo-terminal, so interactive programs and prompts behave normally. run_shell "
            "stays the right choice for one-off deterministic commands you're confident will "
            "finish quickly — it's cheaper and hermetic; reach for terminal when you need "
            "persistence, a long-running/interactive process, or more time than run_shell's fixed "
            "60s allows. You automatically get your OWN session — the "
            "manager gets one long-lived session across the whole conversation, and each "
            "background task gets its own, destroyed when that task ends — so you never need "
            "to name or pass a session id.\n\n"
            "Actions:\n"
            "- create: start (or fetch, if one already exists) your session. Optional — 'run' "
            "creates one automatically if needed.\n"
            "- run: type a command into your session. blocking=true (default) waits up to "
            "timeout_seconds for it to finish and returns its output + exit code; if it's still "
            "running when the timeout hits, you get partial output and a run_id to poll. "
            "blocking=false returns almost immediately with a run_id for a command you expect "
            "to keep going (e.g. `npm run dev &`, or a long build) — either way the command "
            "keeps running in the session, this only controls how long the CALL waits.\n"
            "- read: get output. Pass run_id to get everything from that specific command "
            "(including further output it produced after finishing, e.g. a backgrounded "
            "process's log lines). Omit run_id to get only output new since your last read "
            "(or since a specific `position`, which read/run responses report back).\n"
            "- list: see all active sessions (yours and, informationally, others') — status "
            "(idle/running/dead), what's currently running, and a recent-output tail.\n"
            "- signal: send a signal (default SIGINT, i.e. Ctrl-C) to whatever is currently "
            "running in the foreground of your session — this is how you stop a running "
            "command without ending the session.\n"
            "- reset: forcibly kill whatever is currently running in your session but keep the "
            "session itself (and its cwd/env) alive.\n"
            "- destroy: end your session entirely, killing anything still running in it "
            "(including backgrounded jobs). Background tasks get this automatically when they "
            "end — call it yourself only if you're deliberately done with a long-running "
            "process before the task itself ends.\n\n"
            "Output includes the shell's own prompt and command echo, like a real terminal "
            "transcript — that's expected, not an error."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_ACTIONS),
                    "description": "Which operation to perform.",
                },
                "command": {
                    "type": "string",
                    "description": "For action='run': the exact command to type into the session.",
                },
                "blocking": {
                    "type": "boolean",
                    "description": (
                        "For action='run': wait for the command to finish before returning "
                        "(default true). Set false for something meant to keep running "
                        "(a server, a watcher, a long build) so you get control back immediately."
                    ),
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": (
                        "For action='run': how long the call waits for completion before "
                        "returning control anyway (default 30, max 300). The command itself is "
                        "NOT killed at this timeout — it keeps running in the session either way."
                    ),
                },
                "run_id": {
                    "type": "string",
                    "description": (
                        "For action='read': the run_id from a previous 'run' call, to read that "
                        "specific command's output (including anything it produced afterward, "
                        "e.g. a backgrounded process). Omit to read new output since your last "
                        "read instead."
                    ),
                },
                "position": {
                    "type": "integer",
                    "description": (
                        "For action='read' (when run_id is omitted): resume reading from this "
                        "exact offset instead of your session's own last-read position — as "
                        "returned by a previous read's 'position'. Usually you can just omit this."
                    ),
                },
                "sig": {
                    "type": "string",
                    "description": (
                        "For action='signal': signal name to send, e.g. 'SIGINT' (default, like "
                        "Ctrl-C), 'SIGTERM', 'SIGKILL'."
                    ),
                },
                "where": {
                    "type": "string",
                    "enum": ["auto", "server", "device"],
                    "description": (
                        "Which machine to run on. auto (default) = the user's Mac when its "
                        "desktop app is connected, otherwise this server. Pass 'server' to "
                        "force the command onto this server itself, or 'device' to require "
                        "the user's Mac (refuses if none is connected). Only action='run' "
                        "is executable on the device; other actions stay on the server "
                        "(or refuse)."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_terminal,
        # A session is a single stateful, exclusive resource (one shell, one
        # foreground job at a time) — two calls racing to write into the SAME
        # session concurrently could interleave their input. Matches
        # screen_capture/cursor_agent's reasoning for opting out of the
        # default parallel execution of a batch of tool calls.
        parallel_safe=False,
        runs_on="either",
        bridgeable=True,
    )
)
