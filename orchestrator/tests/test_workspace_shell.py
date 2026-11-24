"""workspace_shell: a shell inside a person's own server folder, in the same
sandbox the coding agents use. It must never run a confined person's command
unsandboxed."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from orchestrator import agent_sandbox, user_workspace
from orchestrator.tools import workspace_shell as ws


@pytest.fixture
def confined(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "projects").mkdir(parents=True)
    monkeypatch.setattr(user_workspace, "confined", lambda user_id=None: True)
    monkeypatch.setattr(user_workspace, "root", lambda user_id=None: root)
    monkeypatch.setattr(agent_sandbox, "agent_home", lambda user_id=None: tmp_path / "home")
    (tmp_path / "home").mkdir()
    return root


def test_no_sandbox_means_nothing_runs(confined, monkeypatch):
    monkeypatch.setattr(agent_sandbox, "available", lambda: False)
    ran = []
    monkeypatch.setattr(ws.subprocess, "Popen", lambda *a, **k: ran.append(a))
    out = ws._workspace_shell("echo hi")
    assert out.startswith("error:") and "sandbox" in out and ran == []
    monkeypatch.setattr(agent_sandbox, "available", lambda: True)
    monkeypatch.setattr(agent_sandbox, "enabled", lambda: False)
    assert ws._workspace_shell("echo hi").startswith("error:") and ran == []


def test_the_command_is_wrapped_in_the_sandbox_with_a_clean_environment(confined, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-real-secret")
    monkeypatch.setenv("CURSOR_API_KEY", "cur-real-secret")
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret")
    monkeypatch.setattr(agent_sandbox, "available", lambda: True)
    monkeypatch.setattr(agent_sandbox, "enabled", lambda: True)
    argv, env, err = ws._sandboxed("ls -la", str(confined / "projects"))
    assert err is None and argv[-3:] == ["/bin/bash", "-lc", "ls -la"]
    assert "--clearenv" in argv and "--unshare-pid" in argv
    i = argv.index("--chdir")
    assert argv[i + 1] == str(confined / "projects")
    assert ["--bind", str(confined), str(confined)] == argv[argv.index(str(confined)) - 1: argv.index(str(confined)) + 2]
    flat = " ".join(argv) + " " + " ".join(f"{k}={v}" for k, v in env.items())
    assert "secret" not in flat and "ANTHROPIC" not in flat and "CURSOR_API_KEY" not in flat
    assert "/opt/aanya" not in [a for a in argv if a.startswith("/opt/aanya")]


def test_a_folder_outside_the_workspace_is_refused(confined, monkeypatch):
    monkeypatch.setattr(agent_sandbox, "available", lambda: True)
    monkeypatch.setattr(agent_sandbox, "enabled", lambda: True)
    monkeypatch.setattr(user_workspace, "confine",
                        lambda path, default=None, user_id=None: (None, "that is outside your workspace") if path == "/etc" else (default, None))
    assert "outside your workspace" in ws._workspace_shell("ls", cwd="/etc")
    assert ws._workspace_shell("").startswith("error:")


def test_output_exit_code_and_timeout(confined, monkeypatch):
    # Stand in for bubblewrap with a plain shell, so the run/collect/kill path is real.
    monkeypatch.setattr(ws, "_sandboxed", lambda command, cwd, user_id=None: (["/bin/bash", "-c", command], None, None))
    monkeypatch.setattr(ws.agent_cgroup, "Allowance", lambda label: type("A", (), {"preexec_fn": lambda s: None, "finish": lambda s: False})())
    assert ws._workspace_shell("echo hello") == "hello"
    assert ws._workspace_shell("true") == "(no output)"
    out = ws._workspace_shell("echo bad; exit 3")
    assert out.startswith("[exit code 3]") and "bad" in out
    monkeypatch.setattr(ws, "_MAX_TIMEOUT", 900)
    out = ws._workspace_shell("echo started; sleep 30", timeout_seconds=5)
    assert out.startswith("error: timed out after 5s") and "started" in out
    long = ws._workspace_shell("python3 -c \"print('x'*60000)\"")
    assert len(long) < 21_000 and "left out" in long


def test_someone_not_confined_gets_the_ordinary_shell(monkeypatch):
    monkeypatch.setattr(user_workspace, "confined", lambda user_id=None: False)
    from orchestrator.tools import run_shell

    monkeypatch.setattr(run_shell, "_run_shell", lambda command, cwd=None, **k: f"ran {command}")
    assert ws._workspace_shell("echo hi") == "ran echo hi"


def test_the_refusal_for_a_shell_on_the_server_points_here():
    src = Path(sys.modules["orchestrator.device_routing"].__file__ if "orchestrator.device_routing" in sys.modules
               else Path(ws.__file__).parents[1] / "device_routing.py").read_text()
    assert "use workspace_shell" in src
