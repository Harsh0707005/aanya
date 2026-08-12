"""Hermetic tests for the meetings tool.

Covers each concrete request, every action, chunk-offset logic, state-file
lifecycle, and a scratch DB round-trip when DATABASE_URL is usable. Recording
hardware paths are stubbed — setup still verifies ffmpeg + Swift helper compile.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools import meetings as m


@pytest.fixture
def meetings_home(tmp_path, monkeypatch):
    home = tmp_path / "meetings"
    home.mkdir()
    monkeypatch.setenv("AANYA_MEETINGS_DIR", str(home))
    return home


def _parse(raw: str) -> dict:
    assert not raw.startswith("error:"), raw
    assert not raw.startswith("refused:"), raw
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_offset_segments_shifts_timestamps():
    segs = [
        {"start": 0.0, "end": 1.5, "text": "hello"},
        {"start": 2.0, "end": 3.0, "text": "world"},
    ]
    out = m._offset_segments(segs, 900.0)
    assert out[0]["start"] == 900.0
    assert out[0]["end"] == 901.5
    assert out[1]["start"] == 902.0
    assert out[0]["text"] == "hello"
    # original untouched
    assert segs[0]["start"] == 0.0


def test_plan_chunk_windows_covers_duration():
    windows = m._plan_chunk_windows(3700, chunk_seconds=900)
    assert windows[0] == (0.0, 900.0)
    assert windows[-1][1] == 3700
    # no gaps / overlaps
    for i in range(1, len(windows)):
        assert windows[i][0] == windows[i - 1][1]


def test_state_file_create_read_clear(meetings_home):
    assert m._read_active() is None
    state = {
        "id": "mtg_test",
        "title": "Meeting with Ryan",
        "status": "recording",
        "started_at": "2026-08-13T10:00:00+05:30",
        "mic_pid": 111,
        "system_pid": 222,
    }
    m._write_active(state)
    loaded = m._read_active()
    assert loaded is not None
    assert loaded["id"] == "mtg_test"
    assert loaded["title"] == "Meeting with Ryan"
    assert (meetings_home / "active_meeting.json").is_file()
    m._clear_active()
    assert m._read_active() is None
    assert not (meetings_home / "active_meeting.json").is_file()


# ---------------------------------------------------------------------------
# Concrete requests
# ---------------------------------------------------------------------------


def test_concrete_start_meeting_with_ryan(meetings_home, monkeypatch):
    """Concrete request 1: Start a meeting with Ryan."""
    monkeypatch.setattr(m, "_blackhole_installed", lambda: True)
    monkeypatch.setattr(m, "_helper_ok", lambda: True)
    monkeypatch.setattr(m, "_pick_mic_name", lambda: "MacBook Air Microphone")
    monkeypatch.setattr(m, "_pick_blackhole_name", lambda: "BlackHole 2ch")

    def fake_helper(*args, **kwargs):
        cmd = args[0] if args else ""
        # _helper_cmd passes argv pieces positionally after self... actually
        # signature is _helper_cmd(*args) so first is subcommand.
        proc = MagicMock()
        proc.returncode = 0
        if cmd == "get-default":
            proc.stdout = "BuiltInSpeakerDevice\n"
        elif cmd == "list":
            proc.stdout = (
                "BlackHole 2ch\tbh-uid-1\n"
                "MacBook Air Speakers\tBuiltInSpeakerDevice\n"
            )
        elif cmd == "create-multi":
            proc.stdout = "aanya.meeting.multi.test\n"
        else:
            proc.stdout = "ok\n"
        proc.stderr = ""
        return proc

    monkeypatch.setattr(m, "_helper_cmd", fake_helper)

    class FakePopen:
        def __init__(self, *a, **k):
            self.pid = 4242 + id(self) % 1000
            self._alive = True

        def poll(self):
            return None

    monkeypatch.setattr(m, "_start_ffmpeg_capture", lambda *a, **k: FakePopen())
    monkeypatch.setattr(m, "_connect", lambda: None)  # DB optional at start
    monkeypatch.setattr(m, "_db_insert", lambda record: None)

    raw = m._meetings(action="start", title="Meeting with Ryan", participants=["Ryan"])
    data = _parse(raw)
    assert data["status"] == "recording"
    assert data["title"] == "Meeting with Ryan"
    assert data["participants"] == ["Ryan"]
    assert "id" in data
    active = m._read_active()
    assert active is not None
    assert active["title"] == "Meeting with Ryan"
    assert active["participants"] == ["Ryan"]


def test_concrete_stop_and_transcribe(meetings_home, monkeypatch):
    """Concrete request 2: Stop the meeting and transcribe it."""
    started = datetime.now(timezone.utc) - timedelta(minutes=5)
    raw_dir = meetings_home / "raw" / "mtg_stop_test"
    raw_dir.mkdir(parents=True)
    (raw_dir / "mic.wav").write_bytes(b"RIFF....")  # placeholder; merge mocked
    (raw_dir / "system.wav").write_bytes(b"RIFF....")

    m._write_active({
        "id": "mtg_stop_test",
        "title": "Meeting with Ryan",
        "participants": ["Ryan"],
        "notes": "",
        "started_at": started.isoformat(),
        "raw_dir": str(raw_dir),
        "mic_path": str(raw_dir / "mic.wav"),
        "system_path": str(raw_dir / "system.wav"),
        "mic_pid": 999001,
        "system_pid": 999002,
        "previous_output_uid": "BuiltInSpeakerDevice",
        "multi_output_uid": "aanya.meeting.multi.test",
        "status": "recording",
    })

    monkeypatch.setattr(m, "_kill_pid", lambda pid: None)
    monkeypatch.setattr(m, "_wait_files_flush", lambda paths, seconds=2.0: None)
    monkeypatch.setattr(m, "_helper_cmd", lambda *a, **k: MagicMock(returncode=0, stdout="ok\n", stderr=""))
    monkeypatch.setattr(m, "_merge_wavs", lambda mic, system, out: (out.write_bytes(b"merged"), None)[1])
    monkeypatch.setattr(
        m,
        "_transcribe_merged",
        lambda merged, cancel_event=None: (
            "Ryan discussed the roadmap.",
            [{"start": 0.0, "end": 2.0, "text": "Ryan discussed the roadmap."}],
        ),
    )
    monkeypatch.setattr(
        m,
        "_analyze_transcript",
        lambda transcript, title_hint="", participants_hint=None: {
            "title": title_hint or "Meeting with Ryan",
            "participants": participants_hint or ["Ryan"],
            "summary": "Discussed the roadmap.",
            "key_topics": ["roadmap"],
            "decisions": ["Ship next week"],
            "action_items": [{"text": "Update tickets", "owner": "Ryan"}],
        },
    )
    stored = {}

    def fake_insert(record):
        stored["record"] = dict(record)
        return None

    monkeypatch.setattr(m, "_db_insert", fake_insert)

    raw = m._meetings(action="stop")
    data = _parse(raw)
    assert data["id"] == "mtg_stop_test"
    assert data["status"] == "done"
    assert "roadmap" in (data.get("summary") or "").lower() or "roadmap" in data.get("topics", [])
    assert data["transcript"]
    assert m._read_active() is None
    assert stored["record"]["status"] == "done"


def test_concrete_search_npc_system(meetings_home, monkeypatch):
    """Concrete request 3: What did we discuss in the meeting about the NPC system?"""
    monkeypatch.setattr(
        m,
        "_db_search",
        lambda query, limit=20: [
            {
                "id": "mtg_npc",
                "title": "Game design sync",
                "started_at": "2026-08-10T14:00:00+00:00",
                "summary": "Covered NPC system behavior and patrol paths.",
                "transcript": "We discussed the NPC system pathfinding and aggro ranges.",
                "participants": ["Alex"],
            }
        ],
    )
    raw = m._meetings(action="search", query="NPC system")
    data = _parse(raw)
    assert data["count"] >= 1
    assert data["matches"][0]["id"] == "mtg_npc"
    assert "NPC" in data["matches"][0]["snippet"] or "npc" in data["matches"][0]["snippet"].lower()


def test_concrete_list_meetings_from_last_week(meetings_home, monkeypatch):
    """Concrete request 4: List my meetings from last week."""
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=7)
    captured = {}

    def fake_list(limit=20, start_date=None, end_date=None):
        captured["start_date"] = start_date
        captured["end_date"] = end_date
        captured["limit"] = limit
        return [
            {
                "id": "mtg_1",
                "title": "Standup",
                "started_at": f"{start.isoformat()}T10:00:00+00:00",
                "ended_at": f"{start.isoformat()}T10:30:00+00:00",
                "duration_seconds": 1800,
                "summary": "Weekly standup notes go here and are long enough.",
                "status": "done",
                "participants": [],
            }
        ]

    monkeypatch.setattr(m, "_db_list", fake_list)
    raw = m._meetings(
        action="list",
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        limit=20,
    )
    data = _parse(raw)
    assert captured["start_date"] == start.isoformat()
    assert captured["end_date"] == end.isoformat()
    assert data["count"] == 1
    assert data["meetings"][0]["title"] == "Standup"
    assert "summary_preview" in data["meetings"][0]


# ---------------------------------------------------------------------------
# Additional actions (comprehensive coverage)
# ---------------------------------------------------------------------------


def test_action_status_idle(meetings_home):
    raw = m._meetings(action="status")
    data = _parse(raw)
    assert data["recording"] is False


def test_action_status_recording(meetings_home, monkeypatch):
    m._write_active({
        "id": "mtg_live",
        "title": "Live",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "mic_pid": os.getpid(),  # this process is alive
        "system_pid": os.getpid(),
        "mic_path": str(meetings_home / "raw" / "x" / "mic.wav"),
        "system_path": str(meetings_home / "raw" / "x" / "system.wav"),
        "status": "recording",
        "participants": [],
    })
    raw = m._meetings(action="status")
    data = _parse(raw)
    assert data["recording"] is True
    assert data["id"] == "mtg_live"
    assert data["mic_alive"] is True


def test_action_get_by_id(meetings_home, monkeypatch):
    monkeypatch.setattr(
        m,
        "_db_get",
        lambda mid: {
            "id": mid,
            "title": "Design review",
            "summary": "Full summary",
            "transcript": "Hello",
            "topics": ["design"],
            "decisions": [],
            "action_items": [],
            "segments": [],
            "participants": ["Sam"],
            "started_at": "2026-08-01T12:00:00+00:00",
            "ended_at": "2026-08-01T13:00:00+00:00",
            "duration_seconds": 3600,
            "status": "done",
            "notes": "",
            "error": None,
            "raw_dir": None,
            "created_at": "2026-08-01T13:01:00+00:00",
        },
    )
    raw = m._meetings(action="get", meeting_id="mtg_abc")
    data = _parse(raw)
    assert data["id"] == "mtg_abc"
    assert data["title"] == "Design review"
    assert data["transcript"] == "Hello"


def test_action_get_by_fuzzy_title(meetings_home, monkeypatch):
    monkeypatch.setattr(
        m,
        "_db_find_by_title",
        lambda needle: [
            {
                "id": "mtg_npc",
                "title": "NPC system planning",
                "summary": "s",
                "transcript": "t",
                "topics": [],
                "decisions": [],
                "action_items": [],
                "segments": [],
                "participants": [],
                "started_at": "2026-08-10T00:00:00+00:00",
                "ended_at": None,
                "duration_seconds": None,
                "status": "done",
                "notes": "",
                "error": None,
                "raw_dir": None,
                "created_at": None,
            }
        ],
    )
    raw = m._meetings(action="get", title="NPC system")
    data = _parse(raw)
    assert data["id"] == "mtg_npc"


def test_action_delete(meetings_home, monkeypatch):
    monkeypatch.setattr(m, "_db_delete", lambda mid: None)
    raw = m._meetings(action="delete", meeting_id="mtg_gone")
    data = _parse(raw)
    assert data["deleted"] == "mtg_gone"


def test_action_process_retries_failed(meetings_home, monkeypatch):
    raw_dir = meetings_home / "raw" / "mtg_retry"
    raw_dir.mkdir(parents=True)
    (raw_dir / "mic.wav").write_bytes(b"x")
    (raw_dir / "system.wav").write_bytes(b"y")
    monkeypatch.setattr(
        m,
        "_db_get",
        lambda mid: {
            "id": mid,
            "title": "Retry me",
            "participants": [],
            "notes": "",
            "started_at": "2026-08-13T01:00:00+00:00",
            "ended_at": "2026-08-13T01:30:00+00:00",
            "raw_dir": str(raw_dir),
            "status": "failed",
            "error": "previous boom",
        },
    )
    monkeypatch.setattr(m, "_merge_wavs", lambda mic, system, out: (out.write_bytes(b"m"), None)[1])
    monkeypatch.setattr(
        m, "_transcribe_merged",
        lambda merged, cancel_event=None: ("hello", [{"start": 0, "end": 1, "text": "hello"}]),
    )
    monkeypatch.setattr(
        m, "_analyze_transcript",
        lambda *a, **k: {
            "title": "Retry me",
            "participants": [],
            "summary": "ok",
            "key_topics": [],
            "decisions": [],
            "action_items": [],
        },
    )
    monkeypatch.setattr(m, "_db_insert", lambda record: None)
    raw = m._meetings(action="process", meeting_id="mtg_retry")
    data = _parse(raw)
    assert data["status"] == "done"
    assert data["transcript"] == "hello"


def test_start_refuses_when_already_recording(meetings_home):
    m._write_active({
        "id": "mtg_old",
        "title": "Already going",
        "status": "recording",
        "started_at": datetime.now(timezone.utc).isoformat(),
    })
    raw = m._meetings(action="start", title="New one")
    assert raw.startswith("refused:")
    assert "mtg_old" in raw


def test_unknown_action():
    raw = m._meetings(action="explode")
    assert raw.startswith("error:")
    assert "unknown action" in raw


def test_search_requires_query():
    raw = m._meetings(action="search", query="")
    assert raw.startswith("error:")


# ---------------------------------------------------------------------------
# Setup: ffmpeg present + Swift helper compiles
# ---------------------------------------------------------------------------


def test_setup_compiles_helper_and_checks_ffmpeg(meetings_home, monkeypatch):
    # Avoid mutating the real machine: stub BlackHole + brew + DB.
    monkeypatch.setattr(m, "_blackhole_installed", lambda: True)
    monkeypatch.setattr(m, "_blackhole_pkg_present", lambda: True)

    class FakeConn:
        def close(self):
            pass

    monkeypatch.setattr(m, "_connect", lambda: FakeConn())

    # Force recompile into the temp home
    if m._helper_path().exists():
        m._helper_path().unlink()

    raw = m._meetings(action="setup")
    data = _parse(raw)
    assert data["ok"] is True
    # ffmpeg should be present on this Mac (verified in environment)
    ffmpeg_steps = [s for s in data["steps"] if "ffmpeg" in s]
    assert ffmpeg_steps, data
    assert m._helper_ok(), "Swift audio_router should have compiled"
    # Smoke-run the helper
    proc = m._helper_cmd("list")
    assert proc.returncode == 0


def test_setup_skips_blackhole_install_without_passwordless_sudo(meetings_home, monkeypatch):
    """Must NOT invoke brew cask install when sudo would prompt for a password."""
    monkeypatch.setattr(m, "_blackhole_installed", lambda: False)
    monkeypatch.setattr(m, "_blackhole_pkg_present", lambda: False)
    monkeypatch.setattr(m, "_passwordless_sudo_ok", lambda: False)
    monkeypatch.setattr(m, "_helper_ok", lambda: True)
    monkeypatch.setattr(m, "_connect", lambda: None)

    called: list[list[str]] = []

    def fake_run(cmd, *, timeout=60, check=False):
        called.append(list(cmd))
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = ""
        proc.stderr = ""
        return proc

    monkeypatch.setattr(m, "_run", fake_run)

    raw = m._meetings(action="setup")
    data = json.loads(raw)
    assert data["ok"] is False
    bh_steps = [
        s for s in data["steps"]
        if s.get("blackhole") == "missing_needs_admin" or "blackhole" in s
    ]
    assert any(s.get("blackhole") == "missing_needs_admin" for s in bh_steps), data["steps"]
    assert any(
        s.get("manual_command") == "brew install --cask blackhole-2ch" for s in bh_steps
    )
    # Never attempted the cask install (would hang on sudo).
    assert not any(
        "blackhole-2ch" in c or (len(c) >= 2 and c[1] == "install" and "--cask" in c)
        for c in called
    )


def test_run_always_passes_stdin_devnull_and_timeout(monkeypatch):
    """Guard against interactive hangs: every _run uses DEVNULL stdin + timeout."""
    captured = {}

    def fake_subprocess_run(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = ""
        proc.stderr = ""
        return proc

    monkeypatch.setattr(m.subprocess, "run", fake_subprocess_run)
    m._run(["echo", "hi"], timeout=12)
    assert captured["kwargs"]["stdin"] is m.subprocess.DEVNULL
    assert captured["kwargs"]["timeout"] == 12
    assert captured["kwargs"]["capture_output"] is True


def test_passwordless_sudo_uses_sudo_n(monkeypatch):
    seen = {}

    def fake_run(cmd, *, timeout=60, check=False):
        seen["cmd"] = list(cmd)
        seen["timeout"] = timeout
        proc = MagicMock()
        proc.returncode = 1
        proc.stdout = ""
        proc.stderr = "sudo: a password is required"
        return proc

    monkeypatch.setattr(m, "_run", fake_run)
    assert m._passwordless_sudo_ok() is False
    assert seen["cmd"][:2] == ["sudo", "-n"]
    assert "true" in seen["cmd"]


# ---------------------------------------------------------------------------
# DB insert / fetch / search round-trip (real Postgres when available)
# ---------------------------------------------------------------------------


def _db_usable() -> bool:
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not dsn:
        return False
    try:
        import psycopg
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db_usable(), reason="DATABASE_URL not usable")


@requires_db
def test_db_insert_fetch_search_roundtrip(meetings_home):
    mid = f"mtg_test_{os.getpid()}_{datetime.now(timezone.utc).strftime('%H%M%S%f')}"
    started = datetime.now(timezone.utc) - timedelta(hours=1)
    ended = datetime.now(timezone.utc)
    record = {
        "id": mid,
        "title": "NPC system deep dive",
        "started_at": started,
        "ended_at": ended,
        "duration_seconds": 3600,
        "summary": "We planned the NPC system patrol AI.",
        "topics": ["NPC system", "patrol"],
        "decisions": ["Use behavior trees"],
        "action_items": [{"text": "Prototype patrol", "owner": "Alex"}],
        "transcript": "Alex: let's talk about the NPC system pathfinding next.",
        "segments": [{"start": 0, "end": 5, "text": "let's talk about the NPC system"}],
        "participants": ["Alex"],
        "notes": "",
        "status": "done",
        "error": None,
        "raw_dir": None,
    }
    try:
        err = m._db_insert(record)
        assert err is None, err
        got = m._db_get(mid)
        assert isinstance(got, dict)
        assert got["id"] == mid
        assert got["title"] == "NPC system deep dive"
        assert "NPC system" in (got.get("transcript") or "")

        hits = m._db_search("NPC system")
        assert isinstance(hits, list)
        assert any(h["id"] == mid for h in hits)

        listed = m._db_list(limit=50, start_date=(started - timedelta(days=1)).isoformat())
        assert isinstance(listed, list)
        assert any(h["id"] == mid for h in listed)
    finally:
        m._db_delete(mid)
