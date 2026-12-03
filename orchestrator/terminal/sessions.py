"""Persistent, PTY-backed terminal sessions, keyed by owner ('manager', or a
background task id like 't3').

Why this exists, distinct from run_shell: run_shell is deliberately hermetic —
a fresh subprocess per call, no memory between calls, 60s hard cap. That's
right for one-off deterministic commands but wrong for anything that needs
state to persist (cwd, exported env vars, an activated virtualenv) or that
outlives a single call (a dev server, an SSH tunnel, a file watcher, an
interactive REPL like psql). A real terminal solves this by being one long-
lived shell process you keep typing into — this module is that, driven
programmatically through a pseudo-terminal (the `pty` module) so interactive
programs behave exactly as they would in a real terminal (they get a real
tty, not a pipe, so prompts/readline/job control all work).

Design:
- One Session = one forked shell (`pty.fork()`, which gives the child its own
  session + a real controlling terminal — this is what makes job control
  work, unlike spawning a subprocess with pre-opened pty fds via
  subprocess.Popen). A background reader thread continuously drains the
  master fd into a capped, in-memory buffer.
- A command is "typed" into the session (written to the master fd) followed
  by a unique sentinel echo (`echo __AANYA_DONE_<run_id>__ $?`) so we can
  detect completion and recover the exit code by watching the buffer for that
  exact pattern, the same trick a human would use eyeballing a terminal.
  Searching is done on a latin-1 decode of the raw bytes specifically because
  latin-1 is a 1-byte-per-char codec — the match position is then a byte
  offset into the buffer with no risk of drifting out of alignment with a
  multi-byte UTF-8 character elsewhere in the stream.
- A "done" run's displayable output window extends up to the START of the
  NEXT run issued in that session (or to the current end of the buffer if
  there isn't one yet) rather than stopping dead at its own sentinel. This is
  deliberate: a backgrounded command (`npm run dev &`) returns control to the
  shell (and so to us) almost immediately, but keeps writing to the same pty
  afterward — stopping at the sentinel would silently drop exactly the live
  output this module exists to let you inspect.
- `Session.cmd_lock` serializes writing a command and waiting for its
  sentinel, so two run() calls hitting the same session concurrently (e.g. a
  batch of parallel-safe... no, this tool opts out of that, see tools/
  terminal.py — but run_shell's use_session=True path does NOT, so this is
  real belt-and-braces) can't interleave their input.
- Killing a command == sending a signal to the pty's current foreground
  process group (`os.tcgetpgrp(master_fd)`), exactly what a real terminal
  does on Ctrl-C — this naturally covers a command's own children (they share
  its pgid) without needing to track pids ourselves. Killing a whole SESSION
  additionally walks the full descendant tree via `ps -Ao pid=,ppid=` (a
  session can contain several process groups once something has been
  backgrounded — job-control pgid alone wouldn't reach those), then SIGKILLs
  every process group found, then every individual pid as a fallback.
"""

import atexit
import fcntl
import itertools
import os
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

from .. import ui

import pty

# Internal per-session ring buffer cap. Generous — sessions are meant to host
# real dev-server-style output for a while — but bounded so a runaway process
# can't exhaust memory.
_MAX_BUFFER_BYTES = 1_000_000
# What a single read()/run() call ever hands back to the caller (== a model's
# context). Same order of magnitude as run_shell's own _MAX_CHARS, for the
# same reason: this text goes straight into a prompt.
_MAX_RETURN_CHARS = 20_000
# Bounds on the `timeout_seconds` a caller can ask run() to block for. This is
# a cap on how long the CALL waits, not on how long the command itself may
# keep running (a backgrounded/long process just keeps going either way).
_DEFAULT_RUN_TIMEOUT = 30.0
_MAX_RUN_TIMEOUT = 300.0
# Non-blocking run() still gets a brief grace period so a genuinely-instant
# command (`pwd`, `echo hi`) comes back with its real output immediately
# instead of forcing an extra read() round trip for the common case.
_NONBLOCKING_GRACE = 0.3
_POLL_INTERVAL = 0.05
# How often a still-blocking run() surfaces a status line with real live
# output — otherwise a long remote/SSH command (this is exactly what a
# blocking terminal run over SSH looks like) shows nothing at all until it
# returns, up to the full _MAX_RUN_TIMEOUT later.
_HEARTBEAT_INTERVAL = 12.0
# A session nobody has touched in this long is considered abandoned and swept
# by reap_stale() — except 'manager', which is meant to survive indefinitely.
_DEFAULT_STALE_SECONDS = 1800.0

_SENTINEL_PREFIX = "__AANYA_DONE_"

# CSI / OSC / a few other common escape forms. Not a full terminal emulator —
# real shells (colored prompts, powerline/p10k themes) push plenty of these,
# and stripping them is purely for readability of what gets handed back to
# the model; sentinel *detection* happens on the raw bytes beforehand and
# never depends on this.
_ANSI_RE = re.compile(
    rb"\x1b\[[0-9;?]*[a-zA-Z]"
    rb"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    rb"|\x1b[()#][0-9A-Za-z]"
    rb"|\x1b[=>NOM78]"
)
_SENTINEL_LINE_RE = re.compile(
    r"echo " + re.escape(_SENTINEL_PREFIX) + r"\w+__ \$\?\r?\n?"
    r"|" + re.escape(_SENTINEL_PREFIX) + r"\w+__ \d+\r?\n?"
)


def _clean_output(raw: bytes) -> str:
    stripped = _ANSI_RE.sub(b"", raw).replace(b"\x08", b"").replace(b"\x07", b"")
    text = stripped.decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "")
    text = _SENTINEL_LINE_RE.sub("", text)
    return text.strip("\n")


def _cap(text: str) -> str:
    if len(text) <= _MAX_RETURN_CHARS:
        return text
    dropped = len(text) - _MAX_RETURN_CHARS
    return f"...[{dropped} earlier characters truncated]...\n" + text[-_MAX_RETURN_CHARS:]


def _shell_argv(shell_path: str) -> list[str]:
    """Argv for a shell we can drive programmatically.

    Skip user rc/profile files: interactive zsh with a full .zshrc can echo
    "Restored session", redraw prompts mid-write, and mangle the first typed
    command before the shell is ready. A bare interactive shell is enough —
    aliases from the user's rc aren't available via run_shell either.
    """
    base = os.path.basename(shell_path)
    if base == "bash":
        return [shell_path, "--norc", "--noprofile", "-i"]
    if base == "zsh":
        return [shell_path, "-f", "-i"]
    return [shell_path, "-i"]


def _kill_tree(root_pid: int) -> None:
    """Best-effort kill of a session's shell AND every descendant it spawned,
    including anything backgrounded into its own process group. Walks the
    real process table (portable across macOS/Linux) rather than trusting our
    own bookkeeping, since a background job is exactly the case our
    bookkeeping doesn't track."""
    try:
        out = subprocess.run(
            ["ps", "-Ao", "pid=,ppid="], capture_output=True, text=True, timeout=5
        ).stdout
    except Exception:
        out = ""

    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)

    to_kill = [root_pid]
    stack = [root_pid]
    while stack:
        current = stack.pop()
        for child in children.get(current, []):
            to_kill.append(child)
            stack.append(child)

    killed_pgids: set[int] = set()
    for pid in to_kill:
        try:
            pgid = os.getpgid(pid)
        except (ProcessLookupError, PermissionError, OSError):
            continue
        if pgid in killed_pgids:
            continue
        killed_pgids.add(pgid)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    for pid in to_kill:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


class Session:
    """One persistent shell, driven through a real pseudo-terminal."""

    def __init__(self, owner: str, shell: str | None = None):
        self.owner = owner
        shell_path = shell or os.environ.get("SHELL") or "/bin/zsh"
        argv = _shell_argv(shell_path)
        # A background task's shell belongs to that task's run, so whatever it
        # leaves running is cleaned up once the task is over (proc_guard). The
        # manager's shell lives across turns and is left alone.
        tag = None
        if owner != "manager":
            from .. import proc_guard

            tag = proc_guard.current_run()

        pid, fd = pty.fork()
        if pid == 0:
            # Child: about to become the session's shell. Any failure here
            # must end in os._exit, never a normal Python return/exception —
            # this is a forked copy of the whole parent process (including
            # its atexit handlers), and letting it unwind normally could run
            # cleanup code (e.g. destroy_all()) against real PIDs from a
            # process that was never supposed to exist independently.
            try:
                os.chdir(str(Path.home()))
            except OSError:
                pass
            env = dict(os.environ)
            env["TERM"] = "xterm-256color"
            # Quiet, predictable prompt so sentinel detection isn't fighting
            # powerline/starship redraws (rc files are already skipped above).
            env["PS1"] = "$ "
            env["PROMPT"] = "$ "
            if tag:
                env["AANYA_RUN"] = tag
                env["AANYA_OWNER"] = str(os.getppid())
            try:
                os.execvpe(shell_path, argv, env)
            except OSError:
                try:
                    os.execvpe("/bin/sh", ["/bin/sh"], env)
                except OSError:
                    pass
            os._exit(127)

        self.pid = pid
        self.master_fd = fd
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        except OSError:
            pass
        try:
            self.shell_pgid = os.getpgid(pid)
        except ProcessLookupError:
            self.shell_pgid = pid

        self.created_at = time.time()
        self.last_activity = time.time()
        self.lock = threading.RLock()
        self.cmd_lock = threading.RLock()
        self.buffer = bytearray()
        self.truncated_bytes = 0
        self.runs: dict[str, dict] = {}
        self.run_order: list[str] = []
        self._pending_run_ids: set[str] = set()
        self._run_counter = itertools.count(1)
        self.last_run_id: str | None = None
        self.default_read_pos = 0
        self.dead = False
        self.destroyed = False

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

        # Wait for the shell to print something (usually its first prompt)
        # before callers type into it — writing during startup can interleave
        # with the banner and mangle the first command.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with self.lock:
                if self.dead or len(self.buffer) > 0:
                    break
            time.sleep(0.05)
        time.sleep(0.05)

    # ---------------- reader thread ----------------

    def _read_loop(self) -> None:
        while True:
            try:
                ready, _, _ = select.select([self.master_fd], [], [], 0.5)
            except (OSError, ValueError):
                break
            if self.master_fd not in ready:
                if self.destroyed:
                    break
                continue
            try:
                data = os.read(self.master_fd, 65536)
            except OSError:
                break
            if not data:
                break
            with self.lock:
                self.buffer.extend(data)
                self.last_activity = time.time()
                self._trim_if_needed()
                self._check_sentinels()
        with self.lock:
            self.dead = True
        try:
            os.waitpid(self.pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            pass

    def _trim_if_needed(self) -> None:
        """Call with self.lock held."""
        overflow = len(self.buffer) - _MAX_BUFFER_BYTES
        if overflow <= 0:
            return
        del self.buffer[:overflow]
        self.truncated_bytes += overflow
        self.default_read_pos = max(0, self.default_read_pos - overflow)
        for info in self.runs.values():
            info["start_pos"] = max(0, info["start_pos"] - overflow)
            if info["end_pos"] is not None:
                info["end_pos"] = max(0, info["end_pos"] - overflow)

    def _check_sentinels(self) -> None:
        """Call with self.lock held. Latin-1 decode so match positions line
        up exactly with byte offsets (see module docstring)."""
        if not self._pending_run_ids:
            return
        text = bytes(self.buffer).decode("latin-1")
        for run_id in list(self._pending_run_ids):
            info = self.runs[run_id]
            pattern = re.escape(info["sentinel"]) + r" (\d+)"
            match = re.search(pattern, text[info["start_pos"]:])
            if match:
                info["status"] = "done"
                info["exit_code"] = int(match.group(1))
                info["end_pos"] = info["start_pos"] + match.start()
                info["finished_at"] = time.time()
                self._pending_run_ids.discard(run_id)

    # ---------------- commands ----------------

    def run(
        self,
        command: str,
        blocking: bool = True,
        timeout_seconds: float = _DEFAULT_RUN_TIMEOUT,
        cancel_event=None,
    ) -> dict:
        command = (command or "").strip()
        if not command:
            return {"error": "no command given"}
        if self.dead or self.destroyed:
            return {"error": f"session '{self.owner}' is no longer alive (the shell exited)"}
        try:
            timeout_seconds = float(timeout_seconds or _DEFAULT_RUN_TIMEOUT)
        except (TypeError, ValueError):
            timeout_seconds = _DEFAULT_RUN_TIMEOUT
        timeout_seconds = max(0.0, min(timeout_seconds, _MAX_RUN_TIMEOUT))

        with self.cmd_lock:
            run_id = f"r{next(self._run_counter)}"
            sentinel = f"{_SENTINEL_PREFIX}{run_id}__"
            with self.lock:
                start_pos = len(self.buffer)
                self.runs[run_id] = {
                    "command": command,
                    "sentinel": sentinel,
                    "start_pos": start_pos,
                    "end_pos": None,
                    "status": "running",
                    "exit_code": None,
                    "started_at": time.time(),
                    "finished_at": None,
                }
                self.run_order.append(run_id)
                self._pending_run_ids.add(run_id)
                self.last_run_id = run_id

            payload = f"{command}\necho {sentinel} $?\n".encode("utf-8", errors="replace")
            try:
                os.write(self.master_fd, payload)
            except OSError as exc:
                with self.lock:
                    self.runs[run_id]["status"] = "error"
                    self._pending_run_ids.discard(run_id)
                return {"error": f"failed to send command to session '{self.owner}': {exc}"}

            wait_budget = timeout_seconds if blocking else min(timeout_seconds, _NONBLOCKING_GRACE)
            deadline = time.monotonic() + wait_budget
            next_heartbeat = time.monotonic() + _HEARTBEAT_INTERVAL
            while True:
                with self.lock:
                    status = self.runs[run_id]["status"]
                if status != "running":
                    break
                if cancel_event is not None and cancel_event.is_set():
                    break
                if blocking:
                    # The person wrote while this waited: hand control back at
                    # once. The command keeps running in the session.
                    from ..tasks import live_thoughts
                    if live_thoughts.pending():
                        break
                now = time.monotonic()
                if now >= deadline:
                    break
                if blocking and now >= next_heartbeat:
                    next_heartbeat = now + _HEARTBEAT_INTERVAL
                    try:
                        self._emit_heartbeat(run_id)
                    except Exception:
                        pass  # heartbeat must never break the actual wait, whatever fails
                time.sleep(_POLL_INTERVAL)

        return self._run_result(run_id)

    def _emit_heartbeat(self, run_id: str) -> None:
        """Surface real, live output while a blocking run() is still waiting.

        Without this a long remote command (over SSH, this session IS the
        connection) looks completely frozen until it returns, up to the full
        block window later. Best-effort: never lets a print failure break the
        actual wait it's reporting on.
        """
        try:
            with self.lock:
                info = self.runs.get(run_id)
                if info is None:
                    return
                raw = bytes(self.buffer[info["start_pos"] :])
                started_at = info["started_at"]
            elapsed = time.time() - started_at
            tail = _clean_output(raw)[-200:].strip().replace("\n", " ")
            msg = f"still running ({elapsed:.0f}s): {info['command'][:60]}"
            if tail:
                msg += f" — {tail}"
            ui.write_line(ui.sub_status_line(ui.current_label(), msg))
        except Exception:
            pass

    def _run_result(self, run_id: str) -> dict:
        with self.lock:
            info = self.runs.get(run_id)
            if info is None:
                return {"error": f"no such run_id: {run_id}"}
            idx = self.run_order.index(run_id)
            if idx + 1 < len(self.run_order):
                hard_end = self.runs[self.run_order[idx + 1]]["start_pos"]
            else:
                hard_end = len(self.buffer)
            end = hard_end if info["status"] == "done" else len(self.buffer)
            raw = bytes(self.buffer[info["start_pos"]:end])
            result = {
                "run_id": run_id,
                "command": info["command"],
                "status": info["status"],
                "exit_code": info["exit_code"],
            }
        result["output"] = _cap(_clean_output(raw))
        return result

    def read(self, run_id: str | None = None, position: int | None = None) -> dict:
        if run_id is not None:
            with self.lock:
                if run_id not in self.runs:
                    return {"error": f"no such run_id: {run_id}"}
            return self._run_result(run_id)
        with self.lock:
            if position is None:
                position = self.default_read_pos
            try:
                position = int(position)
            except (TypeError, ValueError):
                position = self.default_read_pos
            position = max(0, min(position, len(self.buffer)))
            raw = bytes(self.buffer[position:])
            new_pos = len(self.buffer)
            self.default_read_pos = new_pos
        return {"output": _cap(_clean_output(raw)), "position": new_pos}

    def snapshot(self) -> dict:
        with self.lock:
            dead = self.dead
            buf_len = len(self.buffer)
            tail_raw = bytes(self.buffer[-2000:])
            created_at = self.created_at
            last_activity = self.last_activity
            running_command = None
            if self.last_run_id and self.runs.get(self.last_run_id, {}).get("status") == "running":
                running_command = self.runs[self.last_run_id]["command"]

        status = "dead"
        if not dead:
            try:
                fg = os.tcgetpgrp(self.master_fd)
                status = "running" if fg != self.shell_pgid else "idle"
            except OSError:
                status = "dead"

        return {
            "owner": self.owner,
            "status": status,
            "running_command": running_command,
            "recent_output": _cap(_clean_output(tail_raw)),
            "created_at": created_at,
            "last_activity_seconds_ago": round(max(0.0, time.time() - last_activity), 1),
            "buffer_bytes": buf_len,
        }

    def signal_command(self, sig: str = "SIGINT") -> str:
        if self.dead or self.destroyed:
            return f"error: session '{self.owner}' is not alive"
        sig_name = (sig or "SIGINT").upper()
        if not sig_name.startswith("SIG"):
            sig_name = "SIG" + sig_name
        sig_num = getattr(signal, sig_name, None)
        if not isinstance(sig_num, int):
            return f"error: unknown signal '{sig}'"
        try:
            fg = os.tcgetpgrp(self.master_fd)
        except OSError as exc:
            return f"error: could not inspect session '{self.owner}': {exc}"
        if fg == self.shell_pgid:
            return "nothing is currently running in the foreground of this session"
        try:
            os.killpg(fg, sig_num)
        except (ProcessLookupError, PermissionError):
            return "nothing is currently running in the foreground of this session"
        with self.lock:
            if self.last_run_id and self.runs.get(self.last_run_id, {}).get("status") == "running":
                self.runs[self.last_run_id]["status"] = "signalled"
                self._pending_run_ids.discard(self.last_run_id)
        return f"sent {sig_name} to the running command (process group {fg})"

    def reset(self) -> str:
        if self.dead or self.destroyed:
            return f"error: session '{self.owner}' is not alive"
        with self.cmd_lock:
            msg = self.signal_command("SIGKILL")
            try:
                os.write(self.master_fd, b"\x03")  # Ctrl-C, belt-and-braces
            except OSError:
                pass
            with self.lock:
                self._pending_run_ids.clear()
        return f"session reset — current command killed, session kept alive ({msg})"

    def destroy(self) -> None:
        with self.lock:
            if self.destroyed:
                return
            self.destroyed = True
        _kill_tree(self.pid)
        try:
            os.kill(self.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass
        try:
            os.close(self.master_fd)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except (ChildProcessError, OSError):
            pass
        with self.lock:
            self.dead = True


class SessionManager:
    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def get_or_create(self, owner: str, shell: str | None = None) -> Session:
        with self._lock:
            existing = self._sessions.get(owner)
            if existing is not None and not existing.dead and not existing.destroyed:
                return existing
            session = Session(owner, shell=shell)
            self._sessions[owner] = session
            return session

    def get(self, owner: str) -> Session | None:
        with self._lock:
            return self._sessions.get(owner)

    def destroy(self, owner: str) -> bool:
        with self._lock:
            session = self._sessions.pop(owner, None)
        if session is None:
            return False
        session.destroy()
        return True

    def list(self) -> "list[dict]":
        with self._lock:
            sessions = list(self._sessions.values())
        return [s.snapshot() for s in sessions]

    def reap_stale(self, max_idle_seconds: float = _DEFAULT_STALE_SECONDS) -> "list[str]":
        """Safety net for orphaned sessions: anything whose shell already died
        gets cleaned up unconditionally; anything (other than 'manager', which
        is meant to be long-lived) idle past the threshold is torn down too.
        Best-effort — called opportunistically, never load-bearing for
        correctness."""
        with self._lock:
            owners = list(self._sessions.keys())
        reaped = []
        for owner in owners:
            with self._lock:
                session = self._sessions.get(owner)
            if session is None:
                continue
            if session.dead:
                self.destroy(owner)
                reaped.append(owner)
                continue
            if owner != "manager" and (time.time() - session.last_activity) > max_idle_seconds:
                self.destroy(owner)
                reaped.append(owner)
        return reaped

    def destroy_all(self) -> None:
        with self._lock:
            owners = list(self._sessions.keys())
        for owner in owners:
            self.destroy(owner)


_manager = SessionManager()


def current_owner() -> str:
    """Which session a tool call in THIS thread should use: the background
    task it's running inside, or 'manager' for the foreground run. Mirrors
    tasks.progress's ContextVar-based resolution (task_note follows the same
    pattern) so callers never need to know or pass a task id explicitly."""
    from ..tasks import progress as task_progress

    return task_progress.current_task_id() or "manager"


def get_or_create(owner: str) -> Session:
    return _manager.get_or_create(owner)


def run_in_session(
    owner: str,
    command: str,
    blocking: bool = True,
    timeout_seconds: float = _DEFAULT_RUN_TIMEOUT,
    cancel_event=None,
) -> dict:
    session = _manager.get_or_create(owner)
    return session.run(command, blocking=blocking, timeout_seconds=timeout_seconds, cancel_event=cancel_event)


def read_session(owner: str, run_id: str | None = None, position: int | None = None) -> dict:
    session = _manager.get(owner)
    if session is None:
        return {"error": f"no session for '{owner}' — create one first"}
    return session.read(run_id=run_id, position=position)


def list_sessions() -> list[dict]:
    return _manager.list()


def signal_session(owner: str, sig: str = "SIGINT") -> str:
    session = _manager.get(owner)
    if session is None:
        return f"error: no session for '{owner}'"
    return session.signal_command(sig)


def reset_session(owner: str) -> str:
    session = _manager.get(owner)
    if session is None:
        return f"error: no session for '{owner}'"
    return session.reset()


def destroy_session(owner: str) -> bool:
    return _manager.destroy(owner)


def teardown_for_task(task_id: str) -> None:
    """Hook for the task lifecycle (tasks/runner.py) — destroys the session
    that belonged to a task that just ended. A no-op if the task never
    created one."""
    destroy_session(task_id)


def reap_stale(max_idle_seconds: float = _DEFAULT_STALE_SECONDS) -> list[str]:
    return _manager.reap_stale(max_idle_seconds)


def destroy_all() -> None:
    _manager.destroy_all()


# Belt-and-braces cleanup on interpreter exit so a killed/quit aanya process
# doesn't leave orphaned shell processes (and whatever they were running)
# behind. Sessions are also explicitly torn down at task end and reaped
# opportunistically at worker start (see tasks/runner.py) — this is the last
# line of defense for the process exiting some other way.
atexit.register(destroy_all)
