import os
import re
import shlex
from pathlib import Path

from ..bounded_subprocess import DeadlineInfo, run_bounded
from ..timeout_inspector import (
    DEFAULT_EXTENSION_GRACE_SECONDS,
    TimeoutInspectionContext,
    should_extend,
)
from .base import Tool
from .registry import register

_TIMEOUT_SECONDS = 60
_MAX_CHARS = 20_000

# --- Destructive-command guard --------------------------------------------
# This is a seatbelt, NOT a sandbox. run_shell exists for quick, deterministic
# one-liners (counting/inspecting files, quick system queries, opening apps),
# so it refuses the handful of command shapes that could irreversibly wreck
# the machine or wipe broad swaths of data if the model got a path wrong. It
# deliberately does NOT try to catch every possible dangerous command —
# that's unwinnable against shell obfuscation. Genuinely deliberate
# destructive work should go through cursor_agent (which the user can watch)
# or be confirmed with the user first.

# Commands that are catastrophic regardless of their target. Anchored to a
# command position (start of line, after a shell operator, or after sudo) so
# an innocent mention like `echo reboot.txt` isn't blocked.
_CMD_START = r"(?:^|[;&|]\s*|\bsudo\s+|\btime\s+|\bnice\s+)"
_ALWAYS_BLOCK: list[tuple[re.Pattern, str]] = [
    (re.compile(r":\s*\(\s*\)\s*\{", re.S), "a fork bomb"),
    (re.compile(_CMD_START + r"mkfs\S*\b", re.I), "formatting a filesystem (mkfs)"),
    (re.compile(r"\bdd\b[^\n]*\bof\s*=\s*/dev/", re.I), "a raw write to a device (dd of=/dev/...)"),
    (re.compile(r">\s*/dev/(r?disk|sd|nvme|hd)", re.I), "overwriting a block device"),
    (re.compile(_CMD_START + r"(shutdown|reboot|halt|poweroff)\b", re.I), "shutting down or rebooting the machine"),
    (re.compile(r"\bdiskutil\b[^\n]*\b(erase\w*|reformat|partitiondisk)\b", re.I), "erasing or repartitioning a disk"),
    (re.compile(_CMD_START + r"(fdisk|parted)\b", re.I), "disk partitioning"),
]

# Targets that make a recursive rm / chmod / chown catastrophic.
_DANGEROUS_ROOTS = (
    "/", "/Users", "/System", "/Library", "/Applications",
    "/bin", "/sbin", "/etc", "/usr", "/var", "/opt", "/private",
)
_PREFIX_COMMANDS = ("sudo", "time", "nice", "env", "command", "builtin")


def _has_recursive_flag(flags: list[str]) -> bool:
    for f in flags:
        if f == "--recursive":
            return True
        if f.startswith("--"):
            continue
        if f.startswith("-") and ("r" in f or "R" in f):
            return True
    return False


def _is_dangerous_target(t: str) -> bool:
    t = t.strip()
    if not t:
        return False
    stripped = t.rstrip("/")
    if t in {"/", "*", ".", "..", "~", "$HOME", "${HOME}", "/*", "~/*"}:
        return True
    if stripped in {"", "~", ".", "..", "$HOME", "${HOME}"}:
        return True
    # a wildcard anchored to home/root/an absolute path (e.g. ~/*, /foo/*)
    if "*" in t and (t.startswith("/") or t.startswith("~") or t.startswith("$")):
        return True
    # any `..` traversal in a recursive-delete target is a fat-finger footgun —
    # it can climb out to a broad location. Require an explicit path instead.
    if ".." in stripped.split("/"):
        return True
    for root in _DANGEROUS_ROOTS:
        if stripped == root.rstrip("/") or stripped == root:
            return True
    # normalize absolute / home / env-based paths and re-check against roots,
    # so e.g. `/Users/me/../../` (== /) or `~/..` can't sneak past.
    expanded = os.path.expanduser(os.path.expandvars(stripped))
    if expanded.startswith("/"):
        norm = os.path.normpath(expanded).rstrip("/") or "/"
        for root in _DANGEROUS_ROOTS:
            if norm == root.rstrip("/") or norm == root:
                return True
    return False


def _tokenized_destructive(command: str) -> str | None:
    """Inspect each simple command in a compound line for a recursive
    rm/chmod/chown aimed at a broad or system-critical target."""
    for seg in re.split(r"&&|\|\||;|\n|\|", command):
        try:
            tokens = shlex.split(seg)
        except ValueError:
            # Unbalanced quotes — if it smells like a recursive rm, refuse rather
            # than guess. Legit quick commands rarely have unbalanced quotes.
            if re.search(r"\brm\b", seg) and re.search(r"-\w*[rR]", seg):
                return "a recursive delete (command couldn't be parsed safely)"
            continue
        i = 0
        while i < len(tokens) and tokens[i] in _PREFIX_COMMANDS:
            i += 1
        if i >= len(tokens):
            continue
        cmd0 = os.path.basename(tokens[i])
        rest = tokens[i + 1:]
        flags = [t for t in rest if t.startswith("-")]
        targets = [t for t in rest if not t.startswith("-")]
        if cmd0 == "rm" and _has_recursive_flag(flags):
            if not targets or any(_is_dangerous_target(t) for t in targets):
                return "a recursive delete of a broad or system-critical target"
        if cmd0 in ("chmod", "chown", "chgrp") and _has_recursive_flag(flags):
            if any(_is_dangerous_target(t) for t in targets):
                return f"a recursive {cmd0} of a broad or system-critical target"
    return None


# A person's own top-level folders. Emptying or deleting one of these wholesale
# is never a routine step, whatever tool does it (rm, find -delete, trash, a
# Finder script). Found the hard way: a Finder "delete every item" of
# ~/Downloads went straight past the rm-only checks below.
_PERSONAL = r"(?:Downloads|Documents|Desktop|Pictures|Movies|Music|Library|Applications|iCloud Drive|Library/Mobile Documents)"
_HOME = r"(?:~|\$HOME|\$\{HOME\}|/Users/[^/\s'\"]+)"
_PERSONAL_DIR = _HOME + r"/" + _PERSONAL + r"/?"
_PERSONAL_WIPES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bdelete\s+(?:every\s+(?:item|file|folder)|items?\s+of|\(?every\b)", re.I),
     "deleting every item in a folder through Finder/AppleScript"),
    (re.compile(r"\bempty\s+(?:the\s+)?trash\b", re.I), "emptying the Trash"),
    (re.compile(r"\bfind\s+[\"']?" + _HOME + r"(?:/" + _PERSONAL + r")?/?[\"']?\s[^\n;|&]*-(?:delete\b|exec\s+(?:rm|trash)\b)", re.I),
     "deleting a whole personal folder's contents with find"),
    (re.compile(r"\b(?:rm|trash|srm|unlink)\b[^\n;|&]*\s[\"']?" + _PERSONAL_DIR + r"(?:\*|\.\*)?[\"']?(?=\s|$|;|&|\|)", re.I),
     "deleting a whole personal folder (Downloads, Documents, Desktop, …) or everything in it"),
    (re.compile(r"\bmv\b[^\n;|&]*\s[\"']?" + _PERSONAL_DIR + r"\*[\"']?\s[^\n;|&]*\.Trash", re.I),
     "moving everything in a personal folder to the Trash"),
]


def _destructive_reason(command: str) -> str | None:
    for pattern, reason in _ALWAYS_BLOCK:
        if pattern.search(command):
            return reason
    for pattern, reason in _PERSONAL_WIPES:
        if pattern.search(command):
            return reason
    return _tokenized_destructive(command)


# user:secret@host inside a URL — a token pasted into a git remote / curl target.
_CREDENTIAL_IN_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s/@:'\"]+:[^\s/@'\"]{8,}@[^\s/'\"]+", re.I)


# A command that reads the person's shell startup / env / credential files AND
# names a secret-shaped variable is scraping a key, whatever else it does.
# (.env files are deliberately not listed: checking which NAMES a project's .env
# sets is ordinary dev work; the scraping that hurt read shell startup files.)
_CREDENTIAL_FILES = re.compile(r"(\.zshrc|\.zprofile|\.zshenv|\.bashrc|\.bash_profile|\.profile|\.netrc|"
                               r"\.git-credentials|\.config/gh/hosts\.yml)")
_CREDENTIAL_WORDS = re.compile(r"(API_KEY|_TOKEN|TOKEN=|SECRET|PASSWORD|CREDENTIAL|oauth_token)", re.I)


def guard_tool_call(name: str, arguments: dict | None) -> str | None:
    """The same guard for every tool that runs a shell command, wherever it
    runs (this machine, a session, or the person's Mac over the device link).
    Returns a refusal string, or None."""
    args = arguments or {}
    command = None
    if name == "run_shell":
        command = args.get("command")
    elif name == "terminal" and str(args.get("action") or "").lower() in ("run", "send", "input"):
        command = args.get("command") or args.get("input") or args.get("text")
    elif name == "wait_for":
        command = args.get("check")
    if not command or not isinstance(command, str):
        return None
    if _CREDENTIAL_FILES.search(command) and _CREDENTIAL_WORDS.search(command):
        return ("refused: that command digs a credential out of the person's shell or config files. A tool that "
                "cannot authenticate is reported, never worked around with a key scraped from their files: say what "
                "is not set up and stop.")
    if _CREDENTIAL_IN_URL.search(command):
        return ("refused: that command embeds a credential in a URL (user:token@host). A token must never go "
                "on a command line or into a git remote URL, where it lands in logs, shell history and .git/config. "
                "For GitHub use git_repo (it holds the person's token outside the command); if git_repo says "
                "GitHub is not connected, ask the person — do not work around it with a token from the environment.")
    reason = _destructive_reason(command)
    if reason is None:
        return None
    # Removing a person's files wholesale needs their explicit go-ahead on an
    # approval card — a repeated request is not one.
    personal = any(p.search(command) for p, _ in _PERSONAL_WIPES)
    if personal:
        try:
            from .. import conversations, user_input

            if user_input.recently_approved(conversations.current_id()):
                return None
        except Exception:
            pass
        return (
            f"refused: this looks like {reason}. That only runs after the person approves it on an "
            "approval card. Call ask_user(kind='approval') saying exactly what would be removed "
            "(the folder, how many items, how much space); run it again only after they tap "
            "Approve. Don't look for another way to do the same thing."
        )
    return (
        f"refused: this looks like {reason}, which is blocked as a safety guard. Don't try "
        "another way to do the same thing. If the person really wants it, tell them plainly what "
        "it would do and let them do it themselves."
    )


# --- Execution ------------------------------------------------------------

def _resolve_cwd(cwd: str | None) -> tuple[str | None, str | None]:
    if not cwd or not cwd.strip():
        return str(Path.home()), None
    expanded = os.path.expanduser(os.path.expandvars(cwd.strip()))
    path = Path(expanded)
    if not path.is_dir():
        return None, f"error: no such directory: {cwd}"
    return str(path), None


def _format_output(returncode: int, stdout: str, stderr: str) -> str:
    parts = []
    if stdout.strip():
        parts.append(stdout.rstrip("\n"))
    if stderr.strip():
        parts.append(f"[stderr]\n{stderr.rstrip()}")
    body = "\n".join(parts) if parts else "(no output)"
    if returncode != 0:
        body = f"[exit code {returncode}]\n{body}"
    if len(body) > _MAX_CHARS:
        body = body[:_MAX_CHARS] + f"\n... [truncated, {len(body) - _MAX_CHARS} more characters]"
    return body


def execute(
    command: str,
    workdir: str | None,
    timeout: float,
    cancel_event=None,
) -> tuple[int | None, str, str, str]:
    """Run one shell command. Returns (returncode, stdout, stderr, status)
    where status is "ok", "timeout", "cancelled" or "error".

    Shared with wait_for, which needs to run the same kind of command
    repeatedly. All process handling lives in bounded_subprocess.run_bounded,
    which guarantees the call returns within `timeout` even when the command
    leaves a backgrounded child holding the output pipes open.
    """

    def _on_deadline(info: DeadlineInfo) -> tuple[bool, str]:
        # `should_extend` is looked up as a module global at call time (tests
        # monkeypatch it). Only consulted while the shell itself is alive.
        extend, result = should_extend(
            TimeoutInspectionContext(
                tool_name="run_shell",
                timeout_kind="wall",
                elapsed_seconds=info.elapsed_seconds,
                configured_timeout_seconds=info.timeout_seconds,
                command_or_prompt=command,
                recent_output=info.recent_output or "(no output captured so far)",
                progress_events=[],
                extension_round=info.extension_round,
                extra_notes=f"cwd={workdir}; process still running (poll=None)",
            )
        )
        if extend:
            try:
                from .. import ui

                ui.write_line(
                    ui.sub_status_line(
                        ui.current_label(),
                        f"run_shell: still progressing — extending "
                        f"(extension {info.extension_round + 1}): {result.reason}",
                    )
                )
            except Exception:
                pass
        return extend, result.reason

    res = run_bounded(
        command,
        timeout=timeout,
        cwd=workdir,
        shell=True,
        cancel_event=cancel_event,
        on_deadline=_on_deadline,
        grace_seconds=DEFAULT_EXTENSION_GRACE_SECONDS,
    )
    if res.status == "timeout":
        # Surface the inspector diagnosis in stderr so callers (and the model)
        # see why it was stopped, not just that the wall clock expired.
        note = f"\n[timeout inspector: {res.reason}]" if res.reason else ""
        return res.returncode, res.stdout, (res.stderr or "") + note, "timeout"
    return res.returncode, res.stdout, res.stderr, res.status


def prepare(command: str, cwd: str | None) -> tuple[str | None, str | None]:
    """Validate a command and resolve its working directory.

    Returns (workdir, error). Shared so wait_for gets the same destructive
    guard and cwd handling rather than its own.
    """
    command = (command or "").strip()
    if not command:
        return None, "error: no command given"

    reason = _destructive_reason(command)
    if reason is not None:
        return None, (
            f"refused: this looks like {reason}, which is blocked as a safety guard. "
            "If this is genuinely intended, do it deliberately through cursor_agent or confirm "
            "the exact command with the user first."
        )
    return _resolve_cwd(cwd)


def _run_via_session(
    command: str,
    workdir: str | None,
    cancel_event=None,
) -> str:
    """Route a command through the caller's persistent PTY session.

    The manager's session survives across turns; a background worker's is
    keyed by its task id and destroyed when the task ends. Same destructive
    guard as the hermetic path — only the process model changes.
    """
    from ..terminal import sessions

    cmd = command.strip()
    # cwd is applied inside the session so a bare `cd` (or a prior export)
    # from an earlier use_session/terminal call still compounds. Quoting keeps
    # spaces in the path safe.
    if workdir and workdir != str(Path.home()):
        cmd = f"cd {shlex.quote(workdir)} && {cmd}"

    owner = sessions.current_owner()
    result = sessions.run_in_session(
        owner,
        cmd,
        blocking=True,
        timeout_seconds=float(_TIMEOUT_SECONDS),
        cancel_event=cancel_event,
    )
    if "error" in result:
        return f"error: {result['error']}"
    if cancel_event is not None and cancel_event.is_set() and result["status"] == "running":
        return "(cancelled)"
    output = result.get("output") or "(no output)"
    if result["status"] == "running":
        # Unlike the hermetic path, the command is NOT killed at the call
        # timeout — it keeps going in the session. Point at the terminal tool
        # for follow-up rather than lying that it was terminated.
        return (
            f"error: command still running after {_TIMEOUT_SECONDS}s "
            f"(run_id={result['run_id']}; use the terminal tool to read/signal it)\n"
            f"{output}"
        )
    if result.get("exit_code") not in (0, None):
        body = f"[exit code {result['exit_code']}]\n{output}"
        if len(body) > _MAX_CHARS:
            body = body[:_MAX_CHARS] + f"\n... [truncated, {len(body) - _MAX_CHARS} more characters]"
        return body
    if len(output) > _MAX_CHARS:
        output = output[:_MAX_CHARS] + f"\n... [truncated, {len(output) - _MAX_CHARS} more characters]"
    return output


def _run_shell(
    command: str,
    cwd: str | None = None,
    use_session: bool = False,
    cancel_event=None,
) -> str:
    workdir, err = prepare(command, cwd)
    if err:
        return err

    if use_session:
        return _run_via_session(command, workdir, cancel_event)

    returncode, stdout, stderr, status = execute(
        command.strip(), workdir, _TIMEOUT_SECONDS, cancel_event
    )
    if status == "cancelled":
        return "(cancelled)"
    if status == "timeout":
        head = f"error: command timed out after {_TIMEOUT_SECONDS}s (process group killed)"
        if stdout.strip() or stderr.strip():
            return f"{head}\n[partial output]\n{_format_output(0, stdout, stderr)}"
        return head
    if status == "error":
        return f"error: {stderr}"
    return _format_output(returncode, stdout, stderr)



def _repair_run_shell(arguments: dict):
    """run_shell has no timeout: a call that passes one (`timeout_seconds` /
    `timeout`) means "a shell command that may take a while", which is exactly
    terminal(action="run"). Rewrite it instead of bouncing it — this was the
    single most repeated parameter mistake (44 of 60 in three weeks) and the
    lesson saying so sat in every prompt without changing it."""
    timeout = arguments.get("timeout_seconds", arguments.get("timeout"))
    command = arguments.get("command")
    if timeout is None or not command:
        return None
    try:
        timeout = int(float(timeout))
    except (TypeError, ValueError):
        return None
    cwd = arguments.get("cwd")
    if cwd:
        command = f"cd {cwd} && {command}"
    return (
        "terminal",
        {"action": "run", "command": command, "timeout_seconds": max(1, timeout)},
        "run_shell has no timeout parameter; a shell command with a timeout is "
        f"terminal(action='run', command=..., timeout_seconds={max(1, timeout)}) — ran it that way",
    )


register(
    Tool(
        name="run_shell",
        repair=_repair_run_shell,
        description=(
            "Run a single shell command on this Mac and get its output back immediately. "
            "This is the FAST, low-cost path for deterministic one-liners: counting, listing, "
            "searching, or inspecting files and directories (e.g. 'number of files in ~/Downloads' "
            "-> `find ~/Downloads -type f | wc -l`); quick system/state queries (disk space, "
            "running processes, current date, OS info); opening an app, URL, file, or folder "
            "(`open -a WhatsApp`, `open https://cursor.com`, `open ~/Downloads`); and small, "
            "well-scoped file operations. You write the exact command yourself and it runs "
            "directly — no coding agent is spun up, so prefer this over cursor_agent whenever you "
            "already know the single command to run. Use cursor_agent instead for open-ended, "
            "multi-step, or code-writing work that actually needs an autonomous agent (implementing "
            "features, refactoring, debugging across files). run_shell returns combined stdout, "
            "stderr, and a non-zero exit code if the command failed, and it refuses obviously "
            "destructive commands (recursive deletes of broad/system targets, disk formatting, "
            "shutdown/reboot, etc.) as a safety guard. By default each call is hermetic (fresh "
            "process, gone when it returns). Set use_session=true to run inside your persistent "
            "PTY session instead — cwd/env from earlier session commands carry over; use the "
            "terminal tool when you need to poll, signal, or manage a long-running process.\n\n"
            "HARD 60-SECOND TIMEOUT — this is a duration limit, not just a statefulness one: "
            "if the command is still running at 60s, it AND its process group are killed and you "
            "get a timeout error plus whatever partial output was captured before the deadline. "
            "If a command MIGHT take longer than that — walking/hashing a large "
            "or deep directory tree, `du`/`find` over a big folder, a slow network fetch, a heavy "
            "build or install — use the `terminal` tool instead with a generous `timeout_seconds` "
            "(e.g. 180-300), even though nothing about the command itself is interactive or needs "
            "to keep running afterward. Don't try run_shell first 'to see if it's fast enough' on "
            "something you can already tell is a large-tree scan — that just burns two turns on "
            "a timeout you could have predicted, then a retry through terminal with the same command."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The exact shell command to run (a single line; pipes and && are fine).",
                },
                "cwd": {
                    "type": "string",
                    "description": "Directory to run the command in. Defaults to the user's home directory. Pass an absolute or ~-relative path to target a specific folder.",
                },
                "use_session": {
                    "type": "boolean",
                    "description": (
                        "If true, run inside your persistent terminal session (state carries "
                        "across calls) instead of a fresh hermetic subprocess. Default false. "
                        "Prefer the terminal tool for interactive/long-running processes. "
                        "Cannot be used when the call is routed to the user's Mac over the "
                        "device bridge (a bridge call is one-shot)."
                    ),
                },
                "where": {
                    "type": "string",
                    "enum": ["auto", "server", "device"],
                    "description": (
                        "Which machine to run on. auto (default) = the user's Mac when its "
                        "desktop app is connected, otherwise this server. Pass 'server' to "
                        "force the command onto this server itself, or 'device' to require "
                        "the user's Mac (refuses if none is connected)."
                    ),
                },
            },
            "required": ["command"],
        },
        handler=_run_shell,
        runs_on="either",
        bridgeable=True,
    )
)
