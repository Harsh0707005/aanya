"""Leftover processes from background work are cleaned up (proc_guard).

Uses real child processes: a `python -c sleep` started through `sh -c '… &'`
is orphaned the moment the shell exits, exactly like a `nohup … &` a coding
agent leaves behind.
"""

import os
import subprocess
import sys
import time

import pytest

from orchestrator import proc_guard


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(proc_guard, "LEDGER", tmp_path / "ledger.json")
    monkeypatch.setattr(proc_guard, "_ledger", {})
    monkeypatch.setattr(proc_guard, "_loaded", True)
    monkeypatch.setattr(proc_guard, "_ensure_started", lambda: None)
    monkeypatch.setattr(proc_guard, "end_run", _end_without_timer)
    proc_guard.install()
    yield


def _end_without_timer(rid, token=None):
    if token is not None:
        proc_guard._run.reset(token)
    with proc_guard._lock:
        proc_guard._active.pop(rid, None)


def _orphan(marker: str) -> int:
    """Start an orphaned python sleeper; return its pid."""
    code = f"import time; time.sleep(60)  # {marker}"
    subprocess.run(["sh", "-c", f'"{sys.executable}" -c "{code}" >/dev/null 2>&1 &'], check=True)
    deadline = time.time() + 5
    while time.time() < deadline:
        out = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout.split()
        if out:
            return int(out[0])
        time.sleep(0.1)
    raise AssertionError("sleeper did not start")


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _cleanup(pid):
    try:
        os.kill(pid, 9)
    except Exception:
        pass


def test_leftover_of_a_finished_task_is_stopped():
    rid, token = proc_guard.begin_run("task:t9:build")
    with proc_guard.tool_scope():
        pid = _orphan("pg-finished-1")
    try:
        assert proc_guard.scan() == []          # task still running: left alone
        assert _alive(pid)
        proc_guard.end_run(rid, token)
        stopped = proc_guard.scan()
        assert [s["pid"] for s in stopped] == [pid]
        time.sleep(0.3)
        assert not _alive(pid)
    finally:
        _cleanup(pid)


def test_untracked_kept_and_service_processes_are_left_alone():
    rid, token = proc_guard.begin_run("task:t9:serve")
    pid_untracked = _orphan("pg-untracked-1")           # not in a tool call
    with proc_guard.tool_scope():
        pid_kept = _orphan("pg-kept-1")
        with proc_guard.service():
            pid_service = _orphan("pg-service-1")
    try:
        proc_guard.scan()
        assert proc_guard.keep(pid_kept)
        proc_guard.end_run(rid, token)
        assert proc_guard.scan() == []
        assert _alive(pid_untracked) and _alive(pid_kept) and _alive(pid_service)
    finally:
        for p in (pid_untracked, pid_kept, pid_service):
            _cleanup(p)


def test_leftover_from_a_dead_aanya_process_is_stopped():
    """After a restart the old process is gone; what it left is cleaned up."""
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    env = {**os.environ, "AANYA_RUN": "oldrun", "AANYA_OWNER": str(dead.pid)}
    code = "import time; time.sleep(60)  # pg-dead-owner-1"
    subprocess.run(["sh", "-c", f'"{sys.executable}" -c "{code}" >/dev/null 2>&1 &'], env=env, check=True)
    time.sleep(0.5)
    pid = int(subprocess.run(["pgrep", "-f", "pg-dead-owner-1"], capture_output=True, text=True).stdout.split()[0])
    try:
        stopped = proc_guard.scan()
        assert pid in [s["pid"] for s in stopped]
    finally:
        _cleanup(pid)


def test_chat_turn_spawns_are_not_tagged():
    """No run (the chat turn itself): Popen gets no tag even inside a tool call."""
    with proc_guard.tool_scope():
        out = subprocess.run([sys.executable, "-c", "import os; print(os.environ.get('AANYA_RUN', ''))"],
                             capture_output=True, text=True).stdout.strip()
    assert out == ""


def test_own_detached_helper_is_not_tagged():
    assert proc_guard._own_detached_helper(([sys.executable, "-m", "orchestrator.watchers.daemon"],),
                                           {"start_new_session": True})
    assert not proc_guard._own_detached_helper((["sh", "-c", "x"],), {"start_new_session": True})


def test_apps_are_never_stopped():
    assert proc_guard._is_app("/Applications/Slack.app/Contents/MacOS/Slack")
    assert proc_guard._is_app("/Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Helper")
    assert not proc_guard._is_app("/usr/local/bin/node server.js")


def test_interpreters_in_bundles_are_not_apps():
    assert not proc_guard._is_app(sys.executable + " -c pass")
    assert not proc_guard._is_app("/x/node_modules/electron/dist/Electron.app/Contents/MacOS/Electron .")
