"""Interjections: text spoken mid-turn reaches the running answer, or comes back unread."""
import threading
import time

from fastapi.testclient import TestClient

from orchestrator import turn_inbox


def test_inbox_post_drain_close():
    assert turn_inbox.post("c1", "hi") is False          # nothing running
    tok = turn_inbox.open("c1", "u1")
    assert turn_inbox.post("c1", "also the total", "u1") is True
    assert turn_inbox.post("c1", "x", "someone-else") is False   # other user's run is invisible
    assert turn_inbox.drain(tok) == ["also the total"]
    assert turn_inbox.drain(tok) == []
    turn_inbox.post("c1", "late", "u1")
    assert turn_inbox.close(tok) == ["late"]              # unread text is handed back
    assert turn_inbox.post("c1", "after", "u1") is False


def test_newest_run_receives_the_post():
    a = turn_inbox.open("c2")
    b = turn_inbox.open("c2")
    turn_inbox.post("c2", "x")
    assert turn_inbox.drain(b) == ["x"] and turn_inbox.drain(a) == []
    turn_inbox.close(a); turn_inbox.close(b)


def _client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", "t")
    import importlib
    from orchestrator import server
    importlib.reload(server)
    return server, TestClient(server.app)


def test_running_stream_reads_interjection_and_answers_with_it(monkeypatch):
    server, client = _client(monkeypatch)
    seen = {}
    started = threading.Event()

    def fake_run(query, **kw):
        started.set()
        src = kw.get("thought_source")
        deadline = time.time() + 5
        got = []
        while time.time() < deadline and not got:
            got = src() if src else []
            time.sleep(0.05)
        seen["thoughts"] = got
        return "answer with " + ",".join(got)

    monkeypatch.setattr(server, "core_run", fake_run)
    H = {"Authorization": "Bearer t"}
    out = {}

    def stream():
        with client.stream("POST", "/ask/stream", json={"text": "q", "conversation_id": "conv9"}, headers=H) as r:
            out["body"] = "".join(r.iter_text())

    th = threading.Thread(target=stream); th.start()
    assert started.wait(5)
    r = client.post("/ask/inject", json={"conversation_id": "conv9", "text": "make it short"}, headers=H)
    assert r.json() == {"queued": True}
    th.join(10)
    assert seen["thoughts"] == ["make it short"]
    assert "answer with make it short" in out["body"]


def test_inject_without_running_turn_is_not_queued(monkeypatch):
    _server, client = _client(monkeypatch)
    r = client.post("/ask/inject", json={"conversation_id": "nope", "text": "hello"}, headers={"Authorization": "Bearer t"})
    assert r.status_code == 200 and r.json() == {"queued": False}
    assert client.post("/ask/inject", json={"conversation_id": "nope", "text": "x"}).status_code in (401, 403)
