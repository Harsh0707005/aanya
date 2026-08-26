"""Conversation/thread store + history.turns_for_conversation.

Uses the real Postgres when DATABASE_URL is set (cleaned up after each test),
and verifies the best-effort degrade path by temporarily unsetting it — same
shape as other store tests in this project.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import conversations as conv
from orchestrator.logging_store import log_exchange
from orchestrator.memory import history
from orchestrator.providers.base import Message


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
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


requires_db = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


@pytest.fixture
def clean_conv():
    """Create isolated conversation rows and wipe them (plus their exchanges)
    after the test. Never touches unrelated conversations."""
    created: list[str] = []
    exchange_ids: list[int] = []

    def track_cid(cid: str | None):
        if cid:
            created.append(cid)
        return cid

    def track_ex(eid: int | None):
        if eid is not None:
            exchange_ids.append(eid)
        return eid

    yield track_cid, track_ex

    dsn = os.environ.get("DATABASE_URL")
    if not dsn or (not created and not exchange_ids):
        return
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                if exchange_ids:
                    cur.execute(
                        "DELETE FROM exchanges WHERE id = ANY(%s)",
                        (exchange_ids,),
                    )
                if created:
                    cur.execute(
                        "DELETE FROM exchanges WHERE conversation_id = ANY(%s)",
                        (created,),
                    )
                    cur.execute(
                        "DELETE FROM conversations WHERE id = ANY(%s)",
                        (created,),
                    )
            conn.commit()
    except Exception:
        pass


@requires_db
def test_create_and_list_conversation(clean_conv):
    track_cid, _ = clean_conv
    title = f"tui-test-{uuid.uuid4().hex[:8]}"
    cid = track_cid(conv.create_conversation(title, source="tui"))
    assert cid
    rows = conv.list_conversations()
    match = next((r for r in rows if r["id"] == cid), None)
    assert match is not None
    assert match["title"] == title
    assert match["kind"] == "conversation"
    assert match["message_count"] == 0


@requires_db
def test_log_exchange_writes_conversation_id_and_lists_count(clean_conv):
    track_cid, track_ex = clean_conv
    cid = track_cid(conv.create_conversation("count-me", source="tui"))
    eid = track_ex(
        log_exchange(
            provider="TestProvider",
            model="test",
            query="hello",
            response="hi there",
            source="tui",
            conversation_id=cid,
        )
    )
    assert eid is not None
    exchanges = conv.conversation_exchanges(cid)
    assert len(exchanges) == 1
    assert exchanges[0]["query"] == "hello"
    assert exchanges[0]["response"] == "hi there"
    rows = conv.list_conversations()
    match = next(r for r in rows if r["id"] == cid)
    assert match["message_count"] == 1


@requires_db
def test_voice_day_group_and_upgrade(clean_conv):
    track_cid, track_ex = clean_conv
    # Plant on a far-past day so we don't steal today's real voice history when
    # upgrade_day_to_conversation claims the whole calendar day.
    import psycopg

    tz = datetime.now().astimezone().tzinfo
    past_day = datetime(1999, 3, 14, 12, 0, tzinfo=tz)
    day_start = datetime(1999, 3, 14, 0, 0, tzinfo=tz)
    day_end = datetime(1999, 3, 15, 0, 0, tzinfo=tz)
    marker = f"voice-day-{uuid.uuid4().hex[:8]}"

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute(conv._SCHEMA)
            for i, q in enumerate((f"{marker}-one", f"{marker}-two")):
                cur.execute(
                    "INSERT INTO exchanges (provider, model, query, response, created_at) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    ("TestProvider", "test", q, f"ok {i}", past_day + timedelta(minutes=i)),
                )
                track_ex(cur.fetchone()[0])
        conn.commit()

    rows = conv.list_conversations()
    day_row = next(
        (r for r in rows if r.get("kind") == "day" and r.get("id") == "day:1999-03-14"),
        None,
    )
    assert day_row is not None
    assert day_row["message_count"] >= 2
    assert "Voice ·" in day_row["title"]
    assert "Mar" in day_row["title"] and "14" in day_row["title"]

    day_ex = conv.day_exchanges(day_start, day_end)
    queries = {e["query"] for e in day_ex}
    assert f"{marker}-one" in queries
    assert f"{marker}-two" in queries

    cid = track_cid(
        conv.upgrade_day_to_conversation(
            day_start,
            day_end,
            title="Upgraded voice day",
            source="tui",
        )
    )
    assert cid
    upgraded = conv.conversation_exchanges(cid)
    upgraded_queries = {e["query"] for e in upgraded}
    assert f"{marker}-one" in upgraded_queries
    assert f"{marker}-two" in upgraded_queries

    still = conv.day_exchanges(day_start, day_end)
    still_queries = {e["query"] for e in still}
    assert f"{marker}-one" not in still_queries
    assert f"{marker}-two" not in still_queries


@requires_db
def test_turns_for_conversation_shapes_messages_and_caps(clean_conv, monkeypatch):
    track_cid, track_ex = clean_conv
    cid = track_cid(conv.create_conversation("turns-test", source="tui"))
    for i in range(3):
        track_ex(
            log_exchange(
                "TestProvider",
                "test",
                f"q{i}",
                f"a{i}",
                actions=f"tool=t{i}" if i == 1 else None,
                source="tui",
                conversation_id=cid,
            )
        )
    # A background task inside the thread becomes an attributed note, not a
    # user/assistant pair — same rule as recent_turns.
    track_ex(
        log_exchange(
            "TestProvider",
            "test",
            "bg query",
            "bg done",
            source="task:t9:background job",
            conversation_id=cid,
        )
    )

    messages = history.turns_for_conversation(cid)
    assert messages[0] == Message(role="user", content="q0")
    assert messages[1].role == "assistant" and messages[1].content == "a0"
    assert messages[2].content == "q1"
    assert "Actions I took this turn: tool=t1" in messages[3].content
    # Last entry is the attributed background note.
    assert messages[-1].role == "assistant"
    assert "Background task 'background job'" in messages[-1].content

    # Cap: only the last N exchanges are kept.
    monkeypatch.setattr(history, "_CONVERSATION_LIMIT", 2)
    capped = history.turns_for_conversation(cid)
    # 2 exchanges → at most a handful of messages; the earliest q0 is gone.
    contents = [m.content for m in capped]
    assert not any(c == "q0" for c in contents)


@requires_db
def test_set_conversation_title(clean_conv):
    track_cid, _ = clean_conv
    cid = track_cid(conv.create_conversation(conv._PLACEHOLDER_TITLE, source="tui"))
    assert conv.set_conversation_title(cid, "Renamed")
    rows = conv.list_conversations()
    match = next(r for r in rows if r["id"] == cid)
    assert match["title"] == "Renamed"


def test_title_from_query_truncates():
    assert conv.title_from_query("hello world") == "hello world"
    long = "x" * 100
    titled = conv.title_from_query(long, limit=20)
    assert len(titled) <= 20
    assert titled.endswith("…")
    assert conv.title_from_query("   ") == conv._PLACEHOLDER_TITLE


def test_title_from_first_message_text_pure():
    assert conv.title_from_first_message_text("") == conv._PLACEHOLDER_TITLE
    assert conv.title_from_first_message_text("   ") == conv._PLACEHOLDER_TITLE
    assert conv.title_from_first_message_text(None, fallback="Stored") == "Stored"
    assert conv.title_from_first_message_text("(attached files)") == conv._MEDIA_TITLE
    media = (
        "[Attached File: notes.txt]\n"
        "```\n"
        "hello\n"
        "```\n"
        "(attached files)"
    )
    assert conv.title_from_first_message_text(media) == conv._MEDIA_TITLE
    long = "word " * 20  # well over 40 chars
    titled = conv.title_from_first_message_text(long)
    assert titled.endswith("…")
    assert len(titled) <= 41


@requires_db
def test_list_title_from_first_message_overrides_stored(clean_conv):
    track_cid, track_ex = clean_conv
    cid = track_cid(conv.create_conversation("Old summary", source="tui"))
    track_ex(
        log_exchange(
            "TestProvider",
            "test",
            "Hello world, this is my first message",
            "ok",
            source="tui",
            conversation_id=cid,
        )
    )
    match = next(r for r in conv.list_conversations() if r["id"] == cid)
    assert match["title"] == "Hello world, this is my first message"


@requires_db
def test_list_title_skips_whitespace_first_exchange(clean_conv):
    track_cid, track_ex = clean_conv
    cid = track_cid(conv.create_conversation("Old summary", source="tui"))
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO exchanges (provider, model, query, response, conversation_id) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                ("TestProvider", "test", "   \n  ", "skip", cid),
            )
            track_ex(cur.fetchone()[0])
        conn.commit()
    track_ex(
        log_exchange(
            "TestProvider",
            "test",
            "Second message is the real start",
            "ok",
            source="tui",
            conversation_id=cid,
        )
    )
    match = next(r for r in conv.list_conversations() if r["id"] == cid)
    assert match["title"] == "Second message is the real start"


@requires_db
def test_list_title_media_only_first_exchange(clean_conv):
    track_cid, track_ex = clean_conv
    cid = track_cid(conv.create_conversation("Old summary", source="tui"))
    media_query = (
        "[Attached File: photo.png]\n"
        "```\n"
        "(Binary file attached: photo.png, type image/png, 12 bytes — "
        "content not inlined; only metadata is available.)\n"
        "```\n"
        "(attached files)"
    )
    track_ex(
        log_exchange(
            "TestProvider",
            "test",
            media_query,
            "ok",
            source="tui",
            conversation_id=cid,
        )
    )
    match = next(r for r in conv.list_conversations() if r["id"] == cid)
    assert match["title"] == conv._MEDIA_TITLE


@requires_db
def test_list_title_empty_conversation_keeps_stored(clean_conv):
    track_cid, _ = clean_conv
    cid = track_cid(conv.create_conversation("Seeded client title", source="tui"))
    match = next(r for r in conv.list_conversations() if r["id"] == cid)
    assert match["title"] == "Seeded client title"
    assert match["message_count"] == 0


def test_store_degrades_without_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert conv.create_conversation("x") is None
    assert conv.list_conversations() == []
    assert conv.conversation_exchanges("nope") == []
    assert conv.day_exchanges(datetime.now(timezone.utc), datetime.now(timezone.utc)) == []
    assert (
        conv.upgrade_day_to_conversation(
            datetime.now(timezone.utc),
            datetime.now(timezone.utc) + timedelta(days=1),
            "t",
        )
        is None
    )
    assert conv.set_conversation_title("x", "y") is False
    assert history.turns_for_conversation("missing") == []


def test_log_exchange_accepts_conversation_id_kwarg_without_db(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert (
        log_exchange(
            "P",
            "m",
            "q",
            "r",
            conversation_id="abc",
        )
        is None
    )
