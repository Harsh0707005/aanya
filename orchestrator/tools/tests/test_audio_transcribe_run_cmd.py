"""_run_cmd keeps its contract but can no longer be held open by an orphan."""

import subprocess
import sys
import threading
import time

import pytest

from orchestrator.tools import audio_transcribe as at


def test_success_returns_completed_process():
    proc = at._run_cmd([sys.executable, "-c", "print('hi')"], timeout=10)
    assert isinstance(proc, subprocess.CompletedProcess)
    assert proc.returncode == 0 and proc.stdout == "hi\n"


def test_timeout_raises_timeout_expired_with_partial_output_and_is_bounded():
    code = "import sys,time; print('early'); sys.stdout.flush(); time.sleep(60)"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as ei:
        at._run_cmd([sys.executable, "-c", code], timeout=1.0)
    assert time.monotonic() - started < 5
    assert "early" in (ei.value.output or "")


def test_timeout_is_bounded_even_if_a_child_leaves_an_orphan_on_the_pipes():
    code = "import subprocess; subprocess.Popen(['sleep','299']); print('parent-done')"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        at._run_cmd([sys.executable, "-c", code], timeout=1.0)
    assert time.monotonic() - started < 5


def test_cancel_event_raises_cancelled():
    ev = threading.Event()
    threading.Timer(0.4, ev.set).start()
    with pytest.raises(at._Cancelled):
        at._run_cmd(["sleep", "30"], timeout=60, cancel_event=ev)


def test_already_cancelled_never_spawns():
    ev = threading.Event()
    ev.set()
    with pytest.raises(at._Cancelled):
        at._run_cmd(["sleep", "30"], timeout=60, cancel_event=ev)
