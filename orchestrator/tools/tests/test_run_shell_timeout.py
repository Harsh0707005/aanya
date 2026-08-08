"""The run_shell timeout must actually bound the call.

Found from a real task: a shell call reported "timed out after 60s" but the
action log recorded it taking 90s. The watchdog killed the SHELL, but a
compound command (a loop, a pipeline, several commands) leaves a real shell
with children — and those children inherit the stdout/stderr pipes, so
communicate() keeps blocking until they finish on their own. That call only
ended because the curl inside it had its own --max-time; one without would
have hung far longer.

A simple command hides the bug, because the shell execs into it and killing
the shell is killing the command.
"""

import time

import orchestrator.tools.run_shell as run_shell


def _timed(command, timeout, monkeypatch):
    monkeypatch.setattr(run_shell, "_TIMEOUT_SECONDS", timeout)
    started = time.monotonic()
    result = run_shell._run_shell(command)
    return result, time.monotonic() - started


def test_compound_command_is_killed_at_the_timeout(monkeypatch):
    """The regression: children outliving the kill held the call open."""
    result, elapsed = _timed("for i in 1 2 3; do sleep 10; done", 2, monkeypatch)
    assert "timed out" in result
    assert elapsed < 5, f"overran its own timeout by {elapsed - 2:.1f}s"


def test_pipeline_is_killed_at_the_timeout(monkeypatch):
    """A pipeline also leaves the shell with children."""
    result, elapsed = _timed("sleep 10 | cat", 2, monkeypatch)
    assert "timed out" in result
    assert elapsed < 5


def test_simple_command_still_times_out(monkeypatch):
    result, elapsed = _timed("sleep 10", 2, monkeypatch)
    assert "timed out" in result
    assert elapsed < 5


def test_backgrounded_child_still_holds_the_call_open(monkeypatch):
    """KNOWN LIMITATION, documented rather than claimed fixed.

    `cmd &` returns the shell immediately, but the backgrounded child inherits
    stdout/stderr, so communicate() waits for it anyway — the call blocks for
    the child's full duration even though nothing timed out. The process-group
    kill above does not help here, because no kill happens on a normal exit.

    So `run_shell("something-long &")` does NOT background from run_shell's
    point of view, and can still hit the 60s timeout. Use start_task for work
    that should outlive the call.
    """
    _result, elapsed = _timed("sleep 3 & echo started", 20, monkeypatch)
    assert elapsed >= 3, "behaviour changed — update this test and the docs"


def test_normal_commands_are_unaffected(monkeypatch):
    result, elapsed = _timed("echo hello && echo world", 10, monkeypatch)
    assert result == "hello\nworld"
    assert elapsed < 3


def test_exit_codes_still_surface(monkeypatch):
    result, _ = _timed("echo oops >&2; exit 3", 10, monkeypatch)
    assert "[exit code 3]" in result
    assert "oops" in result
