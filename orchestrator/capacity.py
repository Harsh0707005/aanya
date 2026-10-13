"""Admission by live machine capacity instead of fixed caps.

Background workers and coding agents (cursor_agent / claude_code) used to be
gated by fixed numbers: 5 workers, 1 coding agent. With one coding slot, every
code task waited silently for whichever agent was running (one run measured
9,056s, nearly all of it waiting), and the waiting workers kept their worker
slots, so unrelated tasks queued behind them while the machine sat idle.

Now something starts when the machine has room for it RIGHT NOW:

- CPU: 1-minute load average per core, plus the load of things admitted in the
  last few seconds (the load average only catches up after ~a minute).
- Memory: what the OS considers free — macOS `kern.memorystatus_level` (the
  figure behind memory pressure; `vm_stat`'s free pages ignore compression and
  read near zero on a healthy Mac), Linux `MemAvailable` — minus memory
  reserved for recent admissions.

Each kind has an estimated cost (memory, load). A request is admitted when,
after adding its cost to what is already measured and reserved, memory stays
above the floor and load stays under the ceiling. The first item of a kind is
always admitted, so work can never deadlock on a busy machine; it just runs
one at a time until load comes down.

There is no hard count. An explicit ceiling can still be set
(AANYA_MAX_WORKERS / AANYA_CODING_CONCURRENCY) and is applied on top.

Tunables (env): AANYA_CAPACITY_MEM_FLOOR_MB, AANYA_CAPACITY_<KIND>_LOAD_CEILING,
AANYA_CAPACITY_<KIND>_MB, AANYA_CAPACITY_<KIND>_LOAD (kind = CODING or WORKER),
AANYA_CAPACITY=off
(admit everything; for debugging only).
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

# Estimated cost of one more of each kind. A coding agent is a node CLI plus
# its children (language servers, test runs); a worker is mostly waiting on an
# LLM API, but its tools (shell, browser calls) cost something.
_DEFAULT_COST = {
    "coding": (450, 0.35),   # MB, cores
    "worker": (40, 0.10),
}
_RESERVE_SECONDS = 45.0      # how long an admission counts before measurements show it
_SAMPLE_TTL = 1.0
# Load average per core above which another one waits. Workers mostly wait on
# an LLM API, so they tolerate a busier CPU than a coding agent (which builds,
# indexes and runs tests). macOS load averages also run high for the work done.
_DEFAULT_LOAD_CEILING = {"coding": 1.0, "worker": 1.5}

_lock = threading.Lock()
# [expires_at, mb, cores, kind] — dropped after _RESERVE_SECONDS, or as soon as
# the admitted thing finishes (release), whichever is first.
_reservations: list[list] = []
_sample: "Sample | None" = None
_sample_at = 0.0
_total_mb_cache: float | None = None


@dataclass
class Sample:
    cpus: int
    load1: float
    mem_total_mb: float | None
    mem_free_mb: float | None

    @property
    def load_per_core(self) -> float:
        return self.load1 / max(1, self.cpus)


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def enabled() -> bool:
    return (os.environ.get("AANYA_CAPACITY") or "").strip().lower() not in {"0", "off", "false", "no"}


def _total_mb() -> float | None:
    global _total_mb_cache
    if _total_mb_cache is not None:
        return _total_mb_cache
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2)
            _total_mb_cache = int(out.stdout.strip()) / 2**20
        else:
            with open("/proc/meminfo") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        _total_mb_cache = int(line.split()[1]) / 1024
                        break
    except Exception:
        _total_mb_cache = None
    return _total_mb_cache


def _free_mb(total: float | None) -> float | None:
    try:
        if sys.platform == "darwin":
            out = subprocess.run(
                ["sysctl", "-n", "kern.memorystatus_level"], capture_output=True, text=True, timeout=2
            )
            pct = float(out.stdout.strip())
            return total * pct / 100.0 if total else None
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024
    except Exception:
        return None
    return None


def _measure() -> Sample:
    try:
        load1 = os.getloadavg()[0]
    except (OSError, AttributeError):
        load1 = 0.0
    total = _total_mb()
    return Sample(cpus=os.cpu_count() or 1, load1=load1, mem_total_mb=total, mem_free_mb=_free_mb(total))


def sample() -> Sample:
    """The current measurement, refreshed at most once a second."""
    global _sample, _sample_at
    now = time.monotonic()
    with _lock:
        if _sample is not None and now - _sample_at < _SAMPLE_TTL:
            return _sample
    s = _measure()
    with _lock:
        _sample, _sample_at = s, time.monotonic()
    return s


def _cost(kind: str) -> tuple[float, float]:
    mb, cores = _DEFAULT_COST.get(kind, _DEFAULT_COST["worker"])
    up = kind.upper()
    return _env_float(f"AANYA_CAPACITY_{up}_MB", mb), _env_float(f"AANYA_CAPACITY_{up}_LOAD", cores)


def _reserved(now: float) -> tuple[float, float]:
    _reservations[:] = [r for r in _reservations if r[0] > now]
    return sum(r[1] for r in _reservations), sum(r[2] for r in _reservations)


def _load_ceiling(kind: str) -> float:
    default = _DEFAULT_LOAD_CEILING.get(kind, _DEFAULT_LOAD_CEILING["worker"])
    return _env_float(f"AANYA_CAPACITY_{kind.upper()}_LOAD_CEILING", default)


def _mem_floor_mb(s: Sample) -> float:
    default = max(512.0, 0.08 * (s.mem_total_mb or 0))
    return _env_float("AANYA_CAPACITY_MEM_FLOOR_MB", default)


def check(kind: str, running_of_kind: int) -> tuple[bool, str]:
    """Would one more `kind` fit right now? Returns (ok, reason when not)."""
    if not enabled() or running_of_kind <= 0:
        return True, ""
    s = sample()
    mb, cores = _cost(kind)
    with _lock:
        res_mb, res_cores = _reserved(time.monotonic())
    ceiling = _load_ceiling(kind)
    load_after = (s.load1 + res_cores + cores) / max(1, s.cpus)
    if load_after > ceiling:
        return False, f"CPU busy (load {s.load_per_core:.2f}/core, limit {ceiling:.2f})"
    if s.mem_free_mb is not None:
        free_after = s.mem_free_mb - res_mb - mb
        floor = _mem_floor_mb(s)
        if free_after < floor:
            return False, f"memory low ({s.mem_free_mb:.0f} MB free, keeping {floor:.0f} MB spare)"
    return True, ""


def reserve(kind: str) -> None:
    """Count an admission against capacity until measurements reflect it."""
    if not enabled():
        return
    mb, cores = _cost(kind)
    with _lock:
        _reservations.append([time.monotonic() + _RESERVE_SECONDS, mb, cores, kind])


def release(kind: str) -> None:
    """One `kind` finished: drop its pending reservation if it still has one.

    Without this a burst of short tasks kept counting against memory for the
    full reservation window after they had already finished.
    """
    with _lock:
        for i, r in enumerate(_reservations):
            if r[3] == kind:
                del _reservations[i]
                return


def status() -> dict:
    s = sample()
    with _lock:
        res_mb, res_cores = _reserved(time.monotonic())
    return {
        "enabled": enabled(),
        "cpus": s.cpus,
        "load1": round(s.load1, 2),
        "load_per_core": round(s.load_per_core, 2),
        "load_ceiling": {k: _load_ceiling(k) for k in _DEFAULT_LOAD_CEILING},
        "mem_total_mb": round(s.mem_total_mb) if s.mem_total_mb else None,
        "mem_free_mb": round(s.mem_free_mb) if s.mem_free_mb is not None else None,
        "mem_floor_mb": round(_mem_floor_mb(s)),
        "reserved_mb": round(res_mb),
        "reserved_cores": round(res_cores, 2),
    }


def _reset_for_tests() -> None:
    global _sample, _sample_at
    with _lock:
        _reservations.clear()
        _sample, _sample_at = None, 0.0
