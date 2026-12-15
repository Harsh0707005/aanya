"""Idle-gated auto-deploy: GitHub push webhook → pending marker → git pull.

When a push lands on the watched branch, we verify the HMAC signature at the
HTTP layer (see `server.py`) and then queue a deploy here. If the server is
busy, the marker stays pending and an idle watcher launches the deploy as
soon as the server becomes idle — no second push required. The pull itself
runs in a DETACHED subprocess so it survives the auto-reloader killing the
server the moment watched files change. A marker at `~/.aanya/` (outside the
watched tree) is the source of truth across restarts; an in-process flag only
prevents double-launch within one process lifetime.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path


def verify_signature(body: bytes, signature_header: str, secret: str) -> bool:
    """Constant-time HMAC-SHA256 check of a GitHub `X-Hub-Signature-256` header.

    GitHub sends `sha256=<hex>`. Returns False on missing secret/header, wrong
    scheme, or mismatch — never raises.
    """
    if not secret or not signature_header:
        return False
    if not signature_header.startswith("sha256="):
        return False
    digest = hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()
    expected = "sha256=" + digest
    return hmac.compare_digest(expected, signature_header)


class DeployQueue:
    """Queue a git pull when idle; coalesce pushes into one pending marker.

    A background idle watcher polls for a pending marker and launches the
    deploy as soon as the server becomes idle (no second push needed).
    """

    def __init__(
        self,
        *,
        repo_dir: str | Path,
        marker_path: str | Path | None = None,
        log_path: str | Path | None = None,
        in_flight: Callable[[], int] = lambda: 0,
        active_tasks: Callable[[], int] = lambda: 0,
        branch: str = "main",
        home_dir: str | None = None,
        max_pull_rounds: int = 3,
    ) -> None:
        self._repo_dir = Path(repo_dir)
        aanya_dir = Path.home() / ".aanya"
        self._marker_path = Path(marker_path) if marker_path else aanya_dir / "deploy-pending.json"
        self._log_path = Path(log_path) if log_path else aanya_dir / "deploy.log"
        self._in_flight = in_flight
        self._active_tasks = active_tasks
        self._branch = branch
        self._home_dir = home_dir if home_dir is not None else os.environ.get("HOME", "")
        self._max_pull_rounds = max_pull_rounds
        self._lock = threading.Lock()
        self._deploy_running = False
        self._watcher_started = False
        self._watcher_stop = threading.Event()

    def is_idle(self) -> bool:
        return self._in_flight() == 0 and self._active_tasks() == 0

    def _pending_age(self) -> float:
        """Seconds the pending deploy marker has been waiting (0 if none)."""
        try:
            import json as _json

            data = _json.loads(self._marker_path.read_text(encoding="utf-8"))
            return max(0.0, time.time() - float(data.get("queued_at") or time.time()))
        except Exception:
            return 0.0

    def may_deploy(self) -> bool:
        """Idle, or — on a shared PRODUCTION server only — the pending deploy
        has waited past AANYA_DEPLOY_MAX_DEFER_S (default 900).

        With one user, "wait until nothing is running" is fine. With many, the
        server is essentially never idle, so a pure idle gate would starve
        every deploy forever (security fixes included). After the cap the
        deploy goes ahead: in-flight streams reconnect, and background tasks
        are marked interrupted and can be resumed (see tasks/store orphan
        sweep and resume_task). Dev keeps the pure idle gate."""
        if self.is_idle():
            return True
        from . import deployment

        if not deployment.is_production():
            return False
        cap = deployment.env_int("AANYA_DEPLOY_MAX_DEFER_S", 900, 900)
        return cap > 0 and self._pending_age() >= cap

    def on_push(self, payload: dict) -> str:
        """Handle a GitHub push event. Never does git work synchronously.

        Returns ``ignored``, ``queued``, or ``deploying``.
        """
        if not isinstance(payload, dict):
            return "ignored"
        expected_ref = f"refs/heads/{self._branch}"
        if payload.get("ref") != expected_ref:
            return "ignored"
        if payload.get("deleted"):
            return "ignored"

        now = time.time()
        self._write_marker(
            {
                "ref": payload.get("ref", expected_ref),
                "after": payload.get("after", ""),
                "queued_at": now,
                "pushed_at": now,
            }
        )

        with self._lock:
            if self._deploy_running:
                return "queued"
            if not self.may_deploy():
                return "queued"
            self._launch_deploy()
            return "deploying"

    def startup_recovery(self) -> str:
        """Resume a pending deploy after a server restart (or skip if none)."""
        if not self._marker_path.is_file():
            return "none"
        with self._lock:
            if self._deploy_running:
                return "deploying"
            if not self.may_deploy():
                return "queued"
            self._launch_deploy()
            return "deploying"

    def start_watcher(self, interval: float = 3.0) -> None:
        """Start the idle watcher once (idempotent). Daemon thread."""
        if self._watcher_started:
            return
        self._watcher_started = True
        self._watcher_stop.clear()

        def _loop() -> None:
            while not self._watcher_stop.is_set():
                try:
                    self._watcher_tick()
                except Exception:
                    pass
                self._watcher_stop.wait(interval)

        threading.Thread(
            target=_loop,
            name="autodeploy-watcher",
            daemon=True,
        ).start()

    def stop_watcher(self) -> None:
        """Signal the idle watcher to exit (for tests)."""
        self._watcher_stop.set()
        for t in threading.enumerate():
            if t.name == "autodeploy-watcher" and t is not threading.current_thread():
                t.join(timeout=1.0)
                break

    def _watcher_tick(self) -> None:
        """If a marker is pending and the server is idle, launch the deploy."""
        self._lock.acquire()
        try:
            if (
                self._marker_path.is_file()
                and not self._deploy_running
                and self.may_deploy()
            ):
                self._launch_deploy()
        finally:
            self._lock.release()

    def _write_marker(self, data: dict) -> None:
        try:
            self._marker_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._marker_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, self._marker_path)
        except OSError:
            pass

    def _deploy_script(self) -> str:
        """Generate the bash script the detached subprocess will run."""
        marker = str(self._marker_path)
        log = str(self._log_path)
        repo = str(self._repo_dir)
        lock = str(self._marker_path.parent / "deploy.lock")
        rounds = int(self._max_pull_rounds)
        home_export = ""
        if self._home_dir:
            # Quote defensively — home_dir comes from env / constructor.
            home_export = f"export HOME={self._home_dir!r}\n"

        # The mtime probe uses python3 so we don't depend on GNU/BSD stat flags.
        return f"""#!/usr/bin/env bash
set -euo pipefail
{home_export}MARKER={marker!r}
LOG={log!r}
REPO={repo!r}
LOCK={lock!r}
MAX_ROUNDS={rounds}
mkdir -p "$(dirname "$LOG")"
mkdir -p "$(dirname "$LOCK")"
log() {{ printf '%s %s\\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$LOG"; }}
mtime_of() {{
  python3 -c "import os,sys; print(int(os.stat(sys.argv[1]).st_mtime))" "$1" 2>/dev/null || echo 0
}}
if [ ! -f "$MARKER" ]; then
  log "no marker; nothing to deploy"
  exit 0
fi
# Overlapping invocations (webhook, the idle watcher, and the marker-retry
# loop can all trigger a round) raced on the same node_modules and
# corrupted it — take an exclusive, non-blocking lock for the whole deploy.
# A round that loses the race leaves the marker untouched so a later trigger
# (idle tick / retry loop) picks it up instead of silently dropping it.
exec 9>"$LOCK"
set +e
flock -n 9
lock_rc=$?
set -e
if [ "$lock_rc" -ne 0 ]; then
  log "another deploy round is running; leaving marker for a later retry"
  exit 0
fi
round=0
while [ "$round" -lt "$MAX_ROUNDS" ]; do
  round=$((round + 1))
  if [ ! -f "$MARKER" ]; then
    log "no marker; nothing to deploy"
    exit 0
  fi
  before="$(mtime_of "$MARKER")"
  log "pull round $round/$MAX_ROUNDS (marker mtime=$before)"
  set +e
  # The website build regenerates this tracked file on every deploy; drop
  # that local copy so a commit that also touches it can't block the pull.
  git -C "$REPO" checkout -- website/data/metrics.json >> "$LOG" 2>&1
  running="$(git -C "$REPO" rev-parse HEAD 2>/dev/null)"
  git -C "$REPO" pull --ff-only >> "$LOG" 2>&1
  pull_rc=$?
  set -e
  if [ "$pull_rc" -ne 0 ]; then
    log "git pull failed (rc=$pull_rc); leaving marker in place"
    exit 1
  fi
  # A push that adds or changes a Python dependency (pyproject.toml) otherwise
  # leaves the running service crash-looping on ModuleNotFoundError with no
  # recovery until someone SSHes in and installs it by hand — mirrors the
  # dependency sync aanya-boot-update.sh already does on every boot. Runs
  # BEFORE the website build: the app being importable matters more than the
  # site being fresh, and a website-build failure must never skip it.
  if [ -x "$REPO/.venv/bin/pip" ]; then
    log "syncing python deps"
    set +e
    timeout 300 "$REPO/.venv/bin/pip" install -e "$REPO" -q >> "$LOG" 2>&1
    dep_rc=$?
    set -e
    if [ "$dep_rc" -ne 0 ]; then
      log "dep sync failed (rc=$dep_rc); leaving marker in place"
      # New code without its new packages may not start: keep the old code until a retry works.
      if [ -n "$running" ]; then git -C "$REPO" reset --hard "$running" >> "$LOG" 2>&1 || true; fi
      exit 1
    fi
    log "deps synced"
    # Confirm the newly-deployed code actually imports before calling this
    # round a success — a broken/missing dep here means the service would be
    # left crash-looping on restart even though the pull+sync "succeeded".
    set +e
    import_err="$(cd "$REPO" && "$REPO/.venv/bin/python" -c 'import orchestrator.server' 2>&1)"
    import_rc=$?
    set -e
    if [ "$import_rc" -ne 0 ]; then
      log "python import check failed: $import_err"
      # Code that cannot start must not stay on disk: the reloader would
      # restart into it, and the webhook that receives the fix lives in that
      # same server. Go back to the version that was running; the marker is
      # cleared because trying the same commit again cannot help (the next
      # push sets it again).
      if [ -n "$running" ] && git -C "$REPO" reset --hard "$running" >> "$LOG" 2>&1; then
        rm -f -- "$MARKER"
        log "rolled back to $running; waiting for a fixed push"
      fi
      exit 1
    fi
  else
    log "skipping dep sync ($REPO/.venv/bin/pip not found)"
  fi
  # Rebuild the public website's static export (website/out/, served by
  # Caddy). Its built files aren't in git, so without this a pull never
  # reaches the live site. A failure keeps the previous build in place and
  # does not fail the deploy: the old site still works.
  if [ -f "$REPO/website/package.json" ] && command -v npm >/dev/null 2>&1; then
    log "building website/ (npm ci && npm run build)"
    rm -rf "$REPO/website/out.prev"
    if [ -d "$REPO/website/out" ]; then cp -a "$REPO/website/out" "$REPO/website/out.prev"; fi
    set +e
    (cd "$REPO/website" && npm ci && npm run build) >> "$LOG" 2>&1
    site_rc=$?
    set -e
    if [ "$site_rc" -ne 0 ]; then
      log "website build failed (rc=$site_rc); keeping the previous site"
      if [ -d "$REPO/website/out.prev" ]; then
        rm -rf "$REPO/website/out"
        mv "$REPO/website/out.prev" "$REPO/website/out"
      fi
    else
      rm -rf "$REPO/website/out.prev"
      log "website build ok"
    fi
  else
    log "skipping website build (no website/package.json or npm missing)"
  fi
  after="$(mtime_of "$MARKER")"
  if [ "$before" = "$after" ]; then
    rm -f "$MARKER"
    log "deploy ok; marker cleared"
    exit 0
  fi
  log "marker changed mid-deploy ($before -> $after); looping"
done
log "exhausted $MAX_ROUNDS pull rounds; leaving marker for a later retry"
exit 0
"""

    def _launch_deploy(self) -> None:
        """Write deploy-once.sh and spawn it detached. Caller holds ``_lock``."""
        script_path = self._marker_path.parent / "deploy-once.sh"
        try:
            self._marker_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text(self._deploy_script())
            os.chmod(script_path, 0o700)
        except OSError as exc:
            print(f"[autodeploy] failed to write deploy script: {exc}", file=sys.stderr, flush=True)
            return

        try:
            subprocess.Popen(
                ["bash", str(script_path)],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            print(f"[autodeploy] failed to launch deploy: {exc}", file=sys.stderr, flush=True)
            return

        self._deploy_running = True
        try:
            from . import command_log

            command_log.info("deploy: git pull + restart")
        except Exception:
            pass
        threading.Thread(
            target=self._watch_marker_clear,
            name="autodeploy-watchdog",
            daemon=True,
        ).start()

    def _watch_marker_clear(self) -> None:
        """Clear ``_deploy_running`` once the marker is gone (or after ~4 min)."""
        deadline = time.monotonic() + 240.0
        while time.monotonic() < deadline:
            if not self._marker_path.is_file():
                break
            time.sleep(1.0)
        with self._lock:
            self._deploy_running = False
