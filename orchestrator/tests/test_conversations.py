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
from orchestrator.providers.base import Message, Response

# Captured at import time so tests can call the real dispatcher even when
# ``clean_conv`` stubs ``conv.maybe_generate_title`` to suppress LLM threads.
_REAL_MAYBE_GENERATE_TITLE = conv.maybe_generate_title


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
def clean_conv(monkeypatch):
    """Create isolated conversation rows and wipe them (plus their exchanges)
    after the test. Never touches unrelated conversations.

    Stubs ``maybe_generate_title`` so ``log_exchange`` never spawns LLM
    title-generation threads during tests.
    """
    monkeypatch.setattr(conv, "maybe_generate_title", lambda cid: None)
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
    assert conv._read_title_source(cid) == "seed"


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
    # Stored title is unchanged (title generation stubbed in clean_conv).
    assert match["title"] == "count-me"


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
    assert conv._read_title_source(cid) == "seed"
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
    assert messages[3].content == "a1" and "tool=t1" in messages[4].content   # what ran is a system note, not her words
    # Last entry is the attributed background note.
    assert messages[-1].role == "assistant"
    assert "Background task 'background job'" in messages[-1].content

    # Cap: only the last N exchanges are kept. The replay window is anchored
    # for prompt-cache stability and may grow to 2x the cap before trimming
    # (see history._stable_window), so drop the anchor first to see the cap
    # applied from a fresh start.
    monkeypatch.setattr(history, "_CONVERSATION_LIMIT", 2)
    history.reset_windows()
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
    assert conv._read_title_source(cid) == "user"

    assert conv.set_conversation_title(cid, "Seed again", source="seed")
    assert conv._read_title_source(cid) == "seed"
    assert conv.set_conversation_title(cid, "AI title", source="ai")
    assert conv._read_title_source(cid) == "ai"
    match = next(r for r in conv.list_conversations() if r["id"] == cid)
    assert match["title"] == "AI title"


@requires_db
def test_get_conversation(clean_conv):
    track_cid, _ = clean_conv
    cid = track_cid(conv.create_conversation("lookup-me", source="tui"))
    row = conv.get_conversation(cid)
    assert row is not None
    assert row["id"] == cid
    assert row["title"] == "lookup-me"
    assert row["title_source"] == "seed"
    assert row["source"] == "tui"
    assert row["created_at"] is not None
    assert row["updated_at"] is not None
    assert conv.get_conversation(uuid.uuid4().hex) is None


@requires_db
def test_delete_conversation_detaches_exchanges(clean_conv):
    track_cid, track_ex = clean_conv
    cid = track_cid(conv.create_conversation("delete-me", source="tui"))
    eids = []
    for i in range(2):
        eid = track_ex(
            log_exchange(
                "TestProvider",
                "test",
                f"q{i}",
                f"a{i}",
                source="tui",
                conversation_id=cid,
            )
        )
        assert eid is not None
        eids.append(eid)

    result = conv.delete_conversation(cid)
    assert result == (True, 2)
    assert conv.get_conversation(cid) is None
    assert conv.conversation_exchanges(cid) == []

    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, conversation_id FROM exchanges WHERE id = ANY(%s) ORDER BY id",
                (eids,),
            )
            rows = cur.fetchall()
    assert len(rows) == 2
    assert {r[0] for r in rows} == set(eids)
    assert all(r[1] is None for r in rows)

    assert conv.delete_conversation(uuid.uuid4().hex) == (False, 0)


def test_title_from_query_truncates():
    assert conv.title_from_query("hello world") == "hello world"
    long = "x" * 100
    titled = conv.title_from_query(long, limit=20)
    assert len(titled) <= 20
    assert titled.endswith("…")
    assert conv.title_from_query("   ") == conv._PLACEHOLDER_TITLE


def test_normalize_title_pure():
    assert conv._normalize_title(None) == ""
    assert conv._normalize_title("   ") == ""
    assert conv._normalize_title('"Project Planning"') == "Project Planning"
    assert conv._normalize_title("'Weekly Sync.'") == "Weekly Sync"
    assert conv._normalize_title("  too   many   spaces  ") == "too many spaces"
    long = "alpha beta gamma delta epsilon zeta eta theta"
    titled = conv._normalize_title(long, limit=20)
    assert titled.endswith("…")
    assert len(titled) <= 20
    assert " " not in titled[-2:] or titled.endswith("…")
    # Hard cut when no space in the window.
    assert conv._normalize_title("abcdefghijklmnopqrstuvwxyz", limit=10) == "abcdefghi…"


def test_media_only_query_pure():
    assert conv._media_only_query("(attached files)") is True
    media = (
        "[Attached File: notes.txt]\n"
        "```\n"
        "hello\n"
        "```\n"
        "(attached files)"
    )
    assert conv._media_only_query(media) is True
    assert conv._media_only_query(
        "[Attached File: photo.png]\n"
        "```\n"
        "(Binary file attached: photo.png, type image/png, 12 bytes — "
        "content not inlined; only metadata is available.)\n"
        "```\n"
    ) is True
    assert conv._media_only_query("please review this") is False
    assert conv._media_only_query(
        "[Attached File: notes.txt]\n"
        "```\n"
        "x\n"
        "```\n"
        "please review this"
    ) is False


@requires_db
def test_generate_title_worker_sets_ai_title(clean_conv, monkeypatch):
    track_cid, track_ex = clean_conv

    class FakeProvider:
        def complete(self, messages, tools=None, system=None):
            return Response(model="test", content="Project Planning Chat")

    monkeypatch.setattr("orchestrator.config.load_provider", lambda: FakeProvider())

    cid = track_cid(conv.create_conversation("Seed title", source="tui"))
    track_ex(
        log_exchange(
            "TestProvider",
            "test",
            "Let's plan the Q3 roadmap for the product launch",
            "Sure, here is a draft plan.",
            source="tui",
            conversation_id=cid,
        )
    )
    assert conv._read_title_source(cid) == "seed"
    conv._generate_title_worker(cid)
    assert conv._read_title_source(cid) == "ai"
    match = next(r for r in conv.list_conversations() if r["id"] == cid)
    assert match["title"] == "Project Planning Chat"

    # Calling again does nothing (source='ai' guard).
    class BoomProvider:
        def complete(self, messages, tools=None, system=None):
            raise AssertionError("should not call provider again")

    monkeypatch.setattr("orchestrator.config.load_provider", lambda: BoomProvider())
    conv._generate_title_worker(cid)
    match = next(r for r in conv.list_conversations() if r["id"] == cid)
    assert match["title"] == "Project Planning Chat"


@requires_db
def test_generate_title_worker_media_only(clean_conv, monkeypatch):
    track_cid, track_ex = clean_conv

    class BoomProvider:
        def complete(self, messages, tools=None, system=None):
            raise AssertionError("media-only must not call the provider")

    monkeypatch.setattr("orchestrator.config.load_provider", lambda: BoomProvider())

    cid = track_cid(conv.create_conversation("Seed title", source="tui"))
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
    conv._generate_title_worker(cid)
    assert conv._read_title_source(cid) == "ai"
    match = next(r for r in conv.list_conversations() if r["id"] == cid)
    assert match["title"] == conv._MEDIA_TITLE


@requires_db
def test_generate_title_worker_respects_user_source(clean_conv, monkeypatch):
    track_cid, track_ex = clean_conv

    class BoomProvider:
        def complete(self, messages, tools=None, system=None):
            raise AssertionError("user title must not be overwritten")

    monkeypatch.setattr("orchestrator.config.load_provider", lambda: BoomProvider())

    cid = track_cid(conv.create_conversation("Seed", source="tui"))
    assert conv.set_conversation_title(cid, "My Manual Name", source="user")
    track_ex(
        log_exchange(
            "TestProvider",
            "test",
            "something about planning",
            "ok",
            source="tui",
            conversation_id=cid,
        )
    )
    conv._generate_title_worker(cid)
    assert conv._read_title_source(cid) == "user"
    match = next(r for r in conv.list_conversations() if r["id"] == cid)
    assert match["title"] == "My Manual Name"


@requires_db
def test_maybe_generate_title_dispatches_only_for_seed(clean_conv, monkeypatch):
    track_cid, _ = clean_conv
    seen: list[str] = []
    monkeypatch.setattr(conv, "_generate_title_worker", lambda cid: seen.append(cid))

    class ImmediateThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self._target = target
            self._args = args or ()

        def start(self):
            if self._target:
                self._target(*self._args)

    monkeypatch.setattr(conv.threading, "Thread", ImmediateThread)

    cid_seed = track_cid(conv.create_conversation("Seed", source="tui"))
    with conv._title_inflight_lock:
        conv._title_inflight.discard(cid_seed)
    _REAL_MAYBE_GENERATE_TITLE(cid_seed)
    assert seen == [cid_seed]

    cid_ai = track_cid(conv.create_conversation("AI already", source="tui"))
    conv.set_conversation_title(cid_ai, "Done", source="ai")
    seen.clear()
    with conv._title_inflight_lock:
        conv._title_inflight.discard(cid_ai)
    _REAL_MAYBE_GENERATE_TITLE(cid_ai)
    assert seen == []

    cid_user = track_cid(conv.create_conversation("User already", source="tui"))
    conv.set_conversation_title(cid_user, "Mine", source="user")
    seen.clear()
    with conv._title_inflight_lock:
        conv._title_inflight.discard(cid_user)
    _REAL_MAYBE_GENERATE_TITLE(cid_user)
    assert seen == []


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
    assert conv.get_conversation("x") is None
    assert conv.delete_conversation("x") is None
    assert history.turns_for_conversation("missing") == []
    # Trigger is a silent no-op with no DB.
    conv.maybe_generate_title("x")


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
