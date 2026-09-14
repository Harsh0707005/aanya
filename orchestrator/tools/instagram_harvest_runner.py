"""Detached, self-contained Instagram profile harvest runner.

An operator launches this ONCE, as its own OS process::

    orchestrator/tools/scripts/instagram_harvest_start.sh --start-username maayapesu
    python -m orchestrator.tools.instagram_harvest_runner --start-username maayapesu
    python -m orchestrator.tools.instagram_harvest_runner --status
    python -m orchestrator.tools.instagram_harvest_runner --stop

It then walks Instagram profile → profile, forever, until it is stopped. Every
step is the real browser: it reads the rendered profile page, clicks into
Suggestions / Followers / the home feed and navigates to the post author. No
HTTP scraping of Instagram, no private JSON endpoints, no LLM and no vision at
runtime (deterministic DOM only).

Design notes — each one is a failure that actually happened:

* **Storage is inside the tool's flow, and verified.** Every batch goes through
  ``instagram_profiles._store_profiles(..., verify=True)``, which uploads the
  picture bytes content-addressed to S3, HEADs the object back, upserts the
  ``image_harvest.instagram_profiles`` row over SSM, then SELECTs the rows back
  and compares sha256 + byte size. A profile is never counted as stored unless
  the object and the row are both confirmed — a failure is logged loudly as
  ``STORE ERROR`` and counted, never swallowed.
* **No caps.** No depth cap, no profile-count cap. It stops when asked (stop
  file / SIGTERM) or errors out of seeds. ``--max-profiles`` exists only as an
  explicit test/ops override.
* **Batched writes.** Profiles are buffered and flushed every ``--batch-size``
  (default 5) and once more on the way out, so nothing is lost on exit and a
  long walk is not one S3 + Postgres round trip per profile.
* **Survives anything.** A bad profile, a browser timeout, a network error or a
  rate limit is logged and skipped; the loop never dies on one. State
  (visited / frontier / counters) is checkpointed to disk every step, so a
  restart resumes instead of re-walking.
* **Owns its tab.** It claims its own Instagram tab up front and the tool
  re-asserts that tab before every browser action, so the every-5-minute Gmail
  monitor sharing the same browser can't make us navigate its tab or misreport
  "not signed in".
* **Celebrity accounts are wanted.** Nothing filters on follower count or fame,
  and a profile whose counts don't parse is still harvested and stored.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import traceback
from collections import deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

STATE_DIR_ENV = "INSTAGRAM_HARVEST_STATE_DIR"
DEFAULT_STATE_DIR = Path.home() / ".aanya" / "instagram_harvest"
DEFAULT_PACING_S = 4.0
DEFAULT_SESSION_BACKOFF_S = 300.0
DEFAULT_MAX_FRONTIER = 5000
_RATE_LIMIT_MAX_BACKOFF_S = 900.0
_RATE_LIMIT_MIN_BACKOFF_S = 30.0


def _log(msg: str) -> None:
    print(f"[ig] {time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}", flush=True)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _load_env() -> None:
    """Load the repo .env (AWS keys, etc.) before importing the tool."""
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(env_file, override=False)
        return
    except Exception:
        pass
    try:
        for line in env_file.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key and key not in os.environ:
                os.environ[key] = value.strip().strip('"').strip("'")
    except OSError:
        pass


_load_env()

from . import instagram_profiles as ip  # noqa: E402  (needs the.env loaded first)


# ---------------------------------------------------------------------------
# paths / lock / stop
# ---------------------------------------------------------------------------


def _state_dir() -> Path:
    raw = (os.environ.get(STATE_DIR_ENV) or "").strip()
    path = Path(raw).expanduser() if raw else DEFAULT_STATE_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _state_path() -> Path:
    return _state_dir() / "state.json"


def _pid_path() -> Path:
    return _state_dir() / "runner.pid"


def _lock_path() -> Path:
    return _state_dir() / "runner.lock"


def _stop_path() -> Path:
    return _state_dir() / "stop"


def _log_path() -> Path:
    return _state_dir() / "runner.log"


def _read_pid() -> int | None:
    try:
        raw = _pid_path().read_text().strip()
    except OSError:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Stop:
    """Stop requested by SIGTERM/SIGINT/SIGHUP or by the stop file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.flag = False
        self.reason: str | None = None

    def install(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                signal.signal(sig, self._handler)
            except (ValueError, OSError):
                pass

    def _handler(self, signum, _frame) -> None:  # pragma: no cover - signal path
        self.flag = True
        self.reason = f"signal {signum}"

    def requested(self) -> bool:
        if self.flag:
            return True
        try:
            if self.path.exists():
                self.flag = True
                self.reason = "stop file"
                return True
        except OSError:
            return False
        return False

    # lets the tool's cooperative sleeps be cancelled by a stop request
    def is_set(self) -> bool:
        return self.requested()


def _acquire_lock():
    """Return the lock file handle, or None when another runner holds it."""
    try:
        fh = open(_lock_path(), "a+")
    except OSError as exc:
        raise RuntimeError(f"cannot open lock file {_lock_path()}: {exc}") from exc
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _lock_held() -> bool:
    fh = _acquire_lock()
    if fh is None:
        return True
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()
    return False


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(state: dict[str, Any]) -> None:
    path = _state_path()
    tmp = path.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False))
        os.replace(tmp, path)
    except OSError as exc:
        _log(f"warning: could not checkpoint state: {type(exc).__name__}: {exc}")


def _sleep(seconds: float, stop: Stop) -> None:
    """Stop-aware sleep: returns immediately once a stop is requested."""
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if stop.requested():
            return
        time.sleep(min(0.5, max(0.05, end - time.monotonic())))


# ---------------------------------------------------------------------------
# the loop
# ---------------------------------------------------------------------------


def _next_seed(frontier: deque[str], visited: set[str]) -> str | None:
    while frontier:
        cand = ip._normalize_username(str(frontier.popleft()))
        if not cand:
            continue
        low = cand.lower()
        if low in visited or low in ip._NON_PROFILE_SEGMENTS:
            continue
        return cand
    return None


def _flush(buffer: list[dict[str, Any]], stats: dict[str, Any]) -> None:
    """Store one batch (S3 bytes + Postgres rows) and report the verified count."""
    if not buffer:
        return
    batch_n = len(buffer)
    err = ip._flush_buffer(buffer, verify=True)
    ok = sum(1 for p in buffer if not p.get("store_error"))
    failed = [str(p.get("username")) for p in buffer if p.get("store_error")]
    stats["batches"] = int(stats.get("batches") or 0) + 1
    stats["profiles_stored"] = int(stats.get("profiles_stored") or 0) + ok
    if err:
        stats["store_errors"] = int(stats.get("store_errors") or 0) + 1
        _log(f"STORE ERROR (batch of {batch_n}, {ok} verified): {err}")
    else:
        _log(
            f"flushed {batch_n} profile(s) → S3 + Postgres, "
            "image objects and rows read back and verified"
        )
    if failed:
        _log(f"  NOT stored: {', '.join('@' + f for f in failed)}")
    buffer.clear()


def _checkpoint(
    state: dict[str, Any],
    visited: set[str],
    frontier: deque[str],
    seeds: list[str],
    stats: dict[str, Any],
    current: str | None,
) -> None:
    state.update(
        {
            "owner": "instagram_harvest_runner",
            "pid": os.getpid(),
            "updated_at": _now_iso(),
            "current": current,
            "seeds": seeds,
            "visited": sorted(visited),
            "frontier": list(frontier),
            "stats": stats,
        }
    )
    _save_state(state)


def run(args: argparse.Namespace) -> int:
    stop = Stop(_stop_path())
    stop.install()

    lock_fh = _acquire_lock()
    if lock_fh is None:
        _log(f"another runner already holds {_lock_path()} — refusing to start a second one")
        return 3

    _pid_path().write_text(str(os.getpid()))

    state = _load_state()
    visited: set[str] = {str(u).lower() for u in (state.get("visited") or []) if u}
    frontier: deque[str] = deque(state.get("frontier") or [])
    seeds: list[str] = [str(s) for s in (state.get("seeds") or []) if s]
    if args.start_username:
        seed = ip._normalize_username(args.start_username)
        if seed:
            seeds = [seed] + [s for s in seeds if s.lower() != seed.lower()]
            frontier.appendleft(seed)
    if not seeds:
        _log("no seed username — pass --start-username <handle> (first launch only)")
        return 2
    if not frontier:
        frontier.extend(seeds)

    stats: dict[str, Any] = dict(state.get("stats") or {})
    for key in (
        "profiles_extracted",
        "profiles_stored",
        "batches",
        "store_errors",
        "extract_errors",
        "loop_errors",
        "session_problems",
        "unparsed_counts",
    ):
        stats[key] = int(stats.get(key) or 0)
    stats.setdefault("first_started_at", stats.get("started_at") or _now_iso())
    stats["started_at"] = _now_iso()
    stats["runs"] = int(stats.get("runs") or 0) + 1

    pace = max(0.0, float(args.pacing_seconds))
    batch = ip._batch_size(args.batch_size)
    max_frontier = max(50, int(args.max_frontier))

    # Claim our own tab BEFORE the first action, and say so in the log.
    claimed, claim_err = ip._claim_own_tab(force=True)
    if claim_err:
        _log(f"WARNING: could not claim an Instagram tab yet: {claim_err}")
    else:
        _log(f"own tab claimed: {claimed}")

    _log(
        f"runner start pid={os.getpid()} state_dir={_state_dir()} log={args.log_file} "
        f"seeds={seeds[:5]} pacing={pace}s batch={batch} "
        f"max_profiles={args.max_profiles or 'unlimited'} "
        f"resuming_from_visited={len(visited)}"
    )

    buffer: list[dict[str, Any]] = []
    extracted_run = 0
    current: str | None = None
    hop_kind = "start"
    backoff = _RATE_LIMIT_MIN_BACKOFF_S
    consecutive_errors = 0

    while not stop.requested():
        try:
            if args.max_profiles and extracted_run >= args.max_profiles:
                _log(f"--max-profiles={args.max_profiles} reached (ops override) — stopping")
                break

            current = _next_seed(frontier, visited)
            if current is None:
                frontier.extend(seeds)
                _log("frontier exhausted — re-seeding from the original seed list")
                current = _next_seed(frontier, visited)
                if current is None:
                    _log("nothing left to walk (every seed already visited) — idling 5 min")
                    _checkpoint(state, visited, frontier, seeds, stats, None)
                    _sleep(300, stop)
                    continue

            visited.add(current.lower())
            result = ip._extract_one(
                current,
                hd_image=True,
                store=False,
                keep_image_data=True,
                skip_session_check=True,
            )

            if result.get("error"):
                err = str(result.get("error"))
                message = str(result.get("message") or "")
                stats["extract_errors"] += 1
                consecutive_errors += 1

                if err in ("login_wall", "no_session"):
                    stats["session_problems"] += 1
                    _log(f"@{current}: SESSION PROBLEM ({err}) {message}")
                    again, cerr = ip._claim_own_tab(force=True)
                    _log(f"re-claimed our tab: {again or cerr}")
                    for line in ip._session_status().splitlines():
                        _log("  session check: " + line)
                    _checkpoint(state, visited, frontier, seeds, stats, current)
                    _sleep(float(args.session_backoff), stop)
                    continue

                if err == "rate_limited":
                    backoff = min(_RATE_LIMIT_MAX_BACKOFF_S, backoff * 2)
                    _log(f"@{current}: rate limited — backing off {backoff:.0f}s")
                    _checkpoint(state, visited, frontier, seeds, stats, current)
                    _sleep(backoff, stop)
                    continue

                _log(f"@{current}: skipped ({err}) {message[:200]}")
                _checkpoint(state, visited, frontier, seeds, stats, current)
                _sleep(5, stop)
                continue

            # ---- success -------------------------------------------------
            consecutive_errors = 0
            backoff = _RATE_LIMIT_MIN_BACKOFF_S
            stats["profiles_extracted"] += 1
            extracted_run += 1
            if (
                result.get("followers_count") is None
                and result.get("following_count") is None
                and result.get("posts_count") is None
            ):
                # Wanted anyway: celebrity / odd accounts are never skipped.
                stats["unparsed_counts"] += 1
            stats["last_profile"] = {
                "username": result.get("username"),
                "at": _now_iso(),
                "hop": hop_kind,
                "followers_count": result.get("followers_count"),
                "posts_count": result.get("posts_count"),
                "image_resolution": result.get("image_resolution"),
                "image_bytes": result.get("image_bytes"),
                "s3_key": result.get("s3_key"),
            }
            _log(
                f"#{stats['profiles_extracted']} @{result.get('username')} hop={hop_kind} "
                f"followers={result.get('followers_count')} "
                f"following={result.get('following_count')} "
                f"posts={result.get('posts_count')} private={result.get('is_private')} "
                f"image={result.get('image_resolution')} "
                f"{result.get('image_bytes')}B key={result.get('s3_key')}"
            )

            buffer.append(result)
            if len(buffer) >= batch:
                _flush(buffer, stats)

            for suggestion in result.get("_suggestions") or []:
                cand = ip._normalize_username(str(suggestion))
                if (
                    cand
                    and cand.lower() not in visited
                    and cand.lower() not in ip._NON_PROFILE_SEGMENTS
                ):
                    frontier.append(cand)

            nxt, hop_kind_next, skip_reason = ip._pick_next_hop(current, result, visited)
            if nxt:
                frontier.appendleft(nxt)
                hop_kind = hop_kind_next
                _log(f"hop → @{nxt} via {hop_kind_next}")
            else:
                hop_kind = "frontier"
                _log(
                    f"dead end at @{current} ({hop_kind_next}"
                    + (f": {skip_reason}" if skip_reason else "")
                    + ") — continuing from the frontier"
                )

            while len(frontier) > max_frontier:
                frontier.pop()

            _checkpoint(state, visited, frontier, seeds, stats, current)
            _sleep(pace, stop)

        except Exception as exc:  # never let one step kill the run
            stats["loop_errors"] += 1
            consecutive_errors += 1
            _log(f"loop error: {type(exc).__name__}: {exc}")
            _log(traceback.format_exc(limit=4).strip())
            if consecutive_errors and consecutive_errors % 5 == 0:
                _log(
                    f"{consecutive_errors} consecutive failures — the automation "
                    "browser may be down; check browser_connect / the Chrome window"
                )
            _sleep(15, stop)

    # ---- clean stop: flush what is buffered, checkpoint, say so ---------
    _flush(buffer, stats)
    stats["stopped_at"] = _now_iso()
    _checkpoint(state, visited, frontier, seeds, stats, current)
    _log(
        f"stopped cleanly ({stop.reason or 'requested'}) — "
        f"extracted={stats['profiles_extracted']} stored={stats['profiles_stored']} "
        f"batches={stats['batches']} store_errors={stats['store_errors']} "
        f"extract_errors={stats['extract_errors']} visited={len(visited)} "
        f"frontier={len(frontier)}"
    )
    try:
        _pid_path().unlink()
    except OSError:
        pass
    return 0


# ---------------------------------------------------------------------------
# detached launch
# ---------------------------------------------------------------------------


def detach(argv: list[str]) -> int:
    """Re-exec this runner as a truly detached session leader.

    macOS has no ``setsid`` binary, so the detachment is done here with
    ``start_new_session=True``: the child gets its own session and process
    group, its stdio goes to the log file, and it is reparented to launchd when
    this short-lived parent exits — so it survives the shell, the task and the
    terminal that launched it.
    """
    log_path = Path(_log_path())
    log_path.parent.mkdir(parents=True, exist_ok=True)
    child_argv = [
        sys.executable,
        "-u",
        "-m",
        "orchestrator.tools.instagram_harvest_runner",
    ] + [a for a in argv if a != "--detach"]
    try:
        with open(log_path, "a", buffering=1) as logf:
            proc = subprocess.Popen(
                child_argv,
                cwd=str(ROOT),
                stdin=subprocess.DEVNULL,
                stdout=logf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=os.environ.copy(),
                close_fds=True,
            )
    except OSError as exc:
        print(f"error: could not detach: {type(exc).__name__}: {exc}")
        return 1
    try:
        _pid_path().write_text(str(proc.pid))
    except OSError:
        pass
    print(f"detached runner pid={proc.pid} log={log_path}")
    # Give it a moment to prove it stayed up (bad env, no seed, lock held …).
    time.sleep(4)
    if _pid_alive(proc.pid):
        print("runner is alive and walking")
        return 0
    print(f"error: detached runner exited immediately — tail of {log_path}:")
    try:
        for line in log_path.read_text(errors="replace").splitlines()[-15:]:
            print("  " + line)
    except OSError:
        pass
    return 1


# ---------------------------------------------------------------------------
# status / stop
# ---------------------------------------------------------------------------


def status() -> int:
    pid = _read_pid()
    alive = _pid_alive(pid)
    state = _load_state()
    stats = state.get("stats") or {}
    lines = [
        f"state_dir: {_state_dir()}",
        f"pid: {pid if pid else '(none)'} — {'RUNNING' if alive else 'NOT RUNNING'}",
        f"single_instance_lock: {'HELD' if _lock_held() else 'free'} ({_lock_path()})",
        f"stop_file: {'PRESENT (stop requested)' if _stop_path().exists() else 'absent'}",
        f"log: {_log_path()}",
        f"visited: {len(state.get('visited') or [])}   frontier: {len(state.get('frontier') or [])}",
        f"current: {state.get('current')}   last checkpoint: {state.get('updated_at')}",
        f"profiles_extracted: {stats.get('profiles_extracted', 0)}   "
        f"profiles_stored(verified): {stats.get('profiles_stored', 0)}",
        f"batches: {stats.get('batches', 0)}   store_errors: {stats.get('store_errors', 0)}   "
        f"extract_errors: {stats.get('extract_errors', 0)}   "
        f"loop_errors: {stats.get('loop_errors', 0)}   "
        f"session_problems: {stats.get('session_problems', 0)}",
        f"accounts with unparsed counts (harvested anyway): {stats.get('unparsed_counts', 0)}",
        f"started_at: {stats.get('started_at')}   last_profile: {stats.get('last_profile')}",
    ]
    print("\n".join(lines))
    return 0


def stop_runner(wait_seconds: float = 60.0) -> int:
    path = _stop_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"stop requested at {_now_iso()}\n")
    print(f"stop file written: {path}")

    pid = _read_pid()
    if not _pid_alive(pid):
        print("no live runner (no pidfile, or a stale one) — nothing to signal.")
        try:
            _pid_path().unlink()
        except OSError:
            pass
        return 0

    assert pid is not None
    print(f"waiting up to {wait_seconds:.0f}s for pid {pid} to finish its in-flight profile and flush…")
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            print(f"stopped cleanly (pid {pid} exited; buffered profiles flushed).")
            return 0
        time.sleep(0.5)

    print(f"still running — sending SIGTERM to {pid}")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print("gone.")
        return 0
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            print("stopped after SIGTERM.")
            return 0
        time.sleep(0.5)

    print(f"still running — sending SIGKILL to {pid}")
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        _pid_path().unlink()
    except OSError:
        pass
    print("force-killed (state on disk is intact; a restart resumes from it).")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="instagram_harvest_runner",
        description=(
            "Detached, unbounded Instagram profile harvest runner: real browser, "
            "batched S3 + Postgres writes, own tab, stop-file/pidfile controlled."
        ),
    )
    parser.add_argument("--start-username", "-s", default="", help="Seed handle (first launch)")
    parser.add_argument("--pacing-seconds", type=float, default=DEFAULT_PACING_S)
    parser.add_argument(
        "--batch-size",
        type=int,
        default=0,
        help="Profiles per S3+Postgres flush (0 = env/default)",
    )
    parser.add_argument(
        "--max-profiles",
        type=int,
        default=0,
        help="Ops/self-test override: stop after N profiles this run (0 = unlimited)",
    )
    parser.add_argument("--max-frontier", type=int, default=DEFAULT_MAX_FRONTIER)
    parser.add_argument(
        "--session-backoff",
        type=float,
        default=DEFAULT_SESSION_BACKOFF_S,
        help="Seconds to pause when Instagram looks signed-out / login-walled",
    )
    parser.add_argument("--state-dir", default="", help=f"Override ${STATE_DIR_ENV}")
    parser.add_argument("--log-file", default="", help="Where stdout is being logged (informational)")
    parser.add_argument(
        "--detach",
        action="store_true",
        help="Re-exec in a new session (fully detached) and return immediately",
    )
    parser.add_argument("--status", action="store_true", help="Show runner + harvest state")
    parser.add_argument("--stop", action="store_true", help="Stop the runner cleanly via its pidfile")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.state_dir:
        os.environ[STATE_DIR_ENV] = args.state_dir
    if not args.log_file:
        args.log_file = str(_log_path())

    if args.status:
        return status()
    if args.stop:
        return stop_runner()
    if args.detach:
        return detach(argv if argv is not None else sys.argv[1:])
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
