"""Unit tests for idle-gated auto-deploy (no DB, network, or git)."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from orchestrator.autodeploy import DeployQueue, verify_signature


def _sig(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return "sha256=" + digest


def test_verify_signature_correct():
    body = b'{"ref":"refs/heads/main"}'
    secret = "s3cret"
    assert verify_signature(body, _sig(body, secret), secret) is True


def test_verify_signature_wrong_hex():
    body = b'{"ref":"refs/heads/main"}'
    assert verify_signature(body, "sha256=" + ("ab" * 32), "s3cret") is False


def test_verify_signature_missing_header():
    assert verify_signature(b"{}", "", "s3cret") is False


def test_verify_signature_wrong_scheme():
    body = b"{}"
    secret = "s3cret"
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert verify_signature(body, "sha1=" + digest, secret) is False


def test_verify_signature_empty_secret():
    body = b"{}"
    assert verify_signature(body, _sig(body, "x"), "") is False


def test_verify_signature_empty_body():
    body = b""
    secret = "s3cret"
    assert verify_signature(body, _sig(body, secret), secret) is True


def _queue(tmp_path: Path, **kwargs) -> DeployQueue:
    defaults = dict(
        repo_dir=tmp_path / "repo",
        marker_path=tmp_path / "deploy-pending.json",
        log_path=tmp_path / "deploy.log",
        in_flight=lambda: 0,
        active_tasks=lambda: 0,
    )
    defaults.update(kwargs)
    return DeployQueue(**defaults)


def _main_push(**extra) -> dict:
    payload = {
        "ref": "refs/heads/main",
        "after": "abc123",
        "deleted": False,
    }
    payload.update(extra)
    return payload


def test_on_push_ignores_bad_payloads(tmp_path, monkeypatch):
    q = _queue(tmp_path)
    launches: list[int] = []
    monkeypatch.setattr(q, "_launch_deploy", lambda: launches.append(1))

    assert q.on_push({}) == "ignored"
    assert q.on_push({"ref": "refs/heads/other"}) == "ignored"
    assert q.on_push(_main_push(deleted=True)) == "ignored"
    assert not q._marker_path.exists()
    assert launches == []


def test_on_push_busy_queues(tmp_path, monkeypatch):
    q = _queue(tmp_path, in_flight=lambda: 1)
    launches: list[int] = []
    monkeypatch.setattr(q, "_launch_deploy", lambda: launches.append(1))

    assert q.on_push(_main_push()) == "queued"
    assert q._marker_path.is_file()
    assert launches == []


def test_on_push_idle_deploys(tmp_path, monkeypatch):
    q = _queue(tmp_path)
    launches: list[int] = []

    def fake_launch() -> None:
        launches.append(1)
        q._deploy_running = True

    monkeypatch.setattr(q, "_launch_deploy", fake_launch)

    assert q.on_push(_main_push()) == "deploying"
    assert q._marker_path.is_file()
    assert launches == [1]


def test_coalescing_then_startup_recovery(tmp_path, monkeypatch):
    busy = {"n": 1}
    q = _queue(tmp_path, in_flight=lambda: busy["n"])
    launches: list[int] = []

    def fake_launch() -> None:
        launches.append(1)
        q._deploy_running = True

    monkeypatch.setattr(q, "_launch_deploy", fake_launch)

    assert q.on_push(_main_push(after="one")) == "queued"
    assert q.on_push(_main_push(after="two")) == "queued"
    assert q._marker_path.is_file()
    assert launches == []

    busy["n"] = 0
    assert q.startup_recovery() == "deploying"
    assert launches == [1]


def test_marker_persists_across_restart(tmp_path, monkeypatch):
    q1 = _queue(tmp_path, in_flight=lambda: 1)
    monkeypatch.setattr(q1, "_launch_deploy", lambda: None)
    assert q1.on_push(_main_push()) == "queued"
    assert q1._marker_path.is_file()

    q2 = _queue(tmp_path)  # new instance, same marker path, now idle
    launches: list[int] = []

    def fake_launch() -> None:
        launches.append(1)
        q2._deploy_running = True

    monkeypatch.setattr(q2, "_launch_deploy", fake_launch)
    assert q2.startup_recovery() == "deploying"
    assert launches == [1]


def test_startup_recovery_no_marker(tmp_path, monkeypatch):
    q = _queue(tmp_path)
    launches: list[int] = []
    monkeypatch.setattr(q, "_launch_deploy", lambda: launches.append(1))
    assert q.startup_recovery() == "none"
    assert launches == []


def test_deploy_script_content(tmp_path):
    q = _queue(tmp_path, home_dir="/home/aanya")
    script = q._deploy_script()
    assert "git -C" in script
    assert "pull --ff-only" in script
    # the regenerated metrics file is dropped before the pull, never after
    assert script.index("checkout -- website/data/metrics.json") < script.index("pull --ff-only")
    assert str(q._marker_path) in script
    assert "rm -f" in script
    assert "secret" not in script.lower()
    # The public website must rebuild after pull (its out/ isn't in git).
    assert "npm ci" in script and "npm run build" in script
    assert 'cd "$REPO/website"' in script
    # The web app is gone; nothing should try to build it.
    assert 'cd "$REPO/web"' not in script
    # Python deps must be re-synced after pull, or a commit that adds/changes
    # a dependency leaves the service crash-looping with no recovery.
    assert '"$REPO/.venv/bin/pip" install -e "$REPO" -q' in script
    assert "syncing python deps" in script
    assert "deps synced" in script
    assert "dep sync failed" in script
    # Guards on the venv actually existing, mirroring the website-build guard.
    assert '[ -x "$REPO/.venv/bin/pip" ]' in script
    assert "skipping dep sync" in script
    # A dep-sync failure must fail the round (leave the marker, exit nonzero)
    # rather than silently reporting a successful deploy.
    dep_sync_idx = script.index("syncing python deps")
    dep_fail_idx = script.index("dep sync failed")
    assert dep_fail_idx > dep_sync_idx
    dep_fail_block = script[dep_fail_idx : dep_fail_idx + 420]
    assert "exit 1" in dep_fail_block
    # Import sanity check catches a dep sync that "succeeded" but still left
    # the code unimportable (e.g. a transitive install failure).
    assert "import orchestrator.server" in script
    assert "python import check failed" in script
    import_check_idx = script.index("import orchestrator.server")
    import_fail_idx = script.index("python import check failed")
    assert import_fail_idx > import_check_idx
    import_fail_block = script[import_fail_idx : import_fail_idx + 800]
    assert "exit 1" in import_fail_block


def test_deploy_script_dep_sync_runs_before_website_build(tmp_path):
    q = _queue(tmp_path)
    script = q._deploy_script()
    # Dep sync must come immediately after a successful pull and BEFORE the
    # website build — the app being importable must never wait on, or be
    # skipped by, a static-site build (a missing dep after a pull is the exact
    # production outage the dep sync was added to prevent).
    pull_idx = script.index("pull --ff-only")
    dep_sync_idx = script.index("syncing python deps")
    web_build_idx = script.index("building website/")
    marker_cleared_idx = script.index('rm -f "$MARKER"')
    assert pull_idx < dep_sync_idx < web_build_idx < marker_cleared_idx


def test_deploy_script_lock_taken_before_round_loop(tmp_path):
    q = _queue(tmp_path)
    script = q._deploy_script()
    # The lock must be acquired once, up front, after the "nothing to
    # deploy" short-circuit but before any round (pull/dep-sync/website-build)
    # work — never per-round, and never before checking there's even
    # something pending.
    no_marker_idx = script.index("no marker; nothing to deploy")
    exec_fd_idx = script.index('exec 9>"$LOCK"')
    flock_idx = script.index("flock -n 9")
    round_loop_idx = script.index('round=0')
    pull_idx = script.index("pull --ff-only")
    assert no_marker_idx < exec_fd_idx < flock_idx < round_loop_idx < pull_idx


def test_deploy_script_lock_held_skips_without_touching_marker(tmp_path):
    q = _queue(tmp_path)
    script = q._deploy_script()
    lock_held_idx = script.index("another deploy round is running")
    flock_idx = script.index("flock -n 9")
    assert flock_idx < lock_held_idx
    # On losing the race it must exit 0 (so the caller doesn't treat it as a
    # hard failure) without ever removing the marker.
    skip_block = script[lock_held_idx : lock_held_idx + 120]
    assert "exit 0" in skip_block
    assert 'rm -f "$MARKER"' not in skip_block


def test_deploy_script_lock_path_next_to_marker(tmp_path):
    q = _queue(tmp_path)
    script = q._deploy_script()
    expected_lock = str(q._marker_path.parent / "deploy.lock")
    assert expected_lock in script
    assert f"LOCK={expected_lock!r}" in script


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock not installed on this host")
def test_deploy_script_actually_skips_when_lock_held(tmp_path):
    """Functional check: a concurrent lock holder makes the script bail out
    immediately, logging the reason and leaving the marker untouched, rather
    than racing a second round against the one already running."""
    q = _queue(tmp_path)
    q._write_marker({"ref": "refs/heads/main", "after": "x", "queued_at": 1.0, "pushed_at": 1.0})
    script_path = tmp_path / "deploy-once.sh"
    script_path.write_text(q._deploy_script())

    lock_path = q._marker_path.parent / "deploy.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = subprocess.run(
            ["bash", str(script_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )

    assert proc.returncode == 0, proc.stderr
    assert q._marker_path.is_file()
    log_text = q._log_path.read_text()
    assert "another deploy round is running" in log_text
    assert "pull round" not in log_text


def test_deploy_script_bash_syntax_valid(tmp_path):
    q = _queue(tmp_path)
    script = q._deploy_script()
    proc = subprocess.run(
        ["bash", "-n", "-c", script],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_launch_deploy_writes_script_and_popen(tmp_path, monkeypatch):
    q = _queue(tmp_path)
    captured: dict = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs

        class _Proc:
            pass

        return _Proc()

    monkeypatch.setattr("orchestrator.autodeploy.subprocess.Popen", fake_popen)
    # Avoid starting a real watchdog that sleeps for minutes.
    monkeypatch.setattr(
        "orchestrator.autodeploy.threading.Thread",
        lambda *a, **k: type("T", (), {"start": lambda self: None})(),
    )

    q._write_marker({"ref": "refs/heads/main", "after": "x", "queued_at": 1.0, "pushed_at": 1.0})
    with q._lock:
        q._launch_deploy()

    script_path = q._marker_path.parent / "deploy-once.sh"
    assert script_path.is_file()
    assert captured["cmd"] == ["bash", str(script_path)]
    assert captured["kwargs"].get("start_new_session") is True
    assert captured["kwargs"].get("stdin") is subprocess.DEVNULL
    assert captured["kwargs"].get("stdout") is subprocess.DEVNULL
    assert captured["kwargs"].get("stderr") is subprocess.DEVNULL
    assert q._deploy_running is True


def test_watcher_deploys_when_idle_after_queued(tmp_path, monkeypatch):
    busy = {"n": 1}
    q = _queue(tmp_path, in_flight=lambda: busy["n"])
    launches: list[int] = []

    def fake_launch() -> None:
        launches.append(1)
        q._deploy_running = True

    monkeypatch.setattr(q, "_launch_deploy", fake_launch)

    assert q.on_push(_main_push()) == "queued"
    assert launches == []

    busy["n"] = 0
    q._watcher_tick()
    assert launches == [1]
    assert q._marker_path.is_file()


def test_watcher_noop_when_busy(tmp_path, monkeypatch):
    q = _queue(tmp_path, in_flight=lambda: 1)
    launches: list[int] = []
    monkeypatch.setattr(q, "_launch_deploy", lambda: launches.append(1))

    q._write_marker({"ref": "refs/heads/main", "after": "x", "queued_at": 1.0, "pushed_at": 1.0})
    q._watcher_tick()
    assert launches == []


def test_watcher_noop_when_no_marker(tmp_path, monkeypatch):
    q = _queue(tmp_path)
    launches: list[int] = []
    monkeypatch.setattr(q, "_launch_deploy", lambda: launches.append(1))

    assert not q._marker_path.is_file()
    q._watcher_tick()
    assert launches == []


def test_start_watcher_idempotent(tmp_path):
    q = _queue(tmp_path)
    q.start_watcher(interval=60.0)
    q.start_watcher(interval=60.0)
    watchers = [t for t in threading.enumerate() if t.name == "autodeploy-watcher"]
    assert len(watchers) == 1
    q.stop_watcher()


# --- production: a busy shared server must not starve deploys forever -------

def _busy_queue(tmp_path, monkeypatch, queued_age):
    import json
    import time as _t

    from orchestrator.autodeploy import DeployQueue

    marker = tmp_path / "pending.json"
    marker.write_text(json.dumps({"queued_at": _t.time() - queued_age}))
    q = DeployQueue(repo_dir=tmp_path, marker_path=marker, log_path=tmp_path / "d.log",
                    in_flight=lambda: 3, active_tasks=lambda: 5)
    return q


def test_dev_never_deploys_while_busy_however_long_it_waits(tmp_path, monkeypatch):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    assert _busy_queue(tmp_path, monkeypatch, queued_age=10_000).may_deploy() is False


def test_production_defers_then_deploys_after_the_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setenv("AANYA_DEPLOY_MAX_DEFER_S", "600")
    assert _busy_queue(tmp_path, monkeypatch, queued_age=30).may_deploy() is False
    assert _busy_queue(tmp_path, monkeypatch, queued_age=700).may_deploy() is True


def test_production_cap_zero_means_pure_idle_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setenv("AANYA_DEPLOY_MAX_DEFER_S", "0")
    assert _busy_queue(tmp_path, monkeypatch, queued_age=99_999).may_deploy() is False


def test_deploy_script_rebuilds_the_public_website(tmp_path):
    import subprocess
    q = _queue(tmp_path, home_dir="/home/aanya")
    script = q._deploy_script()
    assert subprocess.run(["bash", "-n"], input=script, text=True).returncode == 0
    assert '(cd "$REPO/website" && npm ci && npm run build)' in script
    # A failed website build restores the old site and does not fail the round.
    block = script[script.index("building website/"):script.index("skipping website build")]
    assert "out.prev" in block and "exit 1" not in block
    assert script.index("import orchestrator.server") < script.index("building website/")


def test_code_that_cannot_start_is_rolled_back(tmp_path):
    """A pushed commit that breaks startup leaves the running version on disk."""
    import os
    import shutil
    import subprocess

    import pytest

    if not shutil.which("flock"):
        pytest.skip("needs flock")
    git = lambda cwd, *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
    origin, repo = tmp_path / "origin", tmp_path / "repo"
    (origin / "orchestrator").mkdir(parents=True)
    git(origin, "init", "-q", "-b", "main")
    (origin / "orchestrator" / "__init__.py").write_text("")
    (origin / "orchestrator" / "server.py").write_text("ok = 1\n")
    git(origin, "add", "-A"); git(origin, "commit", "-qm", "good")
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    good = git(repo, "rev-parse", "HEAD")
    (origin / "orchestrator" / "server.py").write_text("re.compile('x')\n")
    git(origin, "commit", "-qam", "broken")
    for name, body in (("pip", "#!/bin/sh\nexit 0\n"), ("python", '#!/bin/sh\nexec python3 "$@"\n'), ("timeout", '#!/bin/sh\nshift; exec "$@"\n')):
        f = repo / ".venv" / "bin" / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body); f.chmod(0o755)
    marker = tmp_path / "state" / "pending"
    marker.parent.mkdir(); marker.write_text("x")
    from orchestrator.autodeploy import DeployQueue

    q = DeployQueue(repo_dir=repo, marker_path=marker, log_path=tmp_path / "state" / "log")
    script = tmp_path / "d.sh"; script.write_text(q._deploy_script())
    done = subprocess.run(["bash", str(script)], capture_output=True, text=True, env={**os.environ, "HOME": str(tmp_path), "PATH": f"{repo}/.venv/bin:" + os.environ["PATH"]})
    assert done.returncode == 1
    assert git(repo, "rev-parse", "HEAD") == good and not marker.exists()
    assert "rolled back" in (tmp_path / "state" / "log").read_text()
