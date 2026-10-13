"""Stop a subprocess together with everything it started.

`proc.kill()` signals only the direct child. A coding agent (cursor-agent,
claude) runs shell commands and helper servers of its own, and those were left
running, reparented to launchd, after a task was cancelled. This kills the
whole tree, children first.

Deliberately not a new session / process group: agents stay in aanya's own
group so that stopping aanya (Ctrl+C, the launcher, the reloader) still takes
them down with it.
"""

from __future__ import annotations

import os
import signal
import subprocess


def descendants(pid: int) -> list[int]:
    """Every process below `pid`, deepest first."""
    try:
        out = subprocess.run(["ps", "-Ao", "pid=,ppid="], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found: list[int] = []
    stack = list(children.get(pid, []))
    while stack:
        p = stack.pop()
        found.append(p)
        stack.extend(children.get(p, []))
    return list(reversed(found))


def kill_tree(proc) -> None:
    """SIGKILL `proc` (a Popen) and all of its descendants. Never raises."""
    try:
        pids = descendants(proc.pid)
    except Exception:
        pids = []
    try:
        proc.kill()
    except Exception:
        pass
    for p in pids:
        try:
            os.kill(p, signal.SIGKILL)
        except Exception:
            pass
