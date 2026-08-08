import os
import re
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path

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


def _destructive_reason(command: str) -> str | None:
    for pattern, reason in _ALWAYS_BLOCK:
        if pattern.search(command):
            return reason
    return _tokenized_destructive(command)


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


def _run_shell(command: str, cwd: str | None = None, cancel_event=None) -> str:
    command = (command or "").strip()
    if not command:
        return "error: no command given"

    reason = _destructive_reason(command)
    if reason is not None:
        return (
            f"refused: this looks like {reason}, which run_shell blocks as a safety guard. "
            "If this is genuinely intended, do it deliberately through cursor_agent or confirm "
            "the exact command with the user first."
        )

    workdir, err = _resolve_cwd(cwd)
    if err:
        return err

    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # Own process group, so the watchdog below can kill the whole tree.
            start_new_session=True,
        )
    except Exception as exc:
        return f"error: failed to run command: {exc}"

    timed_out = False
    cancelled = False

    # Poll (not subprocess.run(timeout=...)) so a cancel_event set mid-command
    # (the user cancelled the task this shell call belongs to) kills it
    # promptly instead of only the fixed 60s timeout being able to stop it —
    # same pattern as cursor_agent/claude_code, applied here since run_shell
    # can also run something long (a build, a slow query) for the full 60s.
    def _kill_tree() -> None:
        """Kill the shell AND anything it started.

        proc.kill() alone is not enough. A simple command is exec'd by the
        shell, so the shell IS the process and killing it works — but a
        compound one (a loop, a pipeline, several commands) leaves a real shell
        with children, and those children inherit the stdout/stderr pipes.
        Killing only the shell leaves them running and holding those pipes
        open, so communicate() below keeps blocking and the call outlives its
        own timeout. Observed: a 60s timeout that took 90s to return, bounded
        only by the child curl's own --max-time; a child without one would have
        hung far longer.
        """
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()  # already gone, or no process group (never fatal)

    def _watchdog() -> None:
        nonlocal timed_out, cancelled
        deadline = time.monotonic() + _TIMEOUT_SECONDS
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _kill_tree()
                return
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_tree()
                return
            time.sleep(0.25)

    watchdog = threading.Thread(target=_watchdog, daemon=True)
    watchdog.start()

    try:
        stdout, stderr = proc.communicate()
    except Exception as exc:
        proc.kill()
        return f"error: failed to run command: {exc}"

    if cancelled:
        return "(cancelled)"
    if timed_out:
        return f"error: command timed out after {_TIMEOUT_SECONDS}s"
    return _format_output(proc.returncode, stdout, stderr)


register(
    Tool(
        name="run_shell",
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
            "shutdown/reboot, etc.) as a safety guard."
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
            },
            "required": ["command"],
        },
        handler=_run_shell,
    )
)
