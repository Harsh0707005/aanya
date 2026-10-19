"""Auto-reloader for long-running aanya processes (dev-server pattern).

Like ``uvicorn --reload`` / nodemon: the reloader is a thin supervisor that
spawns the real agent as a child and restarts it when watched files change.
It does **not** rewrite any entrypoint — it wraps the normal launch.

Restarts are safe: memory, schedules, exchanges, and workflows live in
Postgres. Only in-memory background tasks are lost (same as a manual quit).
HUD chat turns and the active voice session id are snapshotted under
``~/.aanya/`` and restored when this supervisor respawns the child with
``AANYA_IS_RELOAD=1`` — a cold / manual launch still starts fresh.

Usage (auto-reload)::

    .venv/bin/aanya-reload aanya-voice
    .venv/bin/aanya-reload aanya-chat
    .venv/bin/aanya-reload aanya-server
    python -m orchestrator.reloader aanya-scheduler

Normal launch (no reload)::

    .venv/bin/aanya-voice
    .venv/bin/aanya-chat
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

# Repo root (parent of the orchestrator package). Watched end-to-end.
_REPO_ROOT = Path(__file__).resolve().parents[1]

_EXCLUDE_DIR_NAMES = frozenset({
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
    ".eggs",
    ".cursor",
    # Build OUTPUT, not source. A generated tree is written on every build,
    # and watching it turns one deploy into a restart loop: the build writes
    # manifests here -> the reloader restarts -> startup_recovery deploys ->
    # that build rewrites them -> restart... Measured live at 27 restarts in
    # 30 minutes after the PWA moved to Next.js, every single one triggered
    # by a web/.next/*.json manifest. Each restart is a window where the
    # reverse proxy has no upstream, which is what surfaced as intermittent
    # 502s. Nothing in here is source, so a change here never warrants a
    # restart — and static output is read from disk per-request anyway.
    ".next",       # Next.js build cache/output
    "out",         # Next.js static export (what FastAPI serves)
    # The whole marketing/admin frontend (website/) is a Next.js app the
    # BACKEND never imports or reads at runtime — Caddy serves its static
    # export. The auto-deploy rebuilds it on EVERY deploy, rewriting
    # website/out.prev/*.txt and website/data/metrics.json, which are watched
    # suffixes outside the "out"/".next" excludes above — so every single
    # deploy turned into a restart loop (measured: ~6 restarts for one
    # backend-only push), each killing in-flight work. Nothing under website/
    # ever warrants a backend restart.
    "website",
    ".turbo",
    ".swc",
    ".parcel-cache",
    ".nuxt",
    ".svelte-kit",
    "coverage",
})

# Prompt/config/code that affects the running agent.
_WATCH_SUFFIXES = frozenset({
    ".py",
    ".toml",
    ".txt",
    ".md",
    ".json",
    ".yaml",
    ".yml",
    ".cfg",
    ".ini",
    ".env",
})

_DEFAULT_DEBOUNCE_S = 0.5
_DEFAULT_POLL_S = 0.4
_CRASH_WINDOW_S = 2.0
_CRASH_BACKOFF_BASE_S = 2.0
_CRASH_BACKOFF_MAX_S = 30.0
_STOP_GRACE_S = 5.0

# The child self-reports whether real work is in flight (see busy_marker.py —
# NOT imported here on purpose, to keep this supervisor process free of any
# orchestrator-internal import; the two sides only share a file-naming
# convention and a tiny JSON shape). A code change still queues a restart
# immediately, but the kill itself waits for the marker to clear instead of
# firing the instant the debounce window elapses.
#
# One file PER PID, not one shared file — found from a real failure of the
# single-file version. Any OTHER core.run()-calling process on this machine
# (a one-shot `aanya "..."` call, aanya-scheduler, a manual test run) writes
# to the exact same path, so whichever process wrote last — even briefly, even
# for something unrelated — silently overwrote what the actual supervised
# child had reported, and a restart fired mid-task despite the real child
# still being busy. Per-pid files remove the shared resource entirely, so
# there is nothing left for a different process to clobber.
_BUSY_MARKER_DIR = Path.home() / ".aanya"

# No cap on how long a restart defers (removed 2026-08-16; was _MAX_DEFER_S,
# 2700s/45m). It existed as insurance against a busy signal that never clears
# — but a real incident showed the actual failure mode is the opposite one:
# a genuinely long-running background task (a multi-round build-verify-fix
# cycle against a live server, including AWS SSM round trips) hit the 2700s
# ceiling and was killed mid-verification anyway, losing the task's last step
# and its final report to the user. The work itself wasn't destroyed — it was
# already committed, pushed, and deployed by that point — but the interrupted
# task had to be manually restarted from scratch. Since the busy signal
# (busy_marker.py) has been verified accurate (see its own docstring), there
# is no longer a good reason to force a restart through while it still says
# busy — a deferred restart now simply waits for as long as real work is
# genuinely in flight.
#
# Throttles the "still waiting" log so a long-deferred restart doesn't spam
# one line per poll cycle.
_DEFER_LOG_INTERVAL_S = 15.0


def _busy_count(pid: int) -> int:
    """How many core.run() calls the supervised child (this exact pid)
    currently has in flight, per its own marker file. 0 (not busy) if that
    file is missing, unreadable, or malformed — unambiguous now that each
    pid has its own file: a process that never called enter() genuinely
    isn't busy, there is no other process's data it could be confused with."""
    try:
        data = json.loads((_BUSY_MARKER_DIR / f"reload_busy.{pid}.json").read_text())
        return max(0, int(data.get("count", 0)))
    except (OSError, ValueError, TypeError):
        return 0


# Editor-generated transient files that must never trigger a restart. Real
# incident: Vim's swap file for `.env` is named `.env.swp`, which starts with
# the exact same ".env." prefix used below to catch legitimate variants like
# `.env.local`/`.env.production` — so the swap file (touched on nearly every
# keystroke while `.env` is open) matched too, restarting the whole live
# session repeatedly while the user was just editing the file, not saving it.
# Covers the common editors, not just Vim, since the same prefix collision
# would happen with any editor's junk file for `.env`.
_EDITOR_JUNK_SUFFIXES = (".swp", ".swo", ".swn", ".swx", ".tmp", ".bak", "~")


def should_watch_file(path: Path) -> bool:
    """Return True if this file's changes should trigger a restart."""
    name = path.name
    if name.endswith(_EDITOR_JUNK_SUFFIXES) or (name.startswith("#") and name.endswith("#")):
        return False
    # Path(".env").suffix is "" — handle env files by name.
    if name == ".env" or name.startswith(".env."):
        return True
    return path.suffix.lower() in _WATCH_SUFFIXES


def is_excluded(path: Path, root: Path | None = None) -> bool:
    """True if path sits under an excluded directory (relative to root)."""
    root = (root or _REPO_ROOT).resolve()
    try:
        rel = path.resolve().relative_to(root)
    except ValueError:
        return True
    for part in rel.parts:
        if part in _EXCLUDE_DIR_NAMES or part.endswith(".egg-info"):
            return True
    return False


def scan_mtimes(root: Path | None = None) -> dict[str, int]:
    """Map watched file paths → ``st_mtime_ns`` under ``root``."""
    root = (root or _REPO_ROOT).resolve()
    out: dict[str, int] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in _EXCLUDE_DIR_NAMES and not d.endswith(".egg-info")
        ]
        for name in filenames:
            path = Path(dirpath) / name
            if not should_watch_file(path):
                continue
            if is_excluded(path, root):
                continue
            try:
                out[str(path)] = path.stat().st_mtime_ns
            except OSError:
                continue
    return out


def diff_mtimes(
    previous: dict[str, int], current: dict[str, int]
) -> list[str]:
    """Return paths that were added, removed, or modified."""
    changed: list[str] = []
    for path, mtime in current.items():
        if previous.get(path) != mtime:
            changed.append(path)
    for path in previous:
        if path not in current:
            changed.append(path)
    return changed


class Debouncer:
    """Collapse a burst of file events into one restart after ``delay`` quiet."""

    def __init__(self, delay: float = _DEFAULT_DEBOUNCE_S) -> None:
        self.delay = delay
        self._deadline: float | None = None
        self._paths: list[str] = []

    def ping(self, paths: list[str], now: float | None = None) -> None:
        if not paths:
            return
        now = time.monotonic() if now is None else now
        self._deadline = now + self.delay
        # Keep the first path for the log line; later ones are just noise.
        if not self._paths:
            self._paths = list(paths)

    def ready(self, now: float | None = None) -> list[str] | None:
        """If the quiet period elapsed, return the paths and clear state."""
        if self._deadline is None:
            return None
        now = time.monotonic() if now is None else now
        if now < self._deadline:
            return None
        paths = self._paths
        self.clear()
        return paths

    def clear(self) -> None:
        self._deadline = None
        self._paths = []

    @property
    def pending(self) -> bool:
        return self._deadline is not None


class CrashLoopGuard:
    """Back off when the child dies within ``window`` seconds repeatedly."""

    def __init__(
        self,
        window: float = _CRASH_WINDOW_S,
        base_backoff: float = _CRASH_BACKOFF_BASE_S,
        max_backoff: float = _CRASH_BACKOFF_MAX_S,
    ) -> None:
        self.window = window
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff
        self.rapid_exits = 0

    def record(self, lived: float) -> float:
        """Return seconds to sleep before the next start (0 = none)."""
        if lived < self.window:
            self.rapid_exits += 1
            delay = min(
                self.max_backoff,
                self.base_backoff * (2 ** (self.rapid_exits - 1)),
            )
            return delay
        self.rapid_exits = 0
        return 0.0

    def reset(self) -> None:
        self.rapid_exits = 0


def _log(msg: str) -> None:
    print(f"[reloader] {msg}", file=sys.stderr, flush=True)


def _resolve_command(argv: list[str]) -> list[str]:
    """Turn a console-script name into an absolute path when possible."""
    if not argv:
        raise ValueError("empty command")
    head, *rest = argv
    # Prefer the sibling of this interpreter (the active venv's bin/).
    venv_candidate = Path(sys.executable).parent / head
    if venv_candidate.is_file() and os.access(venv_candidate, os.X_OK):
        return [str(venv_candidate), *rest]
    return list(argv)


def start_child(
    command: list[str],
    *,
    is_reload: bool = False,
) -> subprocess.Popen:
    """Spawn the agent in its own process group (so we can kill the tree).

    ``is_reload=True`` (set after a file-change kill, not on the first start
    or a crash-loop respawn) puts ``AANYA_IS_RELOAD=1`` in the child's env so
    voice/HUD can restore the prior session snapshot. Cold starts omit the
    flag entirely so a leftover snapshot is discarded rather than restored.
    """
    env = os.environ.copy()
    if is_reload:
        env["AANYA_IS_RELOAD"] = "1"
        _log(f"starting (reload): {' '.join(command)}")
    else:
        env.pop("AANYA_IS_RELOAD", None)
        _log(f"starting: {' '.join(command)}")
    return subprocess.Popen(
        command,
        cwd=str(_REPO_ROOT),
        env=env,
        start_new_session=True,
    )


def stop_child(proc: subprocess.Popen, *, grace: float = _STOP_GRACE_S) -> int:
    """SIGTERM the child's process group, then SIGKILL if it outlives grace."""
    if proc.poll() is not None:
        return int(proc.returncode or 0)

    pid = proc.pid
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            proc.terminate()
        except ProcessLookupError:
            return int(proc.returncode or 0)

    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return int(proc.returncode or 0)
        time.sleep(0.05)

    _log(f"child pid {pid} ignored SIGTERM — sending SIGKILL")
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    proc.wait(timeout=2)
    return int(proc.returncode or 0)


def run_reloader(
    command: list[str],
    *,
    watch_root: Path | None = None,
    debounce_s: float = _DEFAULT_DEBOUNCE_S,
    poll_s: float = _DEFAULT_POLL_S,
    crash_window_s: float = _CRASH_WINDOW_S,
    defer_log_interval_s: float = _DEFER_LOG_INTERVAL_S,
) -> int:
    """Supervise ``command`` until Ctrl-C or a long-lived child exit.

    - File change → queue a restart (debounced) → kill child → restart, but
      ONLY once the child reports (via its busy marker file) that it has no
      `core.run()` call in flight — a background task or the foreground
      manager's own turn defers the kill rather than being cut off mid-work.
      No cap on how long this waits (removed 2026-08-16, see below) — a
      pending code change just sits deferred for as long as real work is
      genuinely in flight, however long that takes.
    - Child exits on its own after living ≥ ``crash_window_s`` → propagate
      that exit code and stop.
    - Child dies within ``crash_window_s`` repeatedly → back off, then
      restart (crash-loop protection) instead of hammering.
    """
    root = (watch_root or _REPO_ROOT).resolve()
    command = _resolve_command(command)
    debouncer = Debouncer(delay=debounce_s)
    crash_guard = CrashLoopGuard(window=crash_window_s)
    snapshot = scan_mtimes(root)
    proc: subprocess.Popen | None = None
    started_at = 0.0
    # Set True the moment a file-change kill is decided, and — this is the
    # part that matters — kept True across any crash-loop retries that
    # follow, not just the very next spawn. A real bug: this used to be
    # reset to False immediately after EVERY start_child() call, in the same
    # loop iteration that then checks whether that same child immediately
    # crashed. So if the reload-triggered respawn died quickly (a transient
    # import/syntax error — exactly the likely case while actively editing
    # code, which is when reload fires) the retry silently reverted to a
    # cold start, and reload_session.begin_or_restore() unconditionally
    # discards the saved HUD/session snapshot on a cold start. The eventual
    # working process therefore came up with no memory of the conversation,
    # even though the restart really was reload-triggered. Never explicitly
    # reset back to False once set — it doesn't need to be: a child that
    # lives long enough to exit "naturally" makes this supervisor propagate
    # that exit and return (below), so there is no later spawn that could be
    # mislabeled by a stale True value.
    reload_intent = False
    shutting_down = False
    # A restart the debouncer has decided on, but that's being held back
    # because the child reports real work still in flight.
    pending_reason: str | None = None
    pending_since: float | None = None
    pending_last_log = 0.0

    def _handle_signal(signum: int, _frame) -> None:
        nonlocal shutting_down
        shutting_down = True
        _log(f"received signal {signum} — stopping")

    # signal.signal only works in the main thread — skip when embedded in
    # tests/workers rather than raising.
    previous_sigint = previous_sigterm = None
    try:
        previous_sigint = signal.signal(signal.SIGINT, _handle_signal)
        previous_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
    except ValueError:
        pass

    try:
        while not shutting_down:
            if proc is None:
                # reload_intent is NOT reset here (see its declaration above) —
                # it stays whatever it was through a crash-loop retry, so every
                # spawn in one reload episode (including retries) carries the
                # same signal.
                proc = start_child(command, is_reload=reload_intent)
                started_at = time.monotonic()
                pending_reason = None
                pending_since = None
                # Re-baseline after a successful start so the restart itself
                # (or editor junk) doesn't immediately retrigger.
                snapshot = scan_mtimes(root)

            # Child exited?
            code = proc.poll()
            if code is not None:
                lived = time.monotonic() - started_at
                backoff = crash_guard.record(lived)
                if backoff > 0:
                    _log(
                        f"child exited after {lived:.2f}s with code {code} "
                        f"(rapid crash #{crash_guard.rapid_exits}) — "
                        f"backing off {backoff:.1f}s"
                    )
                    time.sleep(backoff)
                    if shutting_down:
                        return int(code)
                    proc = None
                    continue
                # Lived long enough then exited on its own — propagate.
                _log(f"child exited with code {code} — propagating")
                return int(code)

            # Watch for changes.
            current = scan_mtimes(root)
            changed = diff_mtimes(snapshot, current)
            if changed:
                snapshot = current
                debouncer.ping(changed)
            ready = debouncer.ready()
            if ready is not None and pending_since is None:
                rel = ready[0]
                try:
                    rel = str(Path(ready[0]).resolve().relative_to(root))
                except ValueError:
                    pass
                pending_reason = rel
                pending_since = time.monotonic()
                pending_last_log = 0.0

            if pending_since is not None:
                busy = _busy_count(proc.pid)
                waited = time.monotonic() - pending_since
                if busy <= 0:
                    _log(f"change detected in {pending_reason} — restarting")
                    reload_intent = True
                    stop_child(proc)
                    crash_guard.reset()
                    proc = None
                    pending_reason = None
                    pending_since = None
                    continue
                if waited - pending_last_log >= defer_log_interval_s:
                    pending_last_log = waited
                    _log(
                        f"change detected in {pending_reason} — deferring restart, "
                        f"{busy} task(s) still running ({waited:.0f}s waited)"
                    )

            time.sleep(poll_s)

        # Ctrl-C / SIGTERM path.
        if proc is not None and proc.poll() is None:
            stop_child(proc)
        return 0
    finally:
        if previous_sigint is not None:
            signal.signal(signal.SIGINT, previous_sigint)
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
        if proc is not None and proc.poll() is None:
            stop_child(proc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aanya-reload",
        description=(
            "Supervise an aanya process and restart it when code/config "
            "changes. Restarts are safe — durable state lives in Postgres."
        ),
    )
    parser.add_argument(
        "command",
        nargs="+",
        help="entrypoint to run, e.g. aanya-voice / aanya-chat / aanya-server",
    )
    parser.add_argument(
        "--watch-root",
        type=Path,
        default=None,
        help="directory to watch (default: repo root)",
    )
    parser.add_argument(
        "--debounce",
        type=float,
        default=_DEFAULT_DEBOUNCE_S,
        help=f"seconds to wait after the last change before restarting "
             f"(default {_DEFAULT_DEBOUNCE_S})",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=_DEFAULT_POLL_S,
        help=f"filesystem poll interval in seconds (default {_DEFAULT_POLL_S})",
    )
    args = parser.parse_args(argv)
    return run_reloader(
        args.command,
        watch_root=args.watch_root,
        debounce_s=args.debounce,
        poll_s=args.poll,
    )


if __name__ == "__main__":
    raise SystemExit(main())
