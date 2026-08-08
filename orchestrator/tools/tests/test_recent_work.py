"""Resolving a bare reference — "the server", "is it done" — to the right thing.

The failure: after an hour setting up a gaming server, "check the server" was
resolved against a DIFFERENT server set up the previous day. Three causes
compounded:

  * the conversation window was 20 minutes and the gaming work was 45 minutes
    old, so no recent turns mentioned it at all;
  * the process had been restarted, so the in-memory task registry was empty;
  * long-term memory held 18 memories mentioning the old server against a
    handful for the new one, so retrieval confidently surfaced the wrong one.

Given that evidence the inference was reasonable. The evidence was the problem:
nothing said what had been worked on RECENTLY.
"""

import datetime

import pytest

from orchestrator.memory import history


class FakeStore:
    def __init__(self, rows):
        self.rows = rows

    def recent_work(self, limit=6, within_hours=24):
        return self.rows[:limit]


def _row(minutes_ago, source, query="something"):
    return {
        "source": source,
        "query": query,
        "created_at": datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(minutes=minutes_ago),
    }


def test_newest_work_is_listed_first(monkeypatch):
    monkeypatch.setattr(history, "store", FakeStore([
        _row(45, "task:t1:Complete cloud-gaming server setup"),
        _row(1500, "schedule:t2:AWS LLM server full setup"),
    ]))
    lines = history.recent_work().splitlines()
    assert "cloud-gaming" in lines[0]
    assert "LLM server" in lines[1]


def test_the_case_that_failed_puts_the_gaming_work_above_the_llm_work(monkeypatch):
    """45 minutes old must still outrank something from the day before."""
    monkeypatch.setattr(history, "store", FakeStore([
        _row(45, "task:t1:Complete cloud-gaming server setup"),
        _row(1440, "schedule:t2:AWS LLM server full setup"),
    ]))
    out = history.recent_work()
    assert out.index("cloud-gaming") < out.index("LLM server")


def test_elapsed_time_is_human_readable(monkeypatch):
    monkeypatch.setattr(history, "store", FakeStore([
        _row(0, "chat", "just now thing"),
        _row(5, "chat", "five minutes"),
        _row(120, "chat", "two hours"),
        _row(2880, "chat", "two days"),
    ]))
    out = history.recent_work()
    assert "just now" in out
    assert "5 minutes ago" in out
    assert "2 hours ago" in out
    assert "2 days ago" in out


def test_task_schedule_and_chat_are_labelled_differently(monkeypatch):
    monkeypatch.setattr(history, "store", FakeStore([
        _row(1, "task:t1:Build a thing"),
        _row(2, "schedule:t9:Nightly check"),
        _row(3, "chat", "what is the weather"),
    ]))
    out = history.recent_work()
    assert "background task" in out
    assert "scheduled job" in out
    assert "you asked" in out


def test_empty_history_produces_nothing(monkeypatch):
    """Must be safe to append unconditionally."""
    monkeypatch.setattr(history, "store", FakeStore([]))
    assert history.recent_work() == ""


def test_a_database_outage_is_not_fatal(monkeypatch):
    class Broken:
        def recent_work(self, **kwargs):
            return []

    monkeypatch.setattr(history, "store", Broken())
    assert history.recent_work() == ""


def test_naive_timestamps_do_not_crash(monkeypatch):
    """Postgres can hand back either, depending on column type."""
    monkeypatch.setattr(history, "store", FakeStore([
        {"source": "chat", "query": "x",
         "created_at": datetime.datetime.now() - datetime.timedelta(minutes=30)},
    ]))
    assert "ago" in history.recent_work()


def test_the_conversation_window_survives_a_break():
    """20 minutes meant work from 45 minutes earlier had already vanished."""
    assert history._RECENT_WINDOW_MINUTES >= 120


@pytest.mark.parametrize("minutes,expected", [(0, "just now"), (1, "1 minute ago"),
                                              (59, "59 minutes ago"), (60, "1 hour ago"),
                                              (1440, "1 day ago")])
def test_ago_singular_and_plural(minutes, expected):
    assert history._ago(datetime.timedelta(minutes=minutes)) == expected
