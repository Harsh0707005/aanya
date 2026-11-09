"""Each coding-agent run gets its own memory allowance (agent_cgroup.py).
Driven against a fake cgroup tree on disk; no real cgroups needed."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from orchestrator import agent_cgroup


def _fake_tree(tmp_path, own_rel: str, *, with_procs: bool = True):
    root = tmp_path / "cg"
    own = root / own_rel
    own.mkdir(parents=True)
    unit = own.parent if own.name == "supervisor" else own
    for d in (unit, own):
        (d / "cgroup.subtree_control").write_text("")
        (d / "cgroup.procs").write_text(str(os.getpid()) if (with_procs and d == own) else "")
    return str(root), str(own), str(unit)


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(agent_cgroup, "_unit_dir_cache", [0.0, None])
    monkeypatch.setattr(agent_cgroup, "_warned", False)
    monkeypatch.delenv("AANYA_AGENT_MEMORY_MB", raising=False)


def test_limit_from_env_and_default(fresh, monkeypatch):
    assert agent_cgroup.limit_mb() == 1536
    monkeypatch.setenv("AANYA_AGENT_MEMORY_MB", "2048")
    assert agent_cgroup.limit_mb() == 2048
    monkeypatch.setenv("AANYA_AGENT_MEMORY_MB", "0")
    assert agent_cgroup.limit_mb() == 0 and not agent_cgroup.enabled()


def test_unit_dir_with_systemd_subgroup_layout(fresh, tmp_path, monkeypatch):
    root, own, unit = _fake_tree(tmp_path, "system.slice/aanya.service/supervisor")
    monkeypatch.setattr(agent_cgroup, "_own_cgroup", lambda r=None: own)
    assert agent_cgroup.unit_dir(root, use_cache=False) == unit
    assert "+memory" in open(os.path.join(unit, "cgroup.subtree_control")).read()


def test_unit_dir_moves_itself_out_of_a_plain_delegated_cgroup(fresh, tmp_path, monkeypatch):
    """Delegate=yes without DelegateSubgroup: we sit in the unit cgroup with
    the server process, so the module makes a supervisor subgroup and moves
    itself there before enabling the memory controller for siblings."""
    root, own, unit = _fake_tree(tmp_path, "system.slice/aanya.service")
    monkeypatch.setattr(agent_cgroup, "_own_cgroup", lambda r=None: own)
    assert agent_cgroup.unit_dir(root, use_cache=False) == unit
    sup = os.path.join(unit, "supervisor")
    assert open(os.path.join(sup, "cgroup.procs")).read() == str(os.getpid())
    assert "+memory" in open(os.path.join(unit, "cgroup.subtree_control")).read()


def test_fails_open_when_the_cgroup_is_not_writable(fresh, tmp_path, monkeypatch, capsys):
    root, own, unit = _fake_tree(tmp_path, "system.slice/aanya.service/supervisor")
    # no delegation: neither the unit nor our own cgroup is writable
    os.chmod(own, 0o555)
    os.chmod(unit, 0o555)
    try:
        monkeypatch.setattr(agent_cgroup, "_own_cgroup", lambda r=None: own)
        a = agent_cgroup.Allowance("claude", root=root, mb=512)
        assert a.active is False and a.preexec_fn() is None and a.finish() is False
        assert "no memory cap" in capsys.readouterr().err
    finally:
        os.chmod(unit, 0o755)
        os.chmod(own, 0o755)


def test_allowance_creates_a_capped_group_and_cleans_up(fresh, tmp_path, monkeypatch):
    root, own, unit = _fake_tree(tmp_path, "system.slice/aanya.service/supervisor")
    monkeypatch.setattr(agent_cgroup, "_own_cgroup", lambda r=None: own)
    a = agent_cgroup.Allowance("cursor", root=root, mb=1024)
    assert a.active and a.path and os.path.basename(a.path).startswith("agent-cursor-")
    assert open(os.path.join(a.path, "memory.max")).read() == str(1024 * 1024 * 1024)
    assert open(os.path.join(a.path, "memory.swap.max")).read() == str(256 * 1024 * 1024)
    assert open(os.path.join(a.path, "memory.oom.group")).read() == "1"
    # the child moves itself in
    a.preexec()
    assert open(os.path.join(a.path, "cgroup.procs")).read() == str(os.getpid())
    # a run that was not OOM-killed: finish removes the group and reports False
    with open(os.path.join(a.path, "memory.events"), "w") as fh:
        fh.write("low 0\nhigh 3\nmax 10\noom 0\noom_kill 0\noom_group_kill 0\n")
    path = a.path
    os.remove(os.path.join(path, "cgroup.procs"))
    for n in ("memory.max", "memory.swap.max", "memory.oom.group", "memory.events"):
        os.remove(os.path.join(path, n))
    assert a.finish() is False
    assert not os.path.exists(path) and a.active is False


def test_allowance_reports_an_oom_kill(fresh, tmp_path, monkeypatch):
    root, own, unit = _fake_tree(tmp_path, "system.slice/aanya.service/supervisor")
    monkeypatch.setattr(agent_cgroup, "_own_cgroup", lambda r=None: own)
    a = agent_cgroup.Allowance("claude", root=root, mb=256)
    with open(os.path.join(a.path, "memory.events"), "w") as fh:
        fh.write("oom 1\noom_kill 2\n")
    assert a.oom_killed() is True
    # finish() reads the kill count before removing the group (a real cgroup
    # dir has no removable files, so the fake tree's leftover is expected)
    monkeypatch.setattr(agent_cgroup.time, "sleep", lambda s: None)
    assert a.finish() is True
    assert "256 MB" in a.note("claude-code")


def test_inert_off_linux_or_when_disabled(fresh, monkeypatch):
    monkeypatch.setenv("AANYA_AGENT_MEMORY_MB", "0")
    a = agent_cgroup.Allowance("claude")
    assert a.active is False and a.preexec_fn() is None and a.finish() is False


def test_preexec_fn_is_a_real_popen_hook(fresh, tmp_path, monkeypatch):
    """The hook runs in the child without breaking the exec."""
    root, own, unit = _fake_tree(tmp_path, "system.slice/aanya.service/supervisor")
    monkeypatch.setattr(agent_cgroup, "_own_cgroup", lambda r=None: own)
    a = agent_cgroup.Allowance("claude", root=root, mb=512)
    proc = subprocess.run([sys.executable, "-c", "print('hi')"], capture_output=True, text=True,
                          preexec_fn=a.preexec_fn())
    assert proc.returncode == 0 and proc.stdout.strip() == "hi"
    procs = open(os.path.join(a.path, "cgroup.procs")).read().strip()
    assert procs.isdigit() and procs != str(os.getpid())


@pytest.mark.parametrize("mod, fn, agent", [("claude_code", "_claude_code", "claude-code"),
                                            ("cursor_agent", "_cursor_agent", "cursor-agent")])
def test_agents_explain_an_out_of_memory_kill(fresh, monkeypatch, tmp_path, mod, fn, agent):
    """When the kernel kills the run for memory, the tool says so plainly
    instead of a bare exit code."""
    import importlib

    tool = importlib.import_module(f"orchestrator.tools.{mod}")
    seen: dict = {}
    real_note = agent_cgroup.Allowance.note

    class FakeAllowance:
        def __init__(self, label):
            self.mb = 1536
            seen["label"] = label

        def preexec_fn(self):
            seen["hooked"] = True
            return None

        def finish(self):
            return True

        def note(self, a):
            return real_note(self, a)  # type: ignore[arg-type]

    monkeypatch.setattr(agent_cgroup, "Allowance", FakeAllowance)
    fake = tmp_path / "bin"
    fake.mkdir()
    exe = fake / ("claude" if mod == "claude_code" else "cursor-agent")
    exe.write_text("#!/bin/sh\nkill -9 $$\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    out = getattr(tool, fn)("say hi", workspace=str(tmp_path))
    assert out.startswith("error:") and "memory allowance (1536 MB)" in out
    assert seen == {"label": "claude" if mod == "claude_code" else "cursor", "hooked": True}
