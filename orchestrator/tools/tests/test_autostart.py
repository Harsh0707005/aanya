"""Tests for the login-autostart LaunchAgent.

launchd inherits nothing from the shell, so the parts worth guarding are the
ones that silently break a job which works fine by hand: a PATH that can't find
the coding agents, a working directory that can't find .env, and the
TCC-protected-folder trap that stops the process before Python even starts.
"""

import sys
from pathlib import Path

import pytest

from orchestrator import autostart


def test_plist_points_at_the_installed_entry_point():
    plist = autostart._plist()
    assert plist["ProgramArguments"][0].endswith("aanya-voice")
    assert plist["Label"] == autostart.LABEL


def test_working_directory_is_the_repo_so_dotenv_resolves():
    """Without this, python-dotenv looks in / and every API key is missing."""
    assert Path(autostart._plist()["WorkingDirectory"]).is_dir()
    assert (Path(autostart._plist()["WorkingDirectory"]) / "pyproject.toml").exists()


def test_path_includes_the_venv_and_real_tool_locations():
    """launchd's default PATH finds none of these; a job that works by hand
    would fail to run cursor_agent under launchd."""
    import shutil

    path = autostart._plist()["EnvironmentVariables"]["PATH"]
    assert str(Path(sys.executable).parent) in path
    for tool in ("git", "cursor-agent", "claude"):
        found = shutil.which(tool)
        if found:
            assert str(Path(found).parent) in path, f"{tool} dir missing from PATH"


def test_restarts_on_crash_but_not_on_clean_exit():
    """KeepAlive=True would make a deliberate quit impossible."""
    assert autostart._plist()["KeepAlive"] == {"SuccessfulExit": False}


def test_runs_in_the_gui_session():
    """Needed for both microphone access and for the HUD to draw."""
    plist = autostart._plist()
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert plist["RunAtLoad"] is True


def test_a_failing_job_is_throttled():
    assert autostart._plist().get("ThrottleInterval", 0) >= 10


def test_protected_location_detects_tcc_folders(monkeypatch, tmp_path):
    """~/Desktop and friends are unreadable to a launchd agent — verified
    against a real probe, so this must be flagged at install time."""
    home = tmp_path
    monkeypatch.setattr(autostart.Path, "home", staticmethod(lambda: home))

    for folder in ("Desktop", "Documents", "Downloads"):
        monkeypatch.setattr(autostart, "_REPO_ROOT", home / folder / "Projects" / "agent")
        assert autostart.protected_location() == folder

    monkeypatch.setattr(autostart, "_REPO_ROOT", home / "aanya")
    assert autostart.protected_location() is None


def test_protected_location_handles_paths_outside_home(monkeypatch, tmp_path):
    monkeypatch.setattr(autostart.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(autostart, "_REPO_ROOT", Path("/opt/aanya"))
    assert autostart.protected_location() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd is macOS-only")
def test_plist_is_serialisable():
    import plistlib

    assert plistlib.dumps(autostart._plist())
