"""A watcher-triggered exchange must be attributed correctly when replayed
into context — same treatment as a scheduled job or an ordinary background
task (see memory/history.py's _exchanges_to_messages / recent_work), not
mistaken for something the user actually said.
"""

from orchestrator.memory import history


def test_watcher_source_is_replayed_as_an_attributed_note():
    exchanges = [
        {
            "source": "watcher:7:boss's emails",
            "query": "A watcher you set up ('boss's emails', type 'gmail_imap') just fired...",
            "response": "Summarized the new email — no action needed.",
            "actions": None,
        }
    ]
    messages = history._exchanges_to_messages(exchanges)
    assert len(messages) == 1
    assert messages[0].role == "assistant"
    assert "Watcher-triggered task" in messages[0].content
    assert "boss's emails" in messages[0].content
    assert "Summarized the new email" in messages[0].content


def test_watcher_source_still_distinct_from_schedule_and_task():
    exchanges = [
        {"source": "watcher:1:w", "query": "q", "response": "r", "actions": None},
        {"source": "schedule:2:s", "query": "q", "response": "r", "actions": None},
        {"source": "task:3:t", "query": "q", "response": "r", "actions": None},
    ]
    messages = history._exchanges_to_messages(exchanges)
    kinds = [m.content.split("'")[0].strip("[ ") for m in messages]
    assert kinds == ["Watcher-triggered task", "Scheduled task", "Background task"]


def test_recent_work_labels_watcher_source(monkeypatch):
    import datetime

    now = datetime.datetime.now(datetime.timezone.utc)
    monkeypatch.setattr(
        history.store,
        "recent_work",
        lambda limit, within_hours: [{"source": "watcher:1:my watcher", "query": "", "created_at": now}],
    )
    text = history.recent_work()
    assert "watcher-triggered task" in text
    assert "my watcher" in text
