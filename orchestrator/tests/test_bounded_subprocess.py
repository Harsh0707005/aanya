"""run_bounded must return within its timeout whatever the command leaves behind.

The war story (a run_shell call wedged ~19 minutes on a backgrounded orphan
holding the output pipes) lives in the module docstring; these tests pin the
guarantees that fix depends on.
"""

import os
import signal
import subprocess
import sys
import threading
import time

from orchestrator.bounded_subprocess import BoundedResult, DeadlineInfo, run_bounded


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_dead(pid: int, within: float = 3.0) -> bool:
    end = time.monotonic() + within
    while time.monotonic() < end:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


def test_ok_path_separates_stdout_and_stderr():
    r = run_bounded("echo out; echo err >&2; exit 3", timeout=10, shell=True)
    assert isinstance(r, BoundedResult)
    assert (r.status, r.returncode) == ("ok", 3)
    assert r.stdout == "out\n"
    assert r.stderr == "err\n"


def test_large_output_is_fully_captured():
    r = run_bounded(
        [sys.executable, "-c", "print('x' * 500000)"], timeout=20
    )
    assert r.status == "ok"
    assert len(r.stdout.strip()) == 500000


def test_multibyte_split_across_reads_decodes():
    code = "import sys,time; b='é'.encode(); sys.stdout.buffer.write(b[:1]); sys.stdout.flush(); time.sleep(0.3); sys.stdout.buffer.write(b[1:]); sys.stdout.flush()"
    r = run_bounded([sys.executable, "-c", code], timeout=10)
    assert r.stdout == "é"


def test_spawn_failure_is_an_error_result_not_an_exception():
    r = run_bounded(["/definitely/not/a/binary"], timeout=5)
    assert r.status == "error"
    assert "failed to run command" in r.stderr


def test_timeout_returns_partial_output_and_kills_the_group(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    cmd = f"echo partial; sleep 300 & echo $! > '{pidfile}'; wait"
    started = time.monotonic()
    r = run_bounded(cmd, timeout=1.5, shell=True)
    elapsed = time.monotonic() - started
    pid = int(pidfile.read_text().strip())
    try:
        assert r.status == "timeout"
        assert "partial" in r.stdout
        assert elapsed < 5
        assert _wait_dead(pid), "group kill left the grandchild alive"
    finally:
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_backgrounded_orphan_holding_pipes_cannot_hold_the_call(tmp_path):
    pidfile = tmp_path / "orphan.pid"
    cmd = f"sleep 300 & echo $! > '{pidfile}'; echo started"
    started = time.monotonic()
    r = run_bounded(cmd, timeout=1.5, shell=True)
    elapsed = time.monotonic() - started
    pid = int(pidfile.read_text().strip())
    try:
        assert r.status == "timeout"
        assert "started" in r.stdout
        assert elapsed < 5
        assert _wait_dead(pid)
    finally:
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_cancel_event_kills_the_group_promptly(tmp_path):
    pidfile = tmp_path / "c.pid"
    ev = threading.Event()
    threading.Timer(0.5, ev.set).start()
    started = time.monotonic()
    r = run_bounded(
        f"sleep 300 & echo $! > '{pidfile}'; wait", timeout=60, shell=True, cancel_event=ev
    )
    elapsed = time.monotonic() - started
    pid = int(pidfile.read_text().strip())
    try:
        assert r.status == "cancelled"
        assert elapsed < 5
        assert _wait_dead(pid)
    finally:
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_on_deadline_extension_is_honoured_while_child_alive():
    calls: list[DeadlineInfo] = []

    def hook(info: DeadlineInfo):
        calls.append(info)
        return True, "still going"

    r = run_bounded(
        "echo begun; sleep 1.2; echo finished",
        timeout=0.5,
        shell=True,
        on_deadline=hook,
        grace_seconds=5,
    )
    assert r.status == "ok"
    assert "finished" in r.stdout
    assert len(calls) == 1
    assert calls[0].child_alive is True
    assert calls[0].extension_round == 0
    assert "begun" in calls[0].recent_output


def test_on_deadline_stop_verdict_kills_and_reports_reason():
    r = run_bounded(
        "sleep 30", timeout=0.4, shell=True, on_deadline=lambda info: (False, "hung")
    )
    assert r.status == "timeout"
    assert r.reason == "hung"


def test_on_deadline_is_never_consulted_once_the_direct_child_exited(tmp_path):
    """An orphan still holding the pipes must not be able to earn an extension."""
    pidfile = tmp_path / "o.pid"
    called = []

    def hook(info):
        called.append(info)
        return True, "extend please"

    started = time.monotonic()
    r = run_bounded(
        f"sleep 300 & echo $! > '{pidfile}'; echo hi",
        timeout=1.0,
        shell=True,
        on_deadline=hook,
    )
    elapsed = time.monotonic() - started
    pid = int(pidfile.read_text().strip())
    try:
        assert r.status == "timeout"
        assert called == []
        assert elapsed < 5
    finally:
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_slow_deadline_hook_does_not_stall_pipe_draining():
    """A chatty child must not block on a full pipe while an LLM-backed hook
    is thinking (that would make a healthy command look hung)."""

    def hook(info):
        time.sleep(1.0)
        return True, "ok"

    code = "import sys,time\nfor i in range(40):\n    sys.stdout.write('y'*10000); sys.stdout.flush(); time.sleep(0.05)\n"
    r = run_bounded([sys.executable, "-c", code], timeout=0.3, on_deadline=hook, grace_seconds=10)
    assert r.status == "ok"
    assert len(r.stdout) == 400000


def test_group_kill_does_not_take_out_unrelated_processes():
    outsider = subprocess.Popen(["sleep", "300"], start_new_session=True)
    try:
        r = run_bounded("sleep 300", timeout=0.5, shell=True)
        assert r.status == "timeout"
        time.sleep(0.2)
        assert outsider.poll() is None, "killed an unrelated process"
    finally:
        outsider.kill()
        outsider.wait()
