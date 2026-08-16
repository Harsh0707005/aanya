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

import pytest

import orchestrator.tools.run_shell as run_shell
from orchestrator.timeout_inspector import InspectionResult


@pytest.fixture(autouse=True)
def _timeout_inspector_says_stuck(monkeypatch):
    """Timeout tests must kill at the deadline, not hang on a PROGRESS
    extension from a live (or flaky) LLM call."""
    monkeypatch.setattr(
        run_shell,
        "should_extend",
        lambda *a, **k: (False, InspectionResult(stuck=True, reason="test forced stuck")),
    )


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


# ------------------------------------------------------------ routing guidance
# Real transcript: aanya tried run_shell twice on a large-directory scan (each
# call correctly timed out at 60s), before finally reaching for `terminal`
# with a longer timeout_seconds — two wasted turns and two minutes of wall
# clock on a failure that was predictable up front. Both tools' descriptions,
# and system.md's own routing paragraph, framed the run_shell/terminal choice
# ENTIRELY around statefulness (does it need a `cd`, an env var, a
# long-running process) and never mentioned run_shell's fixed 60s timeout at
# all — so there was nothing to reason from before trying it and finding out.

def test_run_shell_description_states_its_own_timeout_and_the_alternative():
    from orchestrator.tools import all_schemas, load_tools

    load_tools()
    schema = next(s for s in all_schemas() if s["name"] == "run_shell")
    desc = schema["description"]
    assert "60-second" in desc or "60s" in desc
    assert "terminal" in desc
    assert "timeout_seconds" in desc


def test_terminal_description_covers_a_slow_one_shot_command_not_just_statefulness():
    """The old wording ('long-running/interactive process') reads as
    'keeps running after the call', which a plain slow `find` is not — it
    finishes on its own, it just takes a while. Must be named separately."""
    from orchestrator.tools import all_schemas, load_tools

    load_tools()
    schema = next(s for s in all_schemas() if s["name"] == "terminal")
    desc = schema["description"].lower()
    assert "60s" in desc
    assert any(kw in desc for kw in ("directory scan", "large or deep directory", "large directory"))


def test_system_prompt_tells_the_model_to_decide_before_trying_run_shell():
    from orchestrator.system_prompt import load_system_prompt

    prompt = load_system_prompt()
    assert "hard 60-second timeout" in prompt
    assert "BEFORE you run the command" in prompt
