"""Cross-process mutual exclusion for who owns the microphone / wake listener.

Exactly ONE process may hold a Porcupine/OpenWakeWord instance against the
shared mic. Uses ``fcntl.flock`` on ``~/.aanya/voice_mic.lock``.
"""

from __future__ import annotations

import atexit
import fcntl
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_LOCK_DIR = Path.home() / ".aanya"
_LOCK_PATH = _LOCK_DIR / "voice_mic.lock"

# Handles still held by this process — released on atexit.
_held: list["MicLockHandle"] = []


@dataclass
class MicLockHandle:
    name: str
    pid: int
    started: float
    _fd: int

    def release(self) -> None:
        release(self)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists but not ours to signal — treat as alive.
        return True
    except Exception:
        return False


def acquire(name: str) -> MicLockHandle | None:
    """Try to take exclusive ownership of the mic. Returns a handle or None.

    Never raises into callers.
    """
    try:
        _LOCK_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(_LOCK_PATH), os.O_RDWR | os.O_CREAT, 0o600)
    except Exception:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        try:
            os.close(fd)
        except Exception:
            pass
        return None
    try:
        meta = {
            "pid": os.getpid(),
            "name": str(name),
            "started": time.time(),
        }
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, (json.dumps(meta) + "\n").encode("utf-8"))
        os.fsync(fd)
        handle = MicLockHandle(
            name=meta["name"],
            pid=meta["pid"],
            started=meta["started"],
            _fd=fd,
        )
        _held.append(handle)
        return handle
    except Exception:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass
        return None


def release(handle: MicLockHandle | None) -> None:
    """Drop a previously acquired lock. Never raises."""
    if handle is None:
        return
    try:
        if handle in _held:
            _held.remove(handle)
    except Exception:
        pass
    fd = getattr(handle, "_fd", None)
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(fd)
    except Exception:
        pass
    try:
        handle._fd = -1  # type: ignore[attr-defined]
    except Exception:
        pass


def owner() -> dict[str, Any] | None:
    """Read lock metadata; return None if free or the recorded pid is dead."""
    try:
        if not _LOCK_PATH.exists():
            return None
        raw = _LOCK_PATH.read_text(encoding="utf-8").strip()
        if not raw:
            return None
        data = json.loads(raw.splitlines()[0])
        pid = int(data.get("pid") or 0)
        if not _pid_alive(pid):
            return None
        return {
            "pid": pid,
            "name": str(data.get("name") or ""),
            "started": float(data.get("started") or 0.0),
        }
    except Exception:
        return None


def _atexit_release() -> None:
    for h in list(_held):
        release(h)


atexit.register(_atexit_release)
