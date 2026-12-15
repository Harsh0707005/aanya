"""'9am' is the person's 9am, wherever the server is."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from orchestrator import user_time
from orchestrator.schedules import spec
from orchestrator.tools import schedule_task as st
from orchestrator.utils import datetime_util

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def india(monkeypatch):
    monkeypatch.setattr(user_time, "zone", lambda: IST)


def test_nine_am_is_nine_in_india(india):
    s, first = spec.build_schedule("daily", time="09:00")
    assert s["tz"] == "Asia/Kolkata" and first.utcoffset() == timedelta(hours=5, minutes=30) and first.hour == 9
    day = (datetime.now(IST) + timedelta(days=1)).strftime("%Y-%m-%d")
    _, once = spec.build_schedule("once", at=f"{day}T09:00")
    assert once.astimezone(timezone.utc).strftime("%H:%M") == "03:30"


def test_the_next_run_keeps_the_zone_it_was_made_in(monkeypatch):
    monkeypatch.setattr(user_time, "zone", lambda: None)            # the scheduler loop is nobody
    nxt = spec.compute_next_run("weekly", {"weekday": 0, "hour": 9, "minute": 0, "tz": "Asia/Kolkata"},
                                datetime(2026, 12, 16, tzinfo=timezone.utc))
    assert nxt.astimezone(timezone.utc) == datetime(2026, 12, 21, 3, 30, tzinfo=timezone.utc)


def test_a_schedule_saved_before_zones_still_runs():
    after = datetime(2026, 12, 16, 10, tzinfo=timezone.utc)
    assert spec.compute_next_run("daily", {"hour": 9, "minute": 0}, after) == datetime(2026, 12, 17, 9, tzinfo=timezone.utc)


def test_unknown_zone_is_asked_for_not_guessed(monkeypatch):
    monkeypatch.setattr(user_time, "unknown", lambda: True)
    made = []
    monkeypatch.setattr(st.store, "create", lambda *a, **k: made.append(a) or 7)
    out = st._schedule_task("Bank", "Say: call the bank.", "daily", time="09:00")
    assert out.startswith("error:") and "city" in out and not made
    monkeypatch.setattr("orchestrator.initiative.note_timezone", lambda z: None)
    assert "#7" in st._schedule_task("Bank", "Say: call the bank.", "daily", time="09:00", timezone="Asia/Kolkata")
    assert made[0][3]["tz"] == "Asia/Kolkata"
    assert "NOT known" in datetime_util.format_current_datetime_for_prompt()


def test_prompt_clock_is_theirs(india):
    assert "+05:30" in datetime_util.format_current_datetime_for_prompt()
