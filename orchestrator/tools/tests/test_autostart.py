"""Tests for the login-item autostart.

A background launchd agent runs fine but is DEAF — macOS hands it silence
instead of microphone audio (measured: 0.0 RMS vs 639.7 from a Terminal-hosted
process) and will not prompt for a bare binary. So autostart works by writing a
launcher that gets started as a login item, hosted by Terminal, which already
holds the grant. These tests guard the launcher's contents, since a login shell
gives it almost nothing.
"""

import os
import sys
from pathlib import Path

from orchestrator import autostart


def test_launcher_pins_a_path_that_can_find_the_tools():
    """A login shell may not have cursor-agent or git on PATH; without this the
    coding agents fail only when started this way."""
    import shutil

    script = autostart._launcher_script()
    assert str(Path(sys.executable).parent) in script
    for tool in ("git", "cursor-agent", "claude"):
        found = shutil.which(tool)
        if found:
            assert str(Path(found).parent) in script, f"{tool} dir missing from PATH"


def test_launcher_runs_from_the_repo_so_dotenv_resolves():
    """Without the cd, python-dotenv looks elsewhere and every API key is
    silently missing."""
    script = autostart._launcher_script()
    assert f'cd "{autostart._REPO_ROOT}"' in script
    assert (autostart._REPO_ROOT / "pyproject.toml").exists()


def test_launcher_refuses_to_start_a_second_copy():
    """Two instances fight over the microphone."""
    script = autostart._launcher_script()
    assert "pgrep" in script and "aanya-voice" in script


def test_launcher_execs_the_installed_entry_point():
    assert str(autostart._venv_bin() / "aanya-voice") in autostart._launcher_script()


def test_launcher_captures_a_log():
    """Started from a login item there is no terminal to watch, so the log is
    the only way to see what happened."""
    script = autostart._launcher_script()
    assert str(autostart._LOG_PATH) in script


def test_launcher_is_a_runnable_shell_script():
    assert autostart._launcher_script().startswith("#!/bin/bash")


# ---------------- PATH linking ----------------

def test_link_creates_symlinks_into_a_path_directory(monkeypatch, tmp_path):
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    for name in ("aanya", "aanya-voice", "aanya-autostart"):
        (venv_bin / name).write_text("#!/bin/sh\n")
    target = tmp_path / "local" / "bin"
    target.mkdir(parents=True)

    monkeypatch.setattr(autostart, "_venv_bin", lambda: venv_bin)
    assert autostart.link(target) == 0
    for name in ("aanya", "aanya-voice", "aanya-autostart"):
        link = target / name
        assert link.is_symlink(), name
        # Points INTO the venv, so upgrading needs no relinking.
        assert link.resolve() == (venv_bin / name).resolve()


def test_link_only_takes_aanya_commands(monkeypatch, tmp_path):
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    for name in ("aanya", "pip", "python"):
        (venv_bin / name).write_text("")
    target = tmp_path / "bin"
    target.mkdir()

    monkeypatch.setattr(autostart, "_venv_bin", lambda: venv_bin)
    autostart.link(target)
    assert {p.name for p in target.iterdir()} == {"aanya"}


def test_link_refreshes_a_stale_symlink(monkeypatch, tmp_path):
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "aanya").write_text("")
    target = tmp_path / "bin"
    target.mkdir()
    (target / "aanya").symlink_to(tmp_path / "somewhere" / "old")

    monkeypatch.setattr(autostart, "_venv_bin", lambda: venv_bin)
    autostart.link(target)
    assert (target / "aanya").resolve() == (venv_bin / "aanya").resolve()


def test_link_never_clobbers_a_real_file(monkeypatch, tmp_path):
    """Someone else's binary of the same name must survive untouched."""
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "aanya").write_text("new")
    target = tmp_path / "bin"
    target.mkdir()
    (target / "aanya").write_text("PRECIOUS")

    monkeypatch.setattr(autostart, "_venv_bin", lambda: venv_bin)
    autostart.link(target)
    assert (target / "aanya").read_text() == "PRECIOUS"
    assert not (target / "aanya").is_symlink()
