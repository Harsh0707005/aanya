"""Listening: pieces in, transcript and notes out, per person.

Transcription and the notes model are stood in for; the store, the routes, the
two-track merge, the knowledge save and the tool run for real against the
scratch database.
"""
import json
import time

import pytest

from orchestrator.listen import process, store

TOKEN = "listen-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}

NOTES = {
    "title": "Vendor pricing call", "kind": "call",
    "summary": "The vendor offered a lower price for a two year term.",
    "topics": ["pricing"], "decisions": ["Take the two year term."],
    "action_items": [{"text": "Send the signed order form", "owner": "You", "due": "Friday"}],
    "open_questions": [], "people": ["Priya"], "facts": [],
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.setenv("AANYA_LISTEN_DIR", str(tmp_path))
    monkeypatch.setenv("AANYA_NO_LEARN", "1")
    import orchestrator.server as srv

    said = {
        "mic": [{"start_ms": 500, "end_ms": 2500, "text": "Can you do better on the price?"}],
        "system": [{"start_ms": 3000, "end_ms": 6000, "text": "For a two year term we can go to forty thousand."}],
    }

    def fake_transcribe(path, *, prompt=""):
        return [dict(x) for x in said["mic" if path.name.startswith("mic") else "system"]]

    monkeypatch.setattr(process, "transcribe_file", fake_transcribe)
    monkeypatch.setattr(process, "write_notes", lambda transcript, title_hint="": dict(NOTES))
    monkeypatch.setattr(process, "join_audio", lambda sid: False)
    c = TestClient(srv.app)
    made = []
    c.made = made
    yield c
    for sid in made:
        row = store.get(sid)
        if row:
            process.forget_saved(row.get("saved"))
            store.delete(sid)


def _wait(fn, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    raise AssertionError("timed out")


def _piece(client, sid, source, seq, start_ms, silent=False):
    return client.post(
        f"/listen/sessions/{sid}/segments", headers=GOOD,
        files={"audio": (f"{source}.webm", b"" if silent else b"\x1aE\xdf\xa3 audio", "audio/webm")},
        data={"source": source, "seq": str(seq), "start_ms": str(start_ms), "duration_ms": "60000",
              "silent": "true" if silent else "false"})


def test_routes_need_a_sign_in(client):
    assert client.get("/listen/sessions").status_code == 401
    assert client.post("/listen/sessions", json={}).status_code == 401


def test_a_conversation_from_pieces_to_notes(client):
    sid = client.post("/listen/sessions", headers=GOOD, json={"device": "test"}).json()["id"]
    client.made.append(sid)
    assert _piece(client, sid, "mic", 0, 0).json()["duplicate"] is False
    assert _piece(client, sid, "system", 0, 0).json()["duplicate"] is False
    assert _piece(client, sid, "mic", 1, 60000, silent=True).status_code == 200
    # the same piece again after a dropped connection is not transcribed twice
    assert _piece(client, sid, "mic", 0, 0).json()["duplicate"] is True

    # readable while still listening
    live = _wait(lambda: (lambda d: d if len(d["lines"]) == 2 else None)(
        client.get(f"/listen/sessions/{sid}", headers=GOOD).json()))
    assert live["status"] == "listening"
    assert [ln["who"] for ln in live["lines"]] == ["You", "Others"]

    assert client.post(f"/listen/sessions/{sid}/finish", headers=GOOD).json()["status"] == "processing"
    done = _wait(lambda: (lambda d: d if d["status"] == "ready" else None)(
        client.get(f"/listen/sessions/{sid}", headers=GOOD).json()))
    assert done["title"] == "Vendor pricing call"
    assert done["notes"]["action_items"][0]["due"] == "Friday"
    row = store.get(sid)
    assert "[0:03] Others: For a two year term" in row["transcript"]
    assert row["saved"]["doc_id"]          # in the knowledge corpus

    # aanya's own tool reads it
    from orchestrator.tools.listen import _listen

    text = _listen("get", session_id=sid, query="two year")
    assert "forty thousand" in text and "Take the two year term." in text
    assert f"#{sid}" in _listen("search", query="forty thousand")

    assert client.patch(f"/listen/sessions/{sid}", headers=GOOD, json={"title": "Acme call"}).json()["title"] == "Acme call"
    assert client.delete(f"/listen/sessions/{sid}", headers=GOOD).json()["deleted"] is True
    assert client.get(f"/listen/sessions/{sid}", headers=GOOD).status_code == 404


def test_another_person_cannot_read_it(client):
    import uuid

    from orchestrator import user_scope

    sid = client.post("/listen/sessions", headers=GOOD, json={}).json()["id"]
    client.made.append(sid)
    with user_scope.acting_as(uuid.uuid4()):
        assert store.get(sid) is None
        assert store.segments(sid) == []
        assert store.add_segment(sid, "mic", 0, start_ms=0, duration_ms=1, silent=False, file="x") is None


def test_microphone_echo_of_the_call_is_dropped(monkeypatch):
    segs = [
        {"source": "system", "lines": [{"start_ms": 1000, "end_ms": 5000,
                                        "text": "We will ship the update next Tuesday morning."}]},
        {"source": "mic", "lines": [
            {"start_ms": 1400, "end_ms": 5200, "text": "we will ship the update next Tuesday morning"},
            {"start_ms": 7000, "end_ms": 9000, "text": "Tuesday works for me."}]},
    ]
    monkeypatch.setattr(store, "segments", lambda sid: segs)
    rows = process.lines(1)
    assert [(r["who"], r["text"]) for r in rows] == [
        ("Others", "We will ship the update next Tuesday morning."), ("You", "Tuesday works for me.")]


def test_a_room_conversation_has_no_speaker_labels(monkeypatch):
    segs = [{"source": "mic", "lines": [{"start_ms": 0, "end_ms": 2000, "text": "Shall we start?"},
                                         {"start_ms": 9000, "end_ms": 11000, "text": "Yes, go ahead."}]}]
    monkeypatch.setattr(store, "segments", lambda sid: segs)
    assert process.render(process.lines(1)) == "[0:00] Shall we start?\n[0:09] Yes, go ahead."


def test_notes_are_read_from_the_model_reply(monkeypatch):
    class Fake:
        def complete(self, messages, system=None, **kw):
            class R:
                content = "```json\n" + json.dumps({**NOTES, "action_items": ["Call Priya"],
                                                    "facts": ["a", "b", "c", "d", "e", "f", "g"]}) + "\n```"
            return R()

    monkeypatch.setattr(process, "_provider", lambda: Fake())
    n = process.write_notes("[0:00] You: hello")
    assert n["action_items"] == [{"text": "Call Priya", "owner": None, "due": None}]
    assert len(n["facts"]) == 5 and n["decisions"] == ["Take the two year term."]


def test_whisper_noise_lines_are_dropped():
    assert process._HALLUCINATIONS.match("Thank you for watching!")
    assert process._HALLUCINATIONS.match(" . ")
    assert not process._HALLUCINATIONS.match("Thank you for the update, Priya.")


class _Seg:
    def __init__(self, start, end, text, nsp, lp):
        self.start, self.end, self.text, self.no_speech_prob, self.avg_logprob = start, end, text, nsp, lp


def _fake_openai(monkeypatch, segs, seen=None):
    import openai

    class Client:
        def __init__(self, **kw):
            class T:
                @staticmethod
                def create(**kw):
                    if seen is not None:
                        seen.append(kw)
                    class R:
                        segments = segs
                        text = ""
                    return R()
            self.audio = type("A", (), {"transcriptions": T})()

    monkeypatch.setattr(openai, "OpenAI", Client)
    monkeypatch.setenv("OPENAI_API_KEY", "x")


def test_real_speech_after_a_silence_is_kept(monkeypatch, tmp_path):
    # The values a real recording returned: the lines after an 8 s gap came
    # back with no_speech 0.61 and were thrown away as noise.
    f = tmp_path / "system-00000.webm"
    f.write_bytes(b"x")
    _fake_openai(monkeypatch, [
        _Seg(0.0, 22.7, "We are here to provide the intelligence foundation.", 0.05, -0.70),
        _Seg(31.0, 36.0, "Would you say that anyone needs to learn a specific programming language?", 0.61, -0.25),
        _Seg(36.0, 41.0, "Nah, I think software engineering has always been easier than people think.", 0.61, -0.25),
        _Seg(41.0, 43.0, "you", 0.45, -2.44),
        _Seg(43.0, 45.0, "Thank you.", 0.80, -0.87),
    ])
    rows = process.transcribe_file(f)
    assert [r["start_ms"] for r in rows] == [0, 31000, 36000]


def test_what_was_said_is_never_given_back_as_a_prompt(monkeypatch):
    monkeypatch.delenv("AANYA_LISTEN_PROMPT", raising=False)
    monkeypatch.setattr(store, "segments", lambda sid: [
        {"source": "system", "lines": [{"start_ms": 0, "end_ms": 1, "text": "unlock your ambition"}]}])
    assert process._hint(1, "system") == ""


def test_made_up_repeats_are_dropped():
    said = "We are here to provide the intelligence foundation so you can unlock your ambition."
    rows = [
        {"start_ms": 0, "end_ms": 5000, "text": said},
        {"start_ms": 5000, "end_ms": 9000, "text": said.replace("ambition", "potential")},
        {"start_ms": 9000, "end_ms": 13000, "text": said},
        {"start_ms": 13000, "end_ms": 16000, "text": "You know how all that stuff fits together."},
        {"start_ms": 16000, "end_ms": 17000, "text": "Yes."},
        {"start_ms": 17000, "end_ms": 18000, "text": "Yes."},
    ]
    out = process.clean_lines(rows)
    assert [r["text"] for r in out] == [said, "You know how all that stuff fits together.", "Yes.", "Yes."]
    assert out[0]["end_ms"] == 13000
    # a line that is only the prompt read back
    assert process.clean_lines([{"start_ms": 0, "end_ms": 1, "text": "Priya from the Acme design team"}],
                               "aanya, Priya from the Acme design team, Zoom") == []


def test_a_piece_is_not_transcribed_twice(monkeypatch):
    import threading

    gate, runs = threading.Event(), []
    monkeypatch.setattr(process, "_transcribe_segment", lambda sid: (runs.append(sid), gate.wait(5)))
    process.submit_segment(991)
    process.submit_segment(991)
    gate.set()
    _wait(lambda: 991 not in process._queued)
    assert runs == [991]
