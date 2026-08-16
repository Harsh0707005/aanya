"""Tests for HUD/session persistence across aanya-reload restarts."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from orchestrator import reload_session as RS
from orchestrator import reloader as R


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(RS, "STATE_DIR", tmp_path)
    monkeypatch.setattr(RS, "STATE_PATH", tmp_path / "reload_session.json")
    monkeypatch.delenv("AANYA_IS_RELOAD", raising=False)
    RS._reset_for_tests()
    yield
    RS._reset_for_tests()
    monkeypatch.delenv("AANYA_IS_RELOAD", raising=False)


def test_cold_start_discards_leftover_snapshot_and_starts_fresh():
    RS.STATE_PATH.write_text(
        json.dumps({
            "session_id": "old-session",
            "conversation_id": "old-conv",
            "turns": [{"role": "you", "text": "hi"}, {"role": "aanya", "text": "hello"}],
        })
    )
    restored = RS.begin_or_restore()
    assert restored is None
    assert not RS.STATE_PATH.exists()
    assert RS.session_id() is not None
    assert RS.session_id() != "old-session"
    assert RS.conversation_id() is None
    assert RS.turns() == []


def test_reload_restores_session_turns_and_consumes_snapshot(monkeypatch):
    RS.STATE_PATH.write_text(
        json.dumps({
            "session_id": "sess-1",
            "conversation_id": "conv-9",
            "turns": [
                {"role": "you", "text": "what time is it"},
                {"role": "aanya", "text": "It's three."},
            ],
            "pill_origin": [10.5, 20.0],
        })
    )
    monkeypatch.setenv("AANYA_IS_RELOAD", "1")
    restored = RS.begin_or_restore()
    assert restored is not None
    assert restored["session_id"] == "sess-1"
    assert restored["conversation_id"] == "conv-9"
    assert restored["turns"] == [
        {"role": "you", "text": "what time is it"},
        {"role": "aanya", "text": "It's three."},
    ]
    assert restored["pill_origin"] == [10.5, 20.0]
    assert RS.session_id() == "sess-1"
    assert RS.conversation_id() == "conv-9"
    assert RS.turns() == [
        ("you", "what time is it"),
        ("aanya", "It's three."),
    ]
    # Snapshot consumed; flag cleared so nested processes don't re-restore.
    assert not RS.STATE_PATH.exists()
    assert "AANYA_IS_RELOAD" not in os.environ


def test_note_turn_persists_snapshot_for_next_reload():
    RS.begin_or_restore()
    sid = RS.session_id()
    RS.set_conversation_id("c-1")
    RS.note_turn("you", "hello")
    RS.note_turn("aanya", "hi there")
    assert RS.STATE_PATH.exists()
    data = json.loads(RS.STATE_PATH.read_text())
    assert data["session_id"] == sid
    assert data["conversation_id"] == "c-1"
    assert data["turns"] == [
        {"role": "you", "text": "hello"},
        {"role": "aanya", "text": "hi there"},
    ]


def test_corrupt_snapshot_on_reload_falls_back_to_fresh(monkeypatch):
    RS.STATE_PATH.write_text("not json {{{")
    monkeypatch.setenv("AANYA_IS_RELOAD", "1")
    restored = RS.begin_or_restore()
    assert restored is None
    assert RS.session_id() is not None
    assert RS.turns() == []
    assert not RS.STATE_PATH.exists()


def test_start_child_sets_reload_env_only_when_is_reload(tmp_path: Path, monkeypatch):
    """Reloader must tell the child it's a reload — and only then."""
    monkeypatch.delenv("AANYA_IS_RELOAD", raising=False)
    probe = tmp_path / "probe_env.py"
    out = tmp_path / "env_out.txt"
    probe.write_text(
        "import os, pathlib\n"
        f"pathlib.Path({str(out)!r}).write_text(\n"
        "    os.environ.get('AANYA_IS_RELOAD', '') + '\\n'\n"
        ")\n"
    )
    # Even if the parent has the flag, a cold start must not pass it through.
    monkeypatch.setenv("AANYA_IS_RELOAD", "1")
    proc = R.start_child([sys.executable, str(probe)], is_reload=False)
    proc.wait(timeout=5)
    assert out.read_text().strip() == ""

    out.unlink(missing_ok=True)
    proc = R.start_child([sys.executable, str(probe)], is_reload=True)
    proc.wait(timeout=5)
    assert out.read_text().strip() == "1"


def test_reload_session_survives_a_real_reloader_restart(tmp_path: Path):
    """Full round trip, not just env-var passing: a real ``run_reloader``
    supervising a real child process that itself uses ``reload_session`` to
    persist HUD/conversation turns, kill it on a real file change, and
    confirm the respawned child actually restores them — covering the gap no
    prior test closed (test_reloader.py only checked the env flag arrives;
    the reload_session unit tests never went through a real restart)."""
    import subprocess

    (tmp_path / "marker.py").write_text("# watch me\n")
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    busy_dir = tmp_path / "busy"
    busy_dir.mkdir()
    log = tmp_path / "starts.log"

    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "log = Path(sys.argv[1])\n"
        "repo = sys.argv[2]\n"
        "sys.path.insert(0, repo)\n"
        "from orchestrator import reload_session as RS\n"
        "restored = RS.begin_or_restore()\n"
        "with log.open('a') as f:\n"
        "    if restored:\n"
        "        f.write('restored:' + json.dumps(restored) + '\\n')\n"
        "    else:\n"
        "        RS.set_conversation_id('conv-abc')\n"
        "        RS.note_turn('you', 'hello turn 1')\n"
        "        RS.note_turn('aanya', 'hi there turn 1')\n"
        "        f.write('cold\\n')\n"
        "    f.flush()\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )

    driver = tmp_path / "drive_reloader.py"
    driver.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from orchestrator import reloader as R\n"
        "R._BUSY_MARKER_DIR = Path(sys.argv[4])\n"
        "raise SystemExit(R.run_reloader(\n"
        "    [sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[5]],\n"
        "    watch_root=Path(sys.argv[6]),\n"
        "    debounce_s=0.1, poll_s=0.05, crash_window_s=0.3,\n"
        "    defer_log_interval_s=100.0,\n"
        "))\n"
    )

    env = os.environ.copy()
    env["HOME"] = str(fake_home)  # isolate from the real ~/.aanya

    proc = subprocess.Popen(
        [
            sys.executable, str(driver),
            sys.executable, str(child_script), str(log),
            str(busy_dir), str(R._REPO_ROOT), str(tmp_path),
        ],
        cwd=str(R._REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.time() + 8
        while time.time() < deadline and not (log.exists() and log.read_text().strip()):
            time.sleep(0.05)
        assert log.exists(), "child never started"
        assert log.read_text().splitlines() == ["cold"]

        state_file = fake_home / ".aanya" / "reload_session.json"
        assert state_file.exists()
        snapshot = json.loads(state_file.read_text())
        assert snapshot["turns"] == [
            {"role": "you", "text": "hello turn 1"},
            {"role": "aanya", "text": "hi there turn 1"},
        ]

        time.sleep(0.2)
        (tmp_path / "marker.py").write_text("# changed\n")

        deadline = time.time() + 10
        while time.time() < deadline:
            if log.exists() and len(log.read_text().splitlines()) >= 2:
                break
            time.sleep(0.05)
        lines = log.read_text().splitlines()
        assert len(lines) == 2, f"expected 2 starts, got {lines!r}"
        assert lines[0] == "cold"
        assert lines[1].startswith("restored:"), (
            f"respawned child did not restore prior state: {lines!r}"
        )
        restored = json.loads(lines[1][len("restored:"):])
        assert restored["conversation_id"] == "conv-abc"
        assert restored["turns"] == [
            {"role": "you", "text": "hello turn 1"},
            {"role": "aanya", "text": "hi there turn 1"},
        ]
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_reloader_passes_is_reload_after_file_change_kill(tmp_path: Path):
    """End-to-end: first spawn has no flag; after a watched-file kill, the
    next spawn sees AANYA_IS_RELOAD=1."""
    (tmp_path / "marker.py").write_text("# watch me\n")
    busy_dir = tmp_path / "busy"
    busy_dir.mkdir()
    log = tmp_path / "starts.log"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import os, pathlib, sys, time\n"
        "log = pathlib.Path(sys.argv[1])\n"
        "with log.open('a') as f:\n"
        "    f.write(os.environ.get('AANYA_IS_RELOAD', '0') + '\\n')\n"
        "    f.flush()\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )

    driver = tmp_path / "drive_reloader.py"
    driver.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from orchestrator import reloader as R\n"
        "R._BUSY_MARKER_DIR = Path(sys.argv[5])\n"
        "raise SystemExit(R.run_reloader(\n"
        "    [sys.argv[1], sys.argv[2], sys.argv[3]],\n"
        "    watch_root=Path(sys.argv[4]),\n"
        "    debounce_s=0.1, poll_s=0.05, crash_window_s=0.3,\n"
        "    defer_log_interval_s=100.0,\n"
        "))\n"
    )

    proc = subprocess.Popen(
        [
            sys.executable, str(driver),
            sys.executable, str(child_script), str(log),
            str(tmp_path), str(busy_dir),
        ],
        cwd=str(R._REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.time() + 8
        while time.time() < deadline:
            if log.exists() and len(log.read_text().splitlines()) >= 1:
                break
            time.sleep(0.05)
        assert log.exists(), "child never started"
        assert log.read_text().splitlines()[0] == "0"

        time.sleep(0.15)
        (tmp_path / "marker.py").write_text("# changed\n")

        deadline = time.time() + 10
        while time.time() < deadline:
            if log.exists() and len(log.read_text().splitlines()) >= 2:
                break
            time.sleep(0.05)
        lines = log.read_text().splitlines()
        assert len(lines) >= 2, f"expected 2 starts, got {lines!r}"
        assert lines[0] == "0"
        assert lines[1] == "1"
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
