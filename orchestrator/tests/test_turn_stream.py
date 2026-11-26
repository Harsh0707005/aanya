"""A chat turn delivered over the socket: same events as /ask/stream, kept in
order, replayable after a dropped connection, and only ever sent to its owner."""
import time
import uuid

import pytest

from orchestrator import turn_stream, ws_hub


class _Conn:
    def __init__(self, user_id):
        self.user_id = user_id
        self.got = []

    def put(self, event):
        self.got.append(event)


@pytest.fixture
def hub(monkeypatch):
    conns = []
    monkeypatch.setattr(ws_hub, "_connections", conns)
    turn_stream.reset()
    yield conns
    turn_stream.reset()


def _sse(*events):
    import json

    for e in events:
        if e is None:
            yield ": keep-alive\n\n"
        else:
            yield f"data: {json.dumps(e)}\n\n"


def _wait_done(turn_id, user, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        got = turn_stream.replay(turn_id, user, 0)
        if got["known"] and got["done"]:
            return got
        time.sleep(0.02)
    raise AssertionError("turn did not finish")


def test_events_reach_only_the_owner_in_order_and_numbered(hub):
    me, other = uuid.uuid4(), uuid.uuid4()
    mine, theirs = _Conn(me), _Conn(other)
    hub.extend([mine, theirs])
    tid = "turn-" + uuid.uuid4().hex[:12]
    assert turn_stream.start(tid, me, "conv1", _sse(
        {"type": "activity", "text": "thinking"}, None,
        {"type": "reply_start"}, {"type": "reply_delta", "text": "Hel"}, {"type": "reply_delta", "text": "lo"},
        {"type": "answer", "answer": "Hello"}, {"type": "done"}))
    _wait_done(tid, me)
    assert theirs.got == []
    assert [e["seq"] for e in mine.got] == list(range(1, len(mine.got) + 1))
    kinds = [e["event"]["type"] for e in mine.got]
    assert kinds[0] == "activity" and kinds[-2:] == ["answer", "done"]
    # the reply text is whole and comes before the answer, however it was batched
    text = "".join(e["event"]["text"] for e in mine.got if e["event"]["type"] == "reply_delta")
    assert text == "Hello"
    assert kinds.index("answer") > max(i for i, k in enumerate(kinds) if k == "reply_delta")
    assert all(e["turn_id"] == tid and e["conversation_id"] == "conv1" for e in mine.got)


def test_a_started_id_cannot_be_started_again(hub):
    me = uuid.uuid4()
    tid = "turn-" + uuid.uuid4().hex[:12]
    assert turn_stream.start(tid, me, None, _sse({"type": "done"}))
    assert not turn_stream.start(tid, me, None, _sse({"type": "done"}))
    assert not turn_stream.valid_id("x") and not turn_stream.valid_id("has space in it") and turn_stream.valid_id(tid)


def test_replay_gives_what_was_missed_and_nothing_to_someone_else(hub):
    me, other = uuid.uuid4(), uuid.uuid4()
    tid = "turn-" + uuid.uuid4().hex[:12]
    turn_stream.start(tid, me, None, _sse(
        {"type": "activity", "text": "a"}, {"type": "activity", "text": "b"},
        {"type": "answer", "answer": "x"}, {"type": "done"}))
    full = _wait_done(tid, me)
    assert [e["seq"] for e in full["events"]] == [1, 2, 3, 4] and full["latest"] == 4
    late = turn_stream.replay(tid, me, 2)
    assert [e["event"]["type"] for e in late["events"]] == ["answer", "done"]
    assert turn_stream.replay(tid, other, 0)["known"] is False
    assert turn_stream.replay("turn-unknown-000", me, 0)["known"] is False


def test_a_generator_that_breaks_still_ends_the_turn(hub):
    me = uuid.uuid4()
    conn = _Conn(me)
    hub.append(conn)

    def broken():
        yield 'data: {"type": "activity", "text": "a"}\n\n'
        raise RuntimeError("boom")

    tid = "turn-" + uuid.uuid4().hex[:12]
    turn_stream.start(tid, me, None, broken())
    _wait_done(tid, me)
    kinds = [e["event"]["type"] for e in conn.got]
    assert kinds == ["activity", "error", "done"]


def test_resume_message_replays_in_batches_with_a_marker(hub, monkeypatch):
    me = uuid.uuid4()
    tid = "turn-" + uuid.uuid4().hex[:12]
    monkeypatch.setattr(turn_stream, "_REPLAY_BATCH", 3)
    turn_stream.start(tid, me, None, _sse(*[{"type": "activity", "text": str(i)} for i in range(5)], {"type": "done"}))
    _wait_done(tid, me)
    conn = _Conn(me)
    ws_hub._handle_client_message(conn, {"type": "turn_resume", "turn_id": tid, "after": 0})
    assert [e.get("seq") for e in conn.got[:-1]] == [1, 2, 3]
    assert conn.got[-1] == {"type": "turn", "turn_id": tid, "resumed": True, "upto": 3, "latest": 6, "done": True}
    conn.got.clear()
    ws_hub._handle_client_message(conn, {"type": "turn_resume", "turn_id": tid, "after": 3})
    assert [e.get("seq") for e in conn.got[:-1]] == [4, 5, 6] and conn.got[-1]["upto"] == 6
    conn.got.clear()
    ws_hub._handle_client_message(conn, {"type": "turn_resume", "turn_id": "turn-nope-0000", "after": 0})
    assert conn.got == [{"type": "turn", "turn_id": "turn-nope-0000", "gone": True}]


# ----------------------------------------------------------- the real endpoint
import importlib
import json

from fastapi.testclient import TestClient

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    import orchestrator.server as srv
    from orchestrator.tasks import runner as task_runner

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    ws_hub.reset()
    turn_stream.reset()
    saved = dict(task_runner._registry._tasks)
    task_runner._registry._tasks.clear()

    def fake_run(text, *a, on_text=None, **k):
        if on_text:
            on_text({"type": "reply_start"})
            for piece in ("It is ", "a ", "fine ", "day."):
                on_text({"type": "reply_delta", "text": piece})
        return "It is a fine day."

    monkeypatch.setattr(srv, "core_run", fake_run)
    yield TestClient(srv.app), srv
    ws_hub.reset()
    turn_stream.reset()
    task_runner._registry._tasks.clear()
    task_runner._registry._tasks.update(saved)


def _sse_events(resp):
    out = []
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            out.append(json.loads(line[5:].strip()))
    return out


def _turn_events(ws, turn_id, limit=200):
    out = []
    for _ in range(limit):
        ev = ws.receive_json()
        if ev.get("type") != "turn" or ev.get("turn_id") != turn_id:
            continue
        out.append(ev)
        if ev["event"].get("type") == "done":
            break
    return out


def test_start_delivers_the_same_turn_over_the_socket_as_the_stream_does(client):
    c, _srv = client
    over_http = _sse_events(c.post("/ask/stream", headers=GOOD, json={"text": "how is the day"}))
    tid = "turn-" + uuid.uuid4().hex[:12]
    with c.websocket_connect(f"/ws?token={TOKEN}") as ws:
        assert ws.receive_json()["type"] == "hello"
        r = c.post("/ask/start", headers=GOOD, json={"text": "how is the day", "turn_id": tid})
        assert r.status_code == 200 and r.json()["turn_id"] == tid
        got = _turn_events(ws, tid)
    assert [e["seq"] for e in got] == list(range(1, len(got) + 1))
    over_ws = [e["event"] for e in got]

    def shape(events):
        # same events in the same order; reply text may be split differently
        kinds, text = [], ""
        for e in events:
            if e["type"] == "reply_delta":
                text += e["text"]
                if not kinds or kinds[-1] != "reply_delta":
                    kinds.append("reply_delta")
            elif e["type"] != "activity":
                kinds.append(e["type"])
        return kinds, text

    assert shape(over_ws) == shape(over_http)
    assert shape(over_ws)[1] == "It is a fine day."
    answer = next(e for e in over_ws if e["type"] == "answer")
    assert answer["answer"] == next(e for e in over_http if e["type"] == "answer")["answer"]


def test_start_refuses_bad_ids_repeats_and_missing_auth(client):
    c, _srv = client
    assert c.post("/ask/start", json={"text": "x", "turn_id": "turn-" + "a" * 12}).status_code == 401
    assert c.post("/ask/start", headers=GOOD, json={"text": "x", "turn_id": "no"}).status_code == 400
    tid = "turn-" + uuid.uuid4().hex[:12]
    assert c.post("/ask/start", headers=GOOD, json={"text": "x", "turn_id": tid}).status_code == 200
    assert c.post("/ask/start", headers=GOOD, json={"text": "x", "turn_id": tid}).status_code == 409
    _wait_done(tid, __import__("orchestrator.user_scope", fromlist=["x"]).OWNER_USER_ID)


def test_a_socket_that_connects_late_can_replay_the_whole_turn(client):
    c, _srv = client
    from orchestrator import user_scope

    tid = "turn-" + uuid.uuid4().hex[:12]
    assert c.post("/ask/start", headers=GOOD, json={"text": "x", "turn_id": tid}).status_code == 200
    _wait_done(tid, user_scope.OWNER_USER_ID)
    with c.websocket_connect(f"/ws?token={TOKEN}") as ws:
        assert ws.receive_json()["type"] == "hello"
        ws.send_json({"type": "turn_resume", "turn_id": tid, "after": 0})
        events, marker = [], None
        for _ in range(200):
            ev = ws.receive_json()
            if ev.get("type") != "turn":
                continue
            if ev.get("resumed"):
                marker = ev
                break
            events.append(ev)
    assert marker and marker["done"] is True and marker["upto"] == marker["latest"] == events[-1]["seq"]
    assert events[-1]["event"]["type"] == "done"
    assert any(e["event"]["type"] == "answer" for e in events)


def test_a_refused_start_frees_its_id_and_a_repeat_takes_no_place(client, monkeypatch):
    c, srv = client
    from fastapi import HTTPException

    calls = []
    real = srv._ask_stream_chunks

    def counting(payload):
        calls.append(payload.turn_id)
        if payload.text == "refuse me":
            raise HTTPException(status_code=429, detail="slow down")
        return real(payload)

    monkeypatch.setattr(srv, "_ask_stream_chunks", counting)
    tid = "turn-" + uuid.uuid4().hex[:12]
    assert c.post("/ask/start", headers=GOOD, json={"text": "refuse me", "turn_id": tid}).status_code == 429
    # the id was released, so the same id can be used once the refusal clears
    assert c.post("/ask/start", headers=GOOD, json={"text": "ok", "turn_id": tid}).status_code == 200
    # a repeat is turned away before the turn (and its limits) is built at all
    assert c.post("/ask/start", headers=GOOD, json={"text": "ok", "turn_id": tid}).status_code == 409
    assert calls == [tid, tid]
    from orchestrator import user_scope

    _wait_done(tid, user_scope.OWNER_USER_ID)
