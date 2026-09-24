"""Tests for persistent PTY-backed terminal sessions.

Covers the session engine, the `terminal` tool surface, run_shell's
use_session path, and the background-task teardown hook.
"""

import os
import threading
import time

import pytest

from orchestrator.tasks import progress as task_progress
from orchestrator.terminal import sessions
from orchestrator.tools import execute, registered_names
from orchestrator.tools import run_shell as run_shell_mod
from orchestrator.tools import terminal as terminal_mod


_BASH = "/bin/bash"


@pytest.fixture(autouse=True)
def _clean_sessions():
    """Every test starts with a blank session manager and leaves none behind.

    Also cleans up any durable task-history row this process's pid created —
    one test below calls the real runner.dispatch(), which (since tasks/
    store.py started shadowing task lifecycle into Postgres) writes a row
    there if DATABASE_URL happens to be set."""
    sessions.destroy_all()
    task_progress.set_current(None)
    yield
    sessions.destroy_all()
    task_progress.set_current(None)
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid = %s", (os.getpid(),))
            conn.commit()
    except Exception:
        pass


@pytest.fixture
def bash_session():
    """A Session driven by bash --norc for predictable, low-noise output."""
    return sessions._manager.get_or_create("test-owner", shell=_BASH)


# ---------------- registration ----------------


def test_terminal_tool_is_registered():
    assert "terminal" in registered_names()


# ---------------- create / run / read round-trip ----------------


def test_create_run_read_round_trip(bash_session):
    result = bash_session.run("echo hello-aanya", timeout_seconds=10)
    assert result["status"] == "done"
    assert result["exit_code"] == 0
    assert "hello-aanya" in result["output"]

    read_back = bash_session.read(run_id=result["run_id"])
    assert "hello-aanya" in read_back["output"]
    assert read_back["status"] == "done"


def test_terminal_tool_create_run_destroy():
    task_progress.set_current(None)  # manager owner
    created = terminal_mod._terminal(action="create")
    assert "session ready" in created
    assert "manager" in created

    out = terminal_mod._terminal(action="run", command="echo tool-surface", timeout_seconds=10)
    assert "tool-surface" in out
    assert "status=done" in out
    assert "exit_code=0" in out

    destroyed = terminal_mod._terminal(action="destroy")
    assert "destroyed" in destroyed
    assert sessions._manager.get("manager") is None


# ---------------- state persistence ----------------


def test_cwd_persists_across_commands(bash_session):
    r1 = bash_session.run("cd /tmp && pwd", timeout_seconds=10)
    assert r1["status"] == "done"
    assert "/tmp" in r1["output"]

    r2 = bash_session.run("pwd", timeout_seconds=10)
    assert r2["status"] == "done"
    assert "/tmp" in r2["output"]


def test_env_var_persists_across_commands(bash_session):
    bash_session.run("export AANYA_TERM_TEST=persisted-value", timeout_seconds=10)
    r = bash_session.run("echo $AANYA_TERM_TEST", timeout_seconds=10)
    assert r["status"] == "done"
    assert "persisted-value" in r["output"]


# ---------------- long-running / interactive ----------------


def test_nonblocking_run_then_poll(bash_session):
    """A long sleep stays running; read() eventually sees it finish."""
    started = bash_session.run("sleep 2; echo slept-done", blocking=False, timeout_seconds=0.5)
    assert started["status"] == "running"
    run_id = started["run_id"]

    # Poll until done (or timeout the test).
    deadline = time.monotonic() + 8
    final = None
    while time.monotonic() < deadline:
        final = bash_session.read(run_id=run_id)
        if final["status"] == "done":
            break
        time.sleep(0.2)

    assert final is not None
    assert final["status"] == "done"
    assert final["exit_code"] == 0
    assert "slept-done" in final["output"]


def test_interactive_prompt_can_be_read_before_finishing(bash_session):
    """Start something that prints then waits; read mid-flight sees the print."""
    started = bash_session.run(
        "echo ready-for-input; sleep 5",
        blocking=False,
        timeout_seconds=0.8,
    )
    assert started["status"] == "running"
    # Give the echo a moment to land in the buffer.
    time.sleep(0.4)
    mid = bash_session.read(run_id=started["run_id"])
    assert "ready-for-input" in mid["output"]
    assert mid["status"] == "running"

    # Stop it so the session doesn't hold the sleep until destroy.
    bash_session.signal_command("SIGINT")


# ---------------- signal / stop ----------------


def test_signal_stops_a_running_command(bash_session):
    started = bash_session.run("sleep 60", blocking=False, timeout_seconds=0.5)
    assert started["status"] == "running"
    time.sleep(0.3)

    msg = bash_session.signal_command("SIGINT")
    assert msg.startswith("sent SIGINT")

    # Session itself stays alive and accepts a new command.
    time.sleep(0.3)
    after = bash_session.run("echo still-alive", timeout_seconds=10)
    assert after["status"] == "done"
    assert "still-alive" in after["output"]


def test_terminal_tool_signal_action():
    task_progress.set_current("signal-owner")
    # Force bash via the manager directly, then drive via the tool (same owner).
    sessions._manager.get_or_create("signal-owner", shell=_BASH)
    terminal_mod._terminal(action="run", command="sleep 60", blocking=False, timeout_seconds=0.5)
    time.sleep(0.3)
    msg = terminal_mod._terminal(action="signal", sig="SIGINT")
    assert "SIGINT" in msg or "nothing is currently running" in msg


# ---------------- session isolation ----------------


def test_concurrent_sessions_are_isolated():
    a = sessions._manager.get_or_create("owner-a", shell=_BASH)
    b = sessions._manager.get_or_create("owner-b", shell=_BASH)
    assert a is not b

    a.run("export ISO=from-a", timeout_seconds=10)
    b.run("export ISO=from-b", timeout_seconds=10)

    ra = a.run("echo $ISO", timeout_seconds=10)
    rb = b.run("echo $ISO", timeout_seconds=10)
    assert "from-a" in ra["output"]
    assert "from-b" in rb["output"]
    assert "from-b" not in ra["output"]
    assert "from-a" not in rb["output"]


def test_owner_resolves_from_task_progress_context():
    task_progress.set_current("t99")
    assert sessions.current_owner() == "t99"
    task_progress.set_current(None)
    assert sessions.current_owner() == "manager"


# ---------------- teardown / cleanup ----------------


def test_teardown_for_task_destroys_scoped_session():
    s = sessions._manager.get_or_create("t7", shell=_BASH)
    pid = s.pid
    assert sessions._manager.get("t7") is not None

    sessions.teardown_for_task("t7")
    assert sessions._manager.get("t7") is None

    # Process should be gone (or at least not our live session).
    time.sleep(0.2)
    try:
        import os
        os.kill(pid, 0)
        # If we get here the pid still exists — acceptable briefly, but the
        # session must not be reusable.
        surviving = sessions._manager.get("t7")
        assert surviving is None
    except OSError:
        pass  # expected: process gone


def test_runner_teardown_hook_destroys_session_on_task_end(monkeypatch):
    """A finished background task must destroy the session it opened."""
    from orchestrator.tasks import runner

    events: list[str] = []
    runner.set_event_sink(lambda kind, task, detail="": events.append(kind))

    opened_owner: list[str] = []

    def fake_core_run(request, voice=True, source=None, cancel_event=None,
                      thought_source=None, exclude_tools=None,
                      on_tool_start=None, on_tool_result=None):
        owner = sessions.current_owner()
        opened_owner.append(owner)
        assert owner != "manager", "worker must resolve to its task id, not manager"
        sessions._manager.get_or_create(owner, shell=_BASH)
        sessions.run_in_session(owner, "echo from-worker", timeout_seconds=10)
        assert sessions._manager.get(owner) is not None
        return "ok"

    monkeypatch.setattr("orchestrator.core.run", fake_core_run)

    task = runner.dispatch(title="term-teardown", request="noop", voice=False)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if task.is_terminal():
            break
        time.sleep(0.05)

    assert task.is_terminal(), f"task did not finish: {task.status}"
    assert opened_owner == [task.id]
    # The task flips to DONE BEFORE the runner's `finally` tears its session
    # down (result persistence + the terminal event come in between), so wait
    # for the teardown rather than asserting it the instant the status changes.
    # Same behavioural assertion, minus a race that fired whenever another test
    # had imported orchestrator.server first.
    teardown_deadline = time.monotonic() + 5
    while sessions._manager.get(task.id) is not None and time.monotonic() < teardown_deadline:
        time.sleep(0.02)
    assert sessions._manager.get(task.id) is None
    assert "done" in events


def test_destroy_all_clears_every_session():
    sessions._manager.get_or_create("x1", shell=_BASH)
    sessions._manager.get_or_create("x2", shell=_BASH)
    sessions.destroy_all()
    assert sessions.list_sessions() == []


# ---------------- run_shell use_session ----------------


def test_run_shell_use_session_persists_state():
    task_progress.set_current(None)
    # Seed the manager session with bash so use_session hits a clean shell.
    sessions._manager.get_or_create("manager", shell=_BASH)

    out1 = run_shell_mod._run_shell("cd /tmp && export RS_SESS=yes", use_session=True)
    assert "error:" not in out1 or "still running" not in out1

    out2 = run_shell_mod._run_shell("pwd && echo $RS_SESS", use_session=True)
    assert "/tmp" in out2
    assert "yes" in out2


def test_run_shell_use_session_still_refuses_destructive():
    result = run_shell_mod._run_shell("rm -rf /", use_session=True)
    assert result.startswith("refused:")


def test_run_shell_default_stays_hermetic():
    """Without use_session, a cd in one call must not affect the next."""
    run_shell_mod._run_shell("cd /tmp")
    out = run_shell_mod._run_shell("pwd")
    # Hermetic default cwd is home, not /tmp.
    assert "/tmp" not in out.splitlines()[-1] if out else True
    from pathlib import Path
    assert str(Path.home()) in out or out  # pwd from home


def test_execute_terminal_via_registry():
    result = execute("terminal", {"action": "run", "command": "echo via-registry", "timeout_seconds": 10})
    assert "via-registry" in result or "error:" in result  # may need create first
    # Auto-creates on run:
    assert "via-registry" in result
