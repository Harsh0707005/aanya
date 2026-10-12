"""A turn sent but never answered (process closed mid-reply) must survive as an
*interrupted* message on GET /conversations/{id}/messages, so the conversation
still opens with the user's text and can be resent. Needs DATABASE_URL."""

from __future__ import annotations

import importlib
import os

import pytest
from fastapi.testclient import TestClient

from orchestrator import conversations, inflight, pending_turns

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")


@pytest.fixture
def conv():
    cid = conversations.create_conversation("pending-turn test", source="test")
    if not cid:
        pytest.skip("conversation store unavailable")
    yield cid
    pending_turns.clear_stale(cid)
    conversations.delete_conversation(cid)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    return TestClient(srv.app), srv


def _seed_dead(cid, text="what is 6 times 7"):
    """A pending row owned by a pid that no longer exists."""
    conn = pending_turns._connect()
    assert conn is not None
    with conn.cursor() as cur:
        cur.execute("INSERT INTO pending_turns (conversation_id, query, pid) VALUES (%s, %s, %s) RETURNING id",
                    (cid, text, 999999))
        pid = cur.fetchone()[0]
    conn.commit()
    conn.close()
    return pid


def test_dead_owner_turn_is_surfaced_as_interrupted(client, conv):
    tc, _ = client
    _seed_dead(conv)
    r = tc.get(f"/conversations/{conv}/messages", headers=GOOD)
    assert r.status_code == 200, r.text
    msgs = r.json()["messages"]
    assert len(msgs) == 1
    assert msgs[0]["query"] == "what is 6 times 7"
    assert msgs[0]["interrupted"] is True and msgs[0]["response"] == ""
    assert r.json()["processing"] is False


def test_live_turn_from_this_process_is_not_interrupted(client, conv):
    tc, _ = client
    pid = pending_turns.begin(conv, "still working")
    inflight.begin(conv)
    try:
        r = tc.get(f"/conversations/{conv}/messages", headers=GOOD)
        assert r.json()["messages"] == [] and r.json()["processing"] is True
    finally:
        inflight.end(conv)
    # Still being answered (end() not called yet), even though the in-flight
    # counter no longer has it: the counter drops entries after 45 minutes,
    # and a long turn used to show as "interrupted" while it was running.
    assert pending_turns.interrupted(conv) == []
    assert [t["id"] for t in pending_turns.live(conv)] == [pid]
    pending_turns.end(pid)
    assert pending_turns.interrupted(conv) == [] and pending_turns.live(conv) == []


def test_own_pid_row_not_begun_by_this_process_is_interrupted(conv):
    """A row with our pid that this process never began (pid reuse after a
    crash) is not live work."""
    conn = pending_turns._connect()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO pending_turns (conversation_id, query, pid) VALUES (%s, %s, %s) RETURNING id",
                    (conv, "left over", os.getpid()))
        rid = cur.fetchone()[0]
    conn.commit()
    conn.close()
    assert [t["id"] for t in pending_turns.interrupted(conv)] == [rid]


def test_messages_include_the_running_turn_only_when_asked(client, conv):
    tc, _ = client
    pid = pending_turns.begin(conv, "build the gallery")
    try:
        plain = tc.get(f"/conversations/{conv}/messages", headers=GOOD).json()["messages"]
        assert plain == []
        msgs = tc.get(f"/conversations/{conv}/messages?include_pending=1", headers=GOOD).json()["messages"]
        assert len(msgs) == 1 and msgs[0]["pending"] is True
        assert msgs[0]["query"] == "build the gallery" and msgs[0]["response"] == ""
        assert "interrupted" not in msgs[0]
    finally:
        pending_turns.end(pid)


def test_begin_end_round_trip_and_clear_stale(conv):
    pid = pending_turns.begin(conv, "q")
    assert pid and pending_turns.interrupted(conv) == []   # begun here → live until end()
    assert [t["id"] for t in pending_turns.live(conv)] == [pid]
    pending_turns.end(pid)
    assert pending_turns.interrupted(conv) == []
    _seed_dead(conv); _seed_dead(conv)
    assert pending_turns.clear_stale(conv) == 2
    assert pending_turns.interrupted(conv) == []
    assert pending_turns.begin(None, "x") is None and pending_turns.begin(conv, "  ") is None


def test_ask_records_and_clears_the_turn(client, conv, monkeypatch):
    """A completed /ask leaves no pending row; a new ask clears older stale ones."""
    tc, srv = client
    _seed_dead(conv, "old lost question")
    monkeypatch.setattr(srv, "core_run", lambda *a, **k: "42")
    r = tc.post("/ask", json={"text": "6 times 7", "conversation_id": conv}, headers=GOOD)
    assert r.status_code == 200
    assert pending_turns.interrupted(conv) == []
