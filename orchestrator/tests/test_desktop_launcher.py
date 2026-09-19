"""Hermetic checks for the ``aanya-desktop`` launcher's cleanup logic.

The end-to-end lifecycle (uvicorn + Electron, close the window, nothing
left) was verified live and is recorded in CLAUDE.md; these cover the parts
that can be exercised without a GUI: whole-process-group termination, the
stale-marker sweep, and the reuse-an-existing-server branch.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from orchestrator import desktop_launcher as dl


def test_terminate_kills_the_whole_process_group():
    # A shell that spawns a grandchild: killing only the shell would orphan it.
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"],
        start_new_session=True,
    )
    time.sleep(0.6)
    pgid = os.getpgid(proc.pid)
    dl._terminate(proc, "test")
    assert proc.poll() is not None
    # every member of the group is gone (killpg raises once the group is empty)
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("process group survived _terminate")


def test_terminate_is_a_noop_for_missing_or_finished_processes():
    dl._terminate(None, "none")
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait()
    dl._terminate(proc, "finished")  # must not raise


def test_sweep_markers_removes_dead_pid_markers_and_keeps_live_ones(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".aanya").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    dead = home / ".aanya" / "reload_busy.999999.json"   # no such pid
    live = home / ".aanya" / f"reload_busy.{os.getpid()}.json"
    other = home / ".aanya" / "reload_busy.json"        # legacy shared marker: untouched
    for f in (dead, live, other):
        f.write_text("{}")
    dl._sweep_markers()
    assert not dead.exists()
    assert live.exists()
    assert other.exists()


def test_reuses_an_existing_healthy_server_and_never_kills_it(monkeypatch):
    """When /health already answers, the launcher must not start uvicorn, and
    at exit must not terminate the server it did not start."""
    monkeypatch.setattr(dl, "_health", lambda port, timeout=1.5: {"status": "ok", "commit": "abc"})
    spawned: list[list[str]] = []
    terminated: list[str] = []

    class _FakeApp:
        pid = 12345
        returncode = 0

        def poll(self):
            return 0  # exits immediately

    monkeypatch.setattr(dl, "_spawn", lambda cmd, cwd, env: (spawned.append(cmd), _FakeApp())[1])
    monkeypatch.setattr(dl, "_electron_bin", lambda: Path("/fake/electron"))
    monkeypatch.setattr(dl, "_terminate", lambda proc, label: terminated.append((label, proc)))
    monkeypatch.setattr(dl, "_sweep_markers", lambda: None)
    rc = dl.main(["--port", "8010"])
    assert rc == 0
    assert spawned == [["/fake/electron", "."]]          # only the app was started, never uvicorn
    # the backend handle stays None (we did not start it), so nothing can kill it
    assert all(proc is None for label, proc in terminated if label == "backend")
    assert any(label == "desktop app" and proc is not None for label, proc in terminated)


def test_no_reuse_flag_refuses_an_occupied_port(monkeypatch):
    monkeypatch.setattr(dl, "_health", lambda port, timeout=1.5: {"status": "ok"})
    monkeypatch.setattr(dl, "_sweep_markers", lambda: None)
    assert dl.main(["--no-reuse"]) == 2
