"""A memory allowance for each coding-agent run (Linux, cgroup v2).

Why: a Claude Code or Cursor run is a tree of processes (the CLI, its node
children, whatever build it starts). One runaway build can take the whole
box's memory and the kernel's OOM killer then picks the biggest process —
often the brain itself, which takes every user down. With each run in its
own cgroup under a ``memory.max``, the kernel kills THAT run's tree
(``memory.oom.group``) and nothing else notices.

How: the agent subprocess is started with a ``preexec_fn`` that creates
``<unit cgroup>/agent-<label>``, writes the limit, and moves itself in before
exec; bwrap and everything under it inherit the cgroup. Afterwards
``finish()`` reads whether an OOM kill happened and removes the directory.

What the host needs: the server's systemd unit must delegate its cgroup
(``Delegate=memory pids`` + ``DelegateSubgroup=supervisor`` in
deploy/aanya-server.service). Without delegation the directory cannot be
created and this module FAILS OPEN — the agent runs with no cap, and one
warning per process says so. It never stops an agent from running.

``AANYA_AGENT_MEMORY_MB`` sets the allowance (default 1536; 0 = off).
"""

from __future__ import annotations

import os
import sys
import threading
import time

_CGROUP_ROOT = "/sys/fs/cgroup"
_DEFAULT_MB = 1536
# Swap the run may use on top of its RAM allowance. Small on purpose: a cap
# that can spill into 8 GB of swap is not a cap, and a run deep in swap
# starves everything else for IO.
_SWAP_MB = 256

_warned = False
_lock = threading.Lock()
_unit_dir_cache: list = [0.0, None]  # [checked_at, path or None]


def limit_mb() -> int:
    raw = (os.environ.get("AANYA_AGENT_MEMORY_MB") or "").strip()
    if not raw:
        return _DEFAULT_MB
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return _DEFAULT_MB


def enabled() -> bool:
    return sys.platform.startswith("linux") and limit_mb() > 0


def _warn_once(msg: str) -> None:
    global _warned
    with _lock:
        if _warned:
            return
        _warned = True
    print(f"[agent_cgroup] warning: {msg}", file=sys.stderr)


def _own_cgroup(root: str = _CGROUP_ROOT) -> str | None:
    """This process's cgroup v2 directory, or None when not on cgroup v2."""
    try:
        with open("/proc/self/cgroup", encoding="utf-8") as fh:
            for line in fh:
                hid, _, rest = line.strip().partition(":")
                if hid == "0":
                    # "0::/system.slice/aanya-server.service/supervisor"
                    path = rest.split(":", 1)[1] if ":" in rest else rest
                    return os.path.normpath(root + "/" + path.lstrip("/"))
    except OSError:
        return None
    return None


def _controllers_enabled(d: str) -> set[str]:
    try:
        with open(os.path.join(d, "cgroup.subtree_control"), encoding="utf-8") as fh:
            return set(fh.read().split())
    except OSError:
        return set()


def _enable_memory(d: str) -> bool:
    if "memory" in _controllers_enabled(d):
        return True
    try:
        with open(os.path.join(d, "cgroup.subtree_control"), "w", encoding="utf-8") as fh:
            fh.write("+memory")
        return True
    except OSError:
        return False


def _has_processes(d: str) -> bool:
    try:
        with open(os.path.join(d, "cgroup.procs"), encoding="utf-8") as fh:
            return bool(fh.read().strip())
    except OSError:
        return True


def _move_self(d: str) -> bool:
    try:
        with open(os.path.join(d, "cgroup.procs"), "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        return True
    except OSError:
        return False


def unit_dir(root: str = _CGROUP_ROOT, *, use_cache: bool = True) -> str | None:
    """The delegated cgroup the per-agent groups go under, with the memory
    controller enabled there — or None when the host does not allow it.

    Two layouts work:
    - systemd ``DelegateSubgroup=supervisor``: we are in ``<unit>/supervisor``
      and ``<unit>`` is free of processes, so ``memory`` can be enabled for
      its children.
    - plain ``Delegate=yes``: we sit in ``<unit>`` itself. cgroup v2 forbids
      enabling controllers for children while the parent has processes, so we
      first move this process into ``<unit>/supervisor`` ourselves.
    """
    now = time.monotonic()
    if use_cache and _unit_dir_cache[1] is not None and now - _unit_dir_cache[0] < 300:
        return _unit_dir_cache[1]
    own = _own_cgroup(root)
    if own is None:
        return None
    candidates = []
    if os.path.basename(own) == "supervisor":
        candidates.append(os.path.dirname(own))
    candidates.append(own)
    for unit in candidates:
        if not os.access(unit, os.W_OK):
            continue
        if unit == own and _has_processes(unit):
            sup = os.path.join(unit, "supervisor")
            try:
                os.makedirs(sup, exist_ok=True)
            except OSError:
                continue
            if not _move_self(sup):
                continue
        if _enable_memory(unit):
            _unit_dir_cache[:] = [now, unit]
            return unit
    return None


class Allowance:
    """One agent run's cgroup. Create before Popen, pass ``preexec`` as
    ``preexec_fn``, call ``finish()`` after the process has exited."""

    def __init__(self, label: str, *, root: str = _CGROUP_ROOT, mb: int | None = None):
        self.mb = limit_mb() if mb is None else mb
        self.path: str | None = None
        self.active = False
        if not enabled() and mb is None:
            return
        if self.mb <= 0:
            return
        unit = unit_dir(root)
        if unit is None:
            _warn_once(
                "cannot create a cgroup for agent runs here, so they run with no memory cap "
                "(the server's systemd unit needs Delegate=memory pids and DelegateSubgroup=supervisor)"
            )
            return
        safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in label)[:48]
        d = os.path.join(unit, f"agent-{safe}-{os.getpid()}-{int(time.time() * 1000) % 1_000_000}")
        try:
            os.makedirs(d, exist_ok=False)
            with open(os.path.join(d, "memory.max"), "w", encoding="utf-8") as fh:
                fh.write(str(self.mb * 1024 * 1024))
            for name, value in (("memory.swap.max", str(_SWAP_MB * 1024 * 1024)), ("memory.oom.group", "1")):
                try:
                    with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
                        fh.write(value)
                except OSError:
                    pass  # older kernels: the RAM cap still holds
        except OSError as exc:
            _warn_once(f"could not set up an agent cgroup ({exc}); agent runs have no memory cap")
            try:
                os.rmdir(d)
            except OSError:
                pass
            return
        self.path = d
        self.active = True

    # Runs in the child between fork and exec: must only do tiny, safe work.
    def preexec(self) -> None:
        if not self.path:
            return
        try:
            with open(os.path.join(self.path, "cgroup.procs"), "w") as fh:
                fh.write(str(os.getpid()))
        except OSError:
            pass  # the run proceeds uncapped rather than not at all

    def preexec_fn(self):
        """``None`` when there is nothing to do, so Popen stays on its fast path."""
        return self.preexec if self.active else None

    def oom_killed(self) -> bool:
        if not self.path:
            return False
        try:
            with open(os.path.join(self.path, "memory.events"), encoding="utf-8") as fh:
                for line in fh:
                    k, _, v = line.partition(" ")
                    if k in ("oom_kill", "oom_group_kill") and int(v or 0) > 0:
                        return True
        except (OSError, ValueError):
            pass
        return False

    def finish(self) -> bool:
        """Remove the cgroup; returns whether the run was killed for memory."""
        if not self.path:
            return False
        killed = self.oom_killed()
        # The directory can only go once every process in it is gone; a
        # straggler (a daemon the build left behind) is killed so the group
        # does not leak.
        for _ in range(20):
            try:
                os.rmdir(self.path)
                break
            except OSError:
                try:
                    with open(os.path.join(self.path, "cgroup.kill"), "w", encoding="utf-8") as fh:
                        fh.write("1")
                except OSError:
                    pass
                time.sleep(0.05)
        self.path = None
        self.active = False
        return killed

    def note(self, agent: str) -> str:
        return (
            f"{agent} was stopped because it went over its memory allowance ({self.mb} MB). "
            "The work it had done so far may be on disk. Something it ran used too much memory "
            "(a build, a test suite, a large data load): retry with a lighter step, or do that "
            "part in smaller pieces."
        )
