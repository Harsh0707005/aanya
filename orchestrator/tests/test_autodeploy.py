"""Unit tests for idle-gated auto-deploy (no DB, network, or git)."""

from __future__ import annotations

import hashlib
import hmac
import subprocess
import threading
from pathlib import Path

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
    assert str(q._marker_path) in script
    assert "rm -f" in script
    assert "secret" not in script.lower()
    # Next.js PWA must rebuild after pull so FastAPI's web/out mount stays fresh.
    assert "npm ci" in script and "npm run build" in script
    assert 'cd "$REPO/web"' in script
    # Python deps must be re-synced after pull, or a commit that adds/changes
    # a dependency leaves the service crash-looping with no recovery.
    assert '"$REPO/.venv/bin/pip" install -e "$REPO" -q' in script
    assert "syncing python deps" in script
    assert "deps synced" in script
    assert "dep sync failed" in script
    # Guards on the venv actually existing, mirroring the web-build guard.
    assert '[ -x "$REPO/.venv/bin/pip" ]' in script
    assert "skipping dep sync" in script
    # A dep-sync failure must fail the round (leave the marker, exit nonzero)
    # rather than silently reporting a successful deploy.
    dep_sync_idx = script.index("syncing python deps")
    dep_fail_idx = script.index("dep sync failed")
    assert dep_fail_idx > dep_sync_idx
    dep_fail_block = script[dep_fail_idx : dep_fail_idx + 100]
    assert "exit 1" in dep_fail_block
    # Import sanity check catches a dep sync that "succeeded" but still left
    # the code unimportable (e.g. a transitive install failure).
    assert "import orchestrator.server" in script
    assert "python import check failed" in script
    import_check_idx = script.index("import orchestrator.server")
    import_fail_idx = script.index("python import check failed")
    assert import_fail_idx > import_check_idx
    import_fail_block = script[import_fail_idx : import_fail_idx + 60]
    assert "exit 1" in import_fail_block


def test_deploy_script_dep_sync_runs_after_web_build(tmp_path):
    q = _queue(tmp_path)
    script = q._deploy_script()
    # Dep sync must come after the web build block (both after a successful
    # pull) and before the marker-cleared success path.
    web_build_idx = script.index("building web/")
    dep_sync_idx = script.index("syncing python deps")
    marker_cleared_idx = script.index('rm -f "$MARKER"')
    assert web_build_idx < dep_sync_idx < marker_cleared_idx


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
