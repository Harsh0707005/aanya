"""The one bounded-subprocess primitive: a call that CANNOT outlive its timeout.

Why this exists — a real incident: a background worker's single run_shell call
sat wedged for ~19 minutes, silently burning its turn budget, on a command
shaped like

    sh -c '... pkill -f x; sleep 2; npm run pack; \
           nohup ./dist/app --remote-debugging-port=9333 > /tmp/log 2>&1 & \
           sleep 8; echo done'

The old implementation ran a watchdog thread (`while proc.poll() is None: ...
kill at the deadline`) beside a main thread blocked in `proc.communicate()`.
Two things made that unbounded:

  1. `cmd &` makes the direct child (the shell) exit at once. The watchdog's
     loop condition was then false, so it returned WITHOUT killing anything.
  2. `communicate()` doesn't wait for the child, it waits for EOF on the
     stdout/stderr pipes. The backgrounded grandchild inherited the write ends
     of those pipes and kept them open, so `communicate()` blocked for as long
     as the grandchild lived — and with the watchdog gone, nothing could ever
     interrupt it. Reproduced: `sh -c 'sleep 300 & echo started'` with a 5s
     timeout was still blocked 20s later, with `sleep 300` still alive.

Killing only the direct child could never fix that: the orphan is what holds
the pipe. So this module does three things differently:

  * ONE thread drives everything with a selector over non-blocking pipes. There
    is no `communicate()` and no reader thread to get stuck; the loop itself
    owns the clock, so the deadline is checked every iteration no matter what
    the pipes are doing.
  * The child is its own session/group leader (`start_new_session=True`), and
    on timeout/cancel the WHOLE GROUP is SIGKILLed, so anything the command
    spawned dies with it and lets go of the pipes.
  * The pipes are closed by us, unconditionally, before returning. Even a
    grandchild that escaped the group (its own setsid) cannot hold the call
    open: we stop reading and leave.

The one deliberate softening: `on_deadline` may grant a grace extension (the
timeout inspector asks an LLM whether a still-running command is progressing).
That is only ever consulted while the DIRECT CHILD is alive. Once it has
exited, the only thing still running is whatever it left behind — which is the
exact thing this module exists to not wait for — so the call ends at the
deadline, no extension possible.
"""

from __future__ import annotations

import codecs
import io
import os
import selectors
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .timeout_inspector import DEFAULT_EXTENSION_GRACE_SECONDS

_READ_CHUNK = 65536
_TAIL_CHARS = 2000
# After a kill, how long we keep collecting bytes that were already in the
# pipes. The group is dead so EOF normally arrives instantly; this only bounds
# the pathological case (a grandchild that escaped the group).
_POST_KILL_DRAIN_SECONDS = 0.25
_REAP_WAIT_SECONDS = 2.0


@dataclass
class BoundedResult:
    returncode: int | None
    stdout: str
    stderr: str
    # "ok" | "timeout" | "cancelled" | "error". On "error" (failed to spawn)
    # the message is in `stderr`.
    status: str
    # Why the on_deadline hook said to stop, when it was consulted.
    reason: str = ""


@dataclass
class DeadlineInfo:
    elapsed_seconds: float
    timeout_seconds: float
    extension_round: int
    child_alive: bool
    recent_output: str


class _Stream:
    """One pipe: non-blocking fd + incremental decoder (universal newlines,
    like text=True, and a multi-byte char split across reads decodes right)."""

    def __init__(self, pipe: Any) -> None:
        self.pipe = pipe
        self.fd = pipe.fileno()
        self.chunks: list[str] = []
        self.eof = False
        self._decoder = io.IncrementalNewlineDecoder(
            codecs.getincrementaldecoder("utf-8")("replace"), translate=True
        )

    def feed(self, data: bytes) -> str:
        text = self._decoder.decode(data, final=False)
        if text:
            self.chunks.append(text)
        return text

    def finish(self) -> str:
        if self.eof:
            return ""
        self.eof = True
        text = self._decoder.decode(b"", final=True)
        if text:
            self.chunks.append(text)
        return text

    def text(self) -> str:
        return "".join(self.chunks)


def _kill_group(proc: subprocess.Popen, pgid: int) -> None:
    """SIGKILL the whole process group. Never raises.

    `pgid` was captured at spawn: with start_new_session the child leads its
    own group, so its pid IS the group id, and killpg(pgid) stays valid after
    the leader exits and is reaped (os.getpgid(proc.pid) would raise then —
    which is precisely the backgrounded-orphan case).
    """
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def run_bounded(
    command,
    *,
    timeout: float,
    cwd: str | None = None,
    shell: bool = False,
    env: dict | None = None,
    stdin=None,
    cancel_event: threading.Event | None = None,
    on_deadline: Callable[[DeadlineInfo], tuple[bool, str]] | None = None,
    grace_seconds: float = DEFAULT_EXTENSION_GRACE_SECONDS,
    poll_interval: float = 0.05,
) -> BoundedResult:
    """Run `command`, capture stdout/stderr, and return within `timeout`.

    on_deadline(info) -> (extend, reason): consulted at the deadline while the
    direct child is still alive; (True, ...) pushes the deadline out by
    `grace_seconds` (uncapped — the callback owns that policy). It runs on a
    helper thread so a slow callback (an LLM call) doesn't stop us draining the
    pipes; that thread never touches them.
    """
    try:
        proc = subprocess.Popen(
            command,
            shell=shell,
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except Exception as exc:
        return BoundedResult(None, "", f"failed to run command: {exc}", "error")

    pgid = proc.pid
    started = time.monotonic()
    deadline = started + timeout
    extension_round = 0
    status = "ok"
    reason = ""

    out = _Stream(proc.stdout)
    err = _Stream(proc.stderr)
    streams = {out.fd: out, err.fd: err}
    tail = ""
    sel = selectors.DefaultSelector()

    # (thread, result_holder) while an on_deadline consultation is in flight.
    pending: tuple[threading.Thread, list] | None = None

    def drain(wait: float) -> None:
        nonlocal tail
        if not sel.get_map():
            return
        for key, _ in sel.select(timeout=wait):
            s: _Stream = key.data
            try:
                data = os.read(s.fd, _READ_CHUNK)
            except BlockingIOError:
                continue
            except OSError:
                data = b""
            if data:
                text = s.feed(data)
                if text:
                    tail = (tail + text)[-_TAIL_CHARS:]
            else:
                tail_text = s.finish()
                if tail_text:
                    tail = (tail + tail_text)[-_TAIL_CHARS:]
                try:
                    sel.unregister(s.fd)
                except Exception:
                    pass

    try:
        for s in (out, err):
            os.set_blocking(s.fd, False)
            sel.register(s.fd, selectors.EVENT_READ, s)

        while True:
            if cancel_event is not None and cancel_event.is_set():
                status = "cancelled"
                _kill_group(proc, pgid)
                break

            child_alive = proc.poll() is None

            if pending is not None and not pending[0].is_alive():
                _, holder = pending
                pending = None
                extend, why = holder[0] if holder else (False, "")
                if extend and child_alive:
                    extension_round += 1
                    deadline = time.monotonic() + grace_seconds
                else:
                    status, reason = "timeout", why
                    _kill_group(proc, pgid)
                    break

            if pending is None and time.monotonic() >= deadline:
                if child_alive and on_deadline is not None:
                    info = DeadlineInfo(
                        elapsed_seconds=time.monotonic() - started,
                        timeout_seconds=float(timeout),
                        extension_round=extension_round,
                        child_alive=True,
                        recent_output=tail,
                    )
                    holder: list = []

                    def _consult(info=info, holder=holder) -> None:
                        try:
                            holder.append(tuple(on_deadline(info)))
                        except Exception as exc:
                            holder.append((False, f"deadline hook failed: {exc}"))

                    t = threading.Thread(target=_consult, daemon=True)
                    pending = (t, holder)
                    t.start()
                else:
                    status = "timeout"
                    _kill_group(proc, pgid)
                    break

            drain(poll_interval)
            if not sel.get_map():
                # Both pipes at EOF. If the child is still running just wait
                # for it (returns the moment it exits) instead of spinning.
                if proc.poll() is not None:
                    break
                try:
                    proc.wait(timeout=poll_interval)
                except subprocess.TimeoutExpired:
                    pass

        if status != "ok":
            end = time.monotonic() + _POST_KILL_DRAIN_SECONDS
            while sel.get_map() and time.monotonic() < end:
                drain(0.05)
    except Exception as exc:
        _kill_group(proc, pgid)
        return BoundedResult(None, out.text(), f"failed to run command: {exc}", "error")
    finally:
        try:
            sel.close()
        except Exception:
            pass
        for s in (out, err):
            s.finish()
            try:
                s.pipe.close()
            except Exception:
                pass
        try:
            proc.wait(timeout=_REAP_WAIT_SECONDS)
        except Exception:
            pass

    return BoundedResult(proc.returncode, out.text(), err.text(), status, reason)
