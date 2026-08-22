"""Tests for waiting on a condition inside a single tool call.

The bug this exists for: without a wait primitive, the only way to wait was
run_shell("sleep N"), which costs a tool turn AND two model round trips per
wait, capped at ~55s by run_shell's timeout. A real task spent ~60% of its
thirty turns sleeping and polling, never reached its actual work, and was
killed by the turn cap — while the thing it waited for came online moments
later.

So the property under test is: one call, however long the wait.
"""

import threading
import time

import pytest

from orchestrator.timeout_inspector import InspectionResult
from orchestrator.tools import wait_for as wf


@pytest.fixture
def flag(tmp_path):
    return tmp_path / "ready"


@pytest.fixture(autouse=True)
def _timeout_inspector_says_stuck(monkeypatch):
    """Timeout-path tests must not call a live LLM (or hang on a PROGRESS
    extension). Force STUCK so the original give-up behaviour stays hermetic."""
    monkeypatch.setattr(
        wf,
        "should_extend",
        lambda *a, **k: (False, InspectionResult(stuck=True, reason="test forced stuck")),
    )


def _set_after(path, delay):
    threading.Timer(delay, lambda: path.write_text("READY")).start()


def test_returns_as_soon_as_the_condition_holds(flag):
    _set_after(flag, 3)
    started = time.monotonic()
    result = wf._wait_for(check=f"cat {flag} 2>/dev/null", expect="READY",
                          timeout_seconds=30, interval_seconds=2)
    elapsed = time.monotonic() - started
    assert "condition met" in result
    assert 2 < elapsed < 12, f"took {elapsed:.1f}s"


def test_one_call_covers_a_wait_longer_than_run_shells_timeout(flag):
    """The whole point: a single call outlasts run_shell's 60s cap, which is
    what forced the sleep-in-a-loop pattern."""
    from orchestrator.tools import run_shell

    _set_after(flag, 4)
    result = wf._wait_for(check=f"test -f {flag}", timeout_seconds=180, interval_seconds=2)
    assert "condition met" in result
    assert 180 > run_shell._TIMEOUT_SECONDS, "premise: the budget exceeds one shell call"


def test_exit_code_mode_when_no_expect_given(flag):
    _set_after(flag, 2)
    result = wf._wait_for(check=f"test -f {flag}", timeout_seconds=20, interval_seconds=1)
    assert "condition met" in result


def test_exit_code_mode_does_not_match_a_failing_command():
    result = wf._wait_for(check="false", timeout_seconds=5, interval_seconds=2)
    assert result.startswith("error: condition not met")


def test_timeout_reports_what_it_last_saw():
    """A timeout must say what the check was actually returning, or the agent
    can't tell 'still booting' from 'wrong command'."""
    result = wf._wait_for(check="echo still-booting", expect="NEVER",
                          timeout_seconds=6, interval_seconds=2)
    assert result.startswith("error: condition not met")
    assert "still-booting" in result
    assert "do not simply retry" in result


def test_timeout_is_respected_and_bounded():
    started = time.monotonic()
    wf._wait_for(check="echo nope", expect="NEVER", timeout_seconds=5, interval_seconds=2)
    assert time.monotonic() - started < 12


def test_regex_is_available_when_a_substring_is_not_enough():
    result = wf._wait_for(check="echo 'status: Online (3 of 3)'",
                          expect=r"status:\s+Online", timeout_seconds=5)
    assert "condition met" in result


def test_plain_substring_wins_over_regex_interpretation():
    """A literal string containing regex metacharacters must still match."""
    result = wf._wait_for(check="echo 'progress [90%] (done)'",
                          expect="[90%] (done)", timeout_seconds=5)
    assert "condition met" in result


def test_tab_separated_output_matches_a_space_separated_expect():
    """Real incident, cost ~20 minutes of pointless polling.

    Waiting on two AWS snapshots with `--output text` produced
    "completed\\tcompleted" (the AWS CLI separates list values with a TAB),
    while `expect` was the space-separated "completed completed" that anyone
    would naturally write. They render identically in a terminal, so the logs
    showed the condition apparently met on every line while the wait never
    ended — and the progress inspector, reading output that looked correct,
    twice EXTENDED the wait instead of stopping it.

    The exact run of whitespace between fields is essentially never what the
    caller meant, so matching collapses it on both sides.
    """
    assert wf._matches("completed\tcompleted", "completed completed")
    assert wf._matches("completed    completed", "completed completed")
    assert wf._matches("stopping\n\nstopped", "stopping stopped")
    # ...end to end through the real polling path, not just the matcher.
    result = wf._wait_for(check="printf 'completed\tcompleted\\n'",
                          expect="completed completed", timeout_seconds=8)
    assert "condition met" in result


def test_whitespace_collapsing_does_not_match_unrelated_tokens():
    """Collapsing must not become "matches anything" — same tokens, same
    order is still required."""
    assert not wf._matches("pending\tcompleted", "completed completed")
    assert not wf._matches("completed", "completed completed")
    assert not wf._matches("completed\tpending", "completed completed")
    # Order still matters.
    assert not wf._matches("failed\tcompleted", "completed failed")


def test_cancellation_returns_promptly():
    cancel = threading.Event()
    threading.Timer(1.5, cancel.set).start()
    started = time.monotonic()
    result = wf._wait_for(check="echo nope", expect="NEVER", timeout_seconds=120,
                          interval_seconds=10, cancel_event=cancel)
    assert result == "(cancelled)"
    assert time.monotonic() - started < 10, "cancel must not wait out the interval"


def test_destructive_checks_are_refused():
    """It shares run_shell's guard rather than having its own."""
    result = wf._wait_for(check="rm -rf ~", timeout_seconds=5)
    assert result.startswith("refused:")


def test_bad_numbers_are_reported_not_crashed():
    assert "must be numbers" in wf._wait_for(check="true", timeout_seconds="soon")
    assert wf._wait_for(check="true", timeout_seconds=-1).startswith("error:")


def test_empty_check_is_rejected():
    assert wf._wait_for(check="  ").startswith("error:")


def test_timeout_is_capped():
    """A wrong condition must not be able to tie up a worker indefinitely."""
    assert wf._MAX_TIMEOUT <= 1800


def test_registered_and_visible_to_the_model():
    from orchestrator.tools import all_schemas, load_tools

    load_tools()
    schema = next((s for s in all_schemas() if s["name"] == "wait_for"), None)
    assert schema, "wait_for must be registered"
    assert schema["parameters"]["required"] == ["check"]
    # the description has to steer away from the sleep-loop, since that is the
    # habit it replaces
    assert "sleep" in schema["description"].lower()
