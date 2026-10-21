"""Tests for the auto-reloader (watch rules, debounce, crash-loop, smoke spawn)."""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

import pytest

from orchestrator import reloader as R


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A mini repo tree with code, noise dirs, and a prompt file."""
    (tmp_path / "orchestrator").mkdir()
    (tmp_path / "orchestrator" / "core.py").write_text("x = 1\n")
    (tmp_path / "orchestrator" / "prompts").mkdir()
    (tmp_path / "orchestrator" / "prompts" / "system.md").write_text("# hi\n")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='t'\n")
    (tmp_path / ".env").write_text("MODEL_PROVIDER=deepseek\n")
    (tmp_path / "requirements.txt").write_text("pytest\n")
    # Noise that must be ignored:
    for name in (".git", "__pycache__", ".venv", "venv", "node_modules"):
        d = tmp_path / name
        d.mkdir()
        (d / "ignored.py").write_text("NO\n")
    (tmp_path / "orchestrator" / "__pycache__").mkdir()
    (tmp_path / "orchestrator" / "__pycache__" / "core.cpython.pyc").write_bytes(b"\0")
    return tmp_path


def test_should_watch_includes_code_config_prompts_and_env():
    assert R.should_watch_file(Path("foo.py"))
    assert R.should_watch_file(Path("pyproject.toml"))
    assert R.should_watch_file(Path("requirements.txt"))
    assert R.should_watch_file(Path("system.md"))
    assert R.should_watch_file(Path(".env"))
    assert R.should_watch_file(Path(".env.local"))
    assert R.should_watch_file(Path("config.yaml"))
    assert not R.should_watch_file(Path("photo.png"))
    assert not R.should_watch_file(Path("notes.docx"))


def test_should_watch_ignores_editor_junk_for_env_files():
    """Real incident: Vim's swap file for .env is named .env.swp, which
    starts with the same ".env." prefix used to catch real variants like
    .env.local — so it matched too, restarting the whole live session on
    nearly every keystroke while .env was just open, not saved."""
    assert not R.should_watch_file(Path(".env.swp"))
    assert not R.should_watch_file(Path(".env.swo"))
    assert not R.should_watch_file(Path(".env.swn"))
    assert not R.should_watch_file(Path(".env.tmp"))
    assert not R.should_watch_file(Path(".env.bak"))
    assert not R.should_watch_file(Path(".env~"))
    assert not R.should_watch_file(Path("#.env#"))
    # Legitimate variants must still be watched — this is what the ".env."
    # prefix rule exists for in the first place.
    assert R.should_watch_file(Path(".env"))
    assert R.should_watch_file(Path(".env.local"))
    assert R.should_watch_file(Path(".env.production"))
    assert R.should_watch_file(Path(".env.example"))


def test_editing_env_in_an_editor_does_not_trigger_a_restart(tree: Path):
    """End-to-end version of the same bug, through the real scan/diff path
    a running reloader actually uses — not just should_watch_file in
    isolation."""
    before = R.scan_mtimes(tree)
    (tree / ".env.swp").write_text("swap file junk\n")
    (tree / ".env.swp").write_text("more swap file junk\n")
    after = R.scan_mtimes(tree)
    assert R.diff_mtimes(before, after) == []


def test_a_frontend_build_does_not_trigger_a_restart(tree: Path):
    """Real incident: after the old web app moved to Next.js, the server restarted 27
    times in 30 minutes and served intermittent 502s (each restart leaves the
    reverse proxy with no upstream for a moment).

    Every restart was triggered by a `.json` manifest inside web/.next/ —
    Next's BUILD OUTPUT. `.json` is a watched suffix, so a build looked like
    a source change: build writes manifests -> reloader restarts ->
    startup_recovery deploys -> that build rewrites them -> restart, forever.

    Exercised through the real scan/diff path a running reloader uses, not
    just is_excluded() in isolation, and with the exact filenames observed in
    the incident logs."""
    web = tree / "web"
    (web / ".next" / "server").mkdir(parents=True)
    (web / ".next" / "types").mkdir(parents=True)
    (web / "out" / "_next").mkdir(parents=True)
    before = R.scan_mtimes(tree)

    # The precise files that caused the restart loop.
    for rel in (
        ".next/package.json",
        ".next/app-build-manifest.json",
        ".next/app-path-routes-manifest.json",
        ".next/types/package.json",
        ".next/server/app-paths-manifest.json",
        ".next/server/middleware-manifest.json",
    ):
        (web / rel).write_text('{"built": true}\n')
    (web / "out" / "index.html").write_text("<html></html>\n")

    after = R.scan_mtimes(tree)
    assert R.diff_mtimes(before, after) == []

    # ...while a real source change in the SAME frontend tree still restarts.
    (web / "src").mkdir(parents=True, exist_ok=True)
    (web / "package.json").write_text('{"name": "web"}\n')
    after_src = R.scan_mtimes(tree)
    assert str(web / "package.json") in R.diff_mtimes(after, after_src)


def test_is_excluded_skips_noise_dirs(tree: Path):
    assert R.is_excluded(tree / "web" / ".next" / "package.json", tree)
    assert R.is_excluded(tree / "web" / "out" / "index.html", tree)
    assert R.is_excluded(tree / ".git" / "ignored.py", tree)
    assert R.is_excluded(tree / ".venv" / "ignored.py", tree)
    assert R.is_excluded(tree / "venv" / "ignored.py", tree)
    assert R.is_excluded(tree / "node_modules" / "ignored.py", tree)
    assert R.is_excluded(tree / "orchestrator" / "__pycache__" / "core.cpython.pyc", tree)
    assert not R.is_excluded(tree / "orchestrator" / "core.py", tree)
    assert not R.is_excluded(tree / ".env", tree)


def test_scan_mtimes_only_returns_watched_non_excluded(tree: Path):
    snap = R.scan_mtimes(tree)
    paths = set(snap)
    assert str(tree / "orchestrator" / "core.py") in paths
    assert str(tree / "orchestrator" / "prompts" / "system.md") in paths
    assert str(tree / "pyproject.toml") in paths
    assert str(tree / ".env") in paths
    assert str(tree / "requirements.txt") in paths
    assert not any(".git" in p for p in paths)
    assert not any("__pycache__" in p for p in paths)
    assert not any(".venv" in p for p in paths)
    assert not any("/venv/" in p or p.endswith("/venv/ignored.py") for p in paths)
    assert not any("node_modules" in p for p in paths)


def test_diff_mtimes_detects_add_modify_remove(tree: Path):
    before = R.scan_mtimes(tree)
    target = tree / "orchestrator" / "core.py"
    time.sleep(0.01)
    target.write_text("x = 2\n")
    after = R.scan_mtimes(tree)
    changed = R.diff_mtimes(before, after)
    assert str(target) in changed

    new_file = tree / "orchestrator" / "new_tool.py"
    new_file.write_text("pass\n")
    after2 = R.scan_mtimes(tree)
    assert str(new_file) in R.diff_mtimes(after, after2)

    new_file.unlink()
    after3 = R.scan_mtimes(tree)
    assert str(new_file) in R.diff_mtimes(after2, after3)


def test_debouncer_collapses_rapid_pings_into_one_ready():
    d = R.Debouncer(delay=0.2)
    t0 = 1000.0
    d.ping(["a.py"], now=t0)
    d.ping(["b.py"], now=t0 + 0.05)
    d.ping(["c.py"], now=t0 + 0.1)
    assert d.ready(now=t0 + 0.15) is None  # still inside quiet period
    ready = d.ready(now=t0 + 0.31)
    assert ready is not None
    assert ready[0] == "a.py"  # first path kept for the log line
    assert d.ready(now=t0 + 1.0) is None  # cleared


def test_crash_loop_guard_backs_off_on_rapid_exits():
    g = R.CrashLoopGuard(window=2.0, base_backoff=2.0, max_backoff=30.0)
    assert g.record(lived=5.0) == 0.0  # long life — no backoff
    assert g.rapid_exits == 0

    assert g.record(lived=0.5) == 2.0
    assert g.record(lived=0.5) == 4.0
    assert g.record(lived=0.5) == 8.0
    # Cap at max.
    for _ in range(10):
        delay = g.record(lived=0.1)
    assert delay == 30.0

    # A long-lived run resets the streak.
    assert g.record(lived=3.0) == 0.0
    assert g.rapid_exits == 0


def test_resolve_command_prefers_venv_sibling(tmp_path: Path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    script = fake_bin / "aanya-server"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    fake_python = fake_bin / "python"
    fake_python.write_text("#!/bin/sh\n")
    fake_python.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(fake_python))

    resolved = R._resolve_command(["aanya-server", "--flag"])
    assert resolved[0] == str(script)
    assert resolved[1:] == ["--flag"]


def test_smoke_spawn_restart_on_change_and_propagate_exit(tmp_path: Path):
    """Light e2e via subprocess: child runs, a watched file change
    kills+restarts it, then a clean long-lived exit propagates the code."""
    import subprocess

    (tmp_path / "marker.py").write_text("# watch me\n")
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import os, sys, time, pathlib\n"
        "pid_file = pathlib.Path(sys.argv[1])\n"
        "mode_file = pathlib.Path(sys.argv[2])\n"
        "pid_file.write_text(str(os.getpid()))\n"
        "while True:\n"
        "    mode = mode_file.read_text().strip() if mode_file.exists() else 'run'\n"
        "    if mode == 'exit':\n"
        "        sys.exit(42)\n"
        "    time.sleep(0.05)\n"
    )
    pid_file = tmp_path / "pid"
    mode_file = tmp_path / "mode"
    mode_file.write_text("run\n")

    driver = tmp_path / "drive_reloader.py"
    driver.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from orchestrator.reloader import run_reloader\n"
        "raise SystemExit(run_reloader(\n"
        "    [sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]],\n"
        "    watch_root=Path(sys.argv[5]),\n"
        "    debounce_s=0.15,\n"
        "    poll_s=0.05,\n"
        "    crash_window_s=0.3,\n"
        "))\n"
    )

    proc = subprocess.Popen(
        [
            sys.executable, str(driver),
            sys.executable, str(child_script), str(pid_file), str(mode_file),
            str(tmp_path),
        ],
        cwd=str(R._REPO_ROOT),
    )

    try:
        deadline = time.time() + 5
        while time.time() < deadline and not pid_file.exists():
            time.sleep(0.05)
        assert pid_file.exists(), "child never started"
        first_pid = int(pid_file.read_text())

        time.sleep(0.2)
        (tmp_path / "marker.py").write_text("# changed\n")

        deadline = time.time() + 5
        while time.time() < deadline:
            if pid_file.exists():
                try:
                    new_pid = int(pid_file.read_text())
                except ValueError:
                    time.sleep(0.05)
                    continue
                if new_pid != first_pid:
                    break
            time.sleep(0.05)
        else:
            pytest.fail("child was not restarted after file change")

        second_pid = int(pid_file.read_text())
        assert second_pid != first_pid
        try:
            os.kill(first_pid, 0)
            still_alive = True
        except OSError:
            still_alive = False
        assert not still_alive

        time.sleep(0.4)
        mode_file.write_text("exit\n")
        assert proc.wait(timeout=5) == 42
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_reload_intent_survives_a_crash_loop_retry(tmp_path: Path):
    """Real bug: a reload-triggered respawn that crashed quickly (a transient
    import/syntax error — the likely case while actively editing code, which
    is exactly when reload fires) silently reverted to a COLD start on the
    crash-loop retry, because the old code reset its reload flag to False in
    the same loop iteration it started the child, before ever checking
    whether that child immediately died. So `reload_session` discarded the
    saved HUD/session snapshot on the retry's cold-start path, and the
    eventually-working process came up with no memory of the conversation —
    "started completely fresh" despite the restart genuinely being
    reload-triggered. The child here crashes on its first reload-flagged
    start and succeeds on the next; every reload-flagged spawn (including the
    crash-loop retry) must see AANYA_IS_RELOAD=1."""
    import subprocess

    (tmp_path / "marker.py").write_text("# watch me\n")
    log = tmp_path / "starts.log"
    counter = tmp_path / "counter"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import os, sys, time, pathlib\n"
        "log = pathlib.Path(sys.argv[1])\n"
        "counter = pathlib.Path(sys.argv[2])\n"
        "is_reload = os.environ.get('AANYA_IS_RELOAD', '0')\n"
        "with log.open('a') as f:\n"
        "    f.write(is_reload + '\\n')\n"
        "    f.flush()\n"
        "if is_reload == '1':\n"
        "    n = int(counter.read_text()) + 1 if counter.exists() else 1\n"
        "    counter.write_text(str(n))\n"
        "    if n < 2:\n"
        "        sys.exit(1)  # simulate a transient crash on the first retry\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )

    driver = tmp_path / "drive_reloader.py"
    driver.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from orchestrator.reloader import run_reloader\n"
        "raise SystemExit(run_reloader(\n"
        "    [sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]],\n"
        "    watch_root=Path(sys.argv[5]),\n"
        "    debounce_s=0.1,\n"
        "    poll_s=0.05,\n"
        "    crash_window_s=0.3,\n"
        "))\n"
    )

    proc = subprocess.Popen(
        [
            sys.executable, str(driver),
            sys.executable, str(child_script), str(log), str(counter),
            str(tmp_path),
        ],
        cwd=str(R._REPO_ROOT),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    try:
        # First (cold) start.
        deadline = time.time() + 5
        while time.time() < deadline and not (log.exists() and log.read_text().strip()):
            time.sleep(0.05)
        assert log.exists(), "child never started"
        assert log.read_text().splitlines() == ["0"]

        time.sleep(0.2)
        (tmp_path / "marker.py").write_text("# changed\n")

        # Expect 3 lines total: cold start, the crashing reload attempt, and
        # the reload attempt that survives — the crash-loop backoff (>=2s)
        # means this genuinely takes a few seconds.
        deadline = time.time() + 15
        while time.time() < deadline:
            if log.exists() and len(log.read_text().splitlines()) >= 3:
                break
            time.sleep(0.1)
        lines = log.read_text().splitlines()
        assert len(lines) == 3, f"expected exactly 3 starts, got {lines!r}"
        assert lines == ["0", "1", "1"], (
            "both the crashing reload attempt AND its crash-loop retry must "
            f"carry AANYA_IS_RELOAD=1, got {lines!r}"
        )
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_stop_child_sigterm_then_sigkill(tmp_path: Path):
    """A child that ignores SIGTERM is force-killed."""
    stubborn = tmp_path / "stubborn.py"
    stubborn.write_text(
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "while True:\n"
        "    time.sleep(0.1)\n"
    )
    proc = R.start_child([sys.executable, str(stubborn)])
    time.sleep(0.2)
    assert proc.poll() is None
    R.stop_child(proc, grace=0.3)
    assert proc.poll() is not None


# ------------------------------------------------------- deferred restart on busy work

def test_busy_count_is_isolated_per_pid(tmp_path: Path, monkeypatch):
    """Real incident, fixed by removing the shared file entirely: a SEPARATE
    process (a one-shot `aanya` call, aanya-scheduler, a manual test run)
    doing its own enter()/leave() cycle used to silently overwrite the ONE
    shared marker file, making the reloader see the wrong process's count and
    restart mid-task. Per-pid files mean there is nothing left to clobber —
    reading a different pid must be plain isolation, not a "mismatch" case
    that could be confused with staleness."""
    monkeypatch.setattr(R, "_BUSY_MARKER_DIR", tmp_path)
    (tmp_path / "reload_busy.111.json").write_text('{"pid": 111, "count": 3}')
    assert R._busy_count(111) == 3
    assert R._busy_count(999999) == 0  # a different pid's (nonexistent) file — genuinely isolated


def test_busy_count_handles_a_missing_or_corrupt_marker(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(R, "_BUSY_MARKER_DIR", tmp_path)
    assert R._busy_count(12345) == 0
    (tmp_path / "reload_busy.12345.json").write_text("not json at all")
    assert R._busy_count(12345) == 0


def test_busy_marker_writes_and_reads_round_trip_for_this_process(tmp_path: Path, monkeypatch):
    """The producer side (busy_marker.py, imported directly here) and the
    reloader's reader must agree on the file-naming convention — this is
    the one thing the two intentionally-decoupled modules share."""
    from orchestrator import busy_marker

    monkeypatch.setattr(busy_marker, "MARKER_DIR", tmp_path)
    monkeypatch.setattr(R, "_BUSY_MARKER_DIR", tmp_path)
    my_pid = os.getpid()

    assert R._busy_count(my_pid) == 0
    busy_marker.enter()
    assert R._busy_count(my_pid) == 1
    busy_marker.enter()  # nested/concurrent unit of work
    assert R._busy_count(my_pid) == 2
    busy_marker.leave()
    assert R._busy_count(my_pid) == 1
    busy_marker.leave()
    assert R._busy_count(my_pid) == 0


def test_an_unrelated_process_cannot_clobber_this_ones_marker(tmp_path: Path, monkeypatch):
    """The actual reported failure, reproduced directly: while this process
    is busy, a COMPLETELY SEPARATE process does its own quick enter()/leave()
    cycle. On the old single-shared-file design this made the reloader see
    count=0 for the real, still-busy pid. Per-pid files must make this
    impossible by construction."""
    import subprocess
    import sys

    from orchestrator import busy_marker

    monkeypatch.setattr(busy_marker, "MARKER_DIR", tmp_path)
    monkeypatch.setattr(R, "_BUSY_MARKER_DIR", tmp_path)

    busy_marker.enter()
    my_pid = os.getpid()
    try:
        subprocess.run(
            [
                sys.executable, "-c",
                f"from orchestrator import busy_marker; "
                f"busy_marker.MARKER_DIR = __import__('pathlib').Path({str(tmp_path)!r}); "
                f"busy_marker.enter(); busy_marker.leave()",
            ],
            check=True,
            timeout=10,
        )
        assert R._busy_count(my_pid) >= 1, "an unrelated process's writes clobbered this pid's marker"
    finally:
        busy_marker.leave()
    assert R._busy_count(my_pid) == 0


def test_smoke_restart_is_deferred_while_the_child_reports_busy(tmp_path: Path):
    """Real incident: cursor_agent was mid-edit as part of a background task
    when an unrelated file change restarted the whole process, losing it (and
    a second, unrelated task running at the same moment). The child here
    writes its own busy marker to simulate that in-flight work, and the test
    confirms the restart WAITS for it to clear rather than firing immediately."""
    import subprocess

    (tmp_path / "marker.py").write_text("# watch me\n")
    busy_dir = tmp_path / "busy"
    busy_dir.mkdir()
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import json, os, sys, time, pathlib\n"
        "pid_file = pathlib.Path(sys.argv[1])\n"
        "busy_dir = pathlib.Path(sys.argv[2])\n"
        "pid_file.write_text(str(os.getpid()))\n"
        "busy_file = busy_dir / f'reload_busy.{os.getpid()}.json'\n"
        "busy_file.write_text(json.dumps({'pid': os.getpid(), 'count': 1}))\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    pid_file = tmp_path / "pid"

    driver = tmp_path / "drive_reloader.py"
    driver.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from orchestrator import reloader as R\n"
        "R._BUSY_MARKER_DIR = Path(sys.argv[6])\n"
        "raise SystemExit(R.run_reloader(\n"
        "    [sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]],\n"
        "    watch_root=Path(sys.argv[5]),\n"
        "    debounce_s=0.1, poll_s=0.05, crash_window_s=0.3,\n"
        "    defer_log_interval_s=100.0,\n"
        "))\n"
    )

    proc = subprocess.Popen(
        [
            sys.executable, str(driver),
            sys.executable, str(child_script), str(pid_file), str(busy_dir),
            str(tmp_path), str(busy_dir),
        ],
        cwd=str(R._REPO_ROOT),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    try:
        deadline = time.time() + 5
        while time.time() < deadline and not pid_file.exists():
            time.sleep(0.05)
        assert pid_file.exists(), "child never started"
        first_pid = int(pid_file.read_text())

        time.sleep(0.2)  # let the child write its busy marker
        (tmp_path / "marker.py").write_text("# changed\n")

        # Restart must NOT happen while the marker still says busy — give it
        # comfortably longer than the debounce window and confirm it's still
        # the same pid.
        time.sleep(0.6)
        assert int(pid_file.read_text()) == first_pid, (
            "restarted while the child reported itself busy"
        )

        # Now the child "finishes" — clear the marker — and the deferred
        # restart should proceed promptly.
        (busy_dir / f"reload_busy.{first_pid}.json").write_text(
            '{"pid": %d, "count": 0}' % first_pid
        )

        deadline = time.time() + 5
        while time.time() < deadline:
            if pid_file.exists():
                try:
                    new_pid = int(pid_file.read_text())
                except ValueError:
                    time.sleep(0.05)
                    continue
                if new_pid != first_pid:
                    break
            time.sleep(0.05)
        else:
            pytest.fail("restart never happened after the child went idle")
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_smoke_restart_never_forces_through_while_busy(tmp_path: Path):
    """Real incident: the old bounded safety net (_MAX_DEFER_S, 2700s) forced
    a restart through mid-task on a genuinely still-working background job
    (a multi-round build-verify-fix cycle against a live server), killing it
    before it could finish or report back. The cap was removed entirely — a
    child that never clears its busy marker must defer forever, not just for
    a long time. This is the same driver/child shape as the deferred-restart
    test above, but observed for much longer with NO `run_reloader()` call
    ever specifying a defer cap (there is no longer a parameter to pass)."""
    import subprocess

    (tmp_path / "marker.py").write_text("# watch me\n")
    busy_dir = tmp_path / "busy"
    busy_dir.mkdir()
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import json, os, sys, time, pathlib\n"
        "pid_file = pathlib.Path(sys.argv[1])\n"
        "busy_dir = pathlib.Path(sys.argv[2])\n"
        "pid_file.write_text(str(os.getpid()))\n"
        "busy_file = busy_dir / f'reload_busy.{os.getpid()}.json'\n"
        "busy_file.write_text(json.dumps({'pid': os.getpid(), 'count': 1}))\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    pid_file = tmp_path / "pid"

    driver = tmp_path / "drive_reloader.py"
    driver.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from orchestrator import reloader as R\n"
        "R._BUSY_MARKER_DIR = Path(sys.argv[6])\n"
        "raise SystemExit(R.run_reloader(\n"
        "    [sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]],\n"
        "    watch_root=Path(sys.argv[5]),\n"
        "    debounce_s=0.1, poll_s=0.05, crash_window_s=0.3,\n"
        "    defer_log_interval_s=100.0,\n"
        "))\n"
    )

    proc = subprocess.Popen(
        [
            sys.executable, str(driver),
            sys.executable, str(child_script), str(pid_file), str(busy_dir),
            str(tmp_path), str(busy_dir),
        ],
        cwd=str(R._REPO_ROOT),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    try:
        deadline = time.time() + 5
        while time.time() < deadline and not pid_file.exists():
            time.sleep(0.05)
        first_pid = int(pid_file.read_text())

        time.sleep(0.2)
        (tmp_path / "marker.py").write_text("# changed\n")
        # Never clear the busy marker — the child keeps "reporting" busy=1
        # (its startup write already set that) for the whole test. Observed
        # for several seconds — comfortably longer than the old test's
        # 0.5s-tiny cap that used to force a restart through by this point.
        deadline = time.time() + 3
        while time.time() < deadline:
            assert int(pid_file.read_text()) == first_pid, (
                "restarted despite the child still reporting busy — "
                "the defer cap should be gone entirely"
            )
            time.sleep(0.1)

        # Confirm the deferred restart is still live and will proceed once
        # the child actually clears its marker (not just permanently stuck).
        (busy_dir / f"reload_busy.{first_pid}.json").write_text(
            '{"pid": %d, "count": 0}' % first_pid
        )
        deadline = time.time() + 5
        while time.time() < deadline:
            if pid_file.exists():
                try:
                    new_pid = int(pid_file.read_text())
                except ValueError:
                    time.sleep(0.05)
                    continue
                if new_pid != first_pid:
                    break
            time.sleep(0.05)
        else:
            pytest.fail("restart never happened after the child went idle")
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_website_tree_is_never_watched(tmp_path):
    """The marketing/admin frontend is rebuilt on every deploy; watching it
    turned each deploy into a restart loop. Nothing under website/ should
    trigger a backend restart — but real backend files still must."""
    from orchestrator import reloader as r

    root = tmp_path
    for rel in ("website/out.prev/index.txt", "website/data/metrics.json",
                "website/app/admin/whatsapp/page.tsx", "website/node_modules/x/y.json"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
        assert r.is_excluded(p, root), rel
    # real backend files are still watched
    for rel in ("orchestrator/tools/make_file.py", "orchestrator/prompts/system.md"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
        assert not r.is_excluded(p, root), rel
    # scan_mtimes skips the website tree entirely (check the RELATIVE path —
    # the pytest tmp dir name itself contains "website" from this test's name).
    mt = r.scan_mtimes(root)
    rels = [str(Path(k).relative_to(root)) for k in mt]
    assert not any(rel.startswith("website") for rel in rels)
    assert any(rel.endswith("make_file.py") for rel in rels)
