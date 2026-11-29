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

    def fake_transcribe(path, *, prompt="", session_id=None):
        return [dict(x) for x in said["mic" if path.name.startswith("mic") else "system"]]

    monkeypatch.setattr(process, "transcribe_file", fake_transcribe)
    monkeypatch.setattr(process, "write_notes", lambda transcript, title_hint="", event=None: dict(NOTES))
    from orchestrator.listen import calendar as cal

    monkeypatch.setattr(cal, "match", lambda a, b: None)
    monkeypatch.setattr(process, "join_audio", lambda sid: False)
    monkeypatch.setattr(process, "find_corrections", lambda transcript: [])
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


def _tone_wav(path, seconds, spans):
    """A WAV that is silent except for a tone in each (start, end) span."""
    import wave

    import numpy as np

    sr = 16000
    x = np.zeros(int(seconds * sr), dtype=np.int16)
    for a, b in spans:
        t = np.arange(int(a * sr), int(b * sr)) / sr
        x[int(a * sr):int(b * sr)] = (8000 * np.sin(2 * np.pi * 220 * t)).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr); w.writeframes(x.tobytes())


needs_ffmpeg = pytest.mark.skipif(__import__("shutil").which("ffmpeg") is None, reason="ffmpeg not installed")


@needs_ffmpeg
def test_line_times_come_from_where_the_sound_is(monkeypatch, tmp_path):
    # The real failure: a piece that opens with 14 quiet seconds, and a model
    # that says its first sentence starts at 0.0.
    f = tmp_path / "system-00001.wav"
    _tone_wav(f, 40, [(14.0, 18.0), (30.0, 33.0)])
    duration, spans = process.speech_spans(f)
    assert round(duration) == 40 and len(spans) == 2
    assert abs(spans[0][0] - 13.8) < 0.3 and abs(spans[1][0] - 29.8) < 0.3

    sent = []
    _fake_openai(monkeypatch, [
        _Seg(0.0, 4.2, "And everyone uses them.", 0.02, -0.3),            # in the first stretch
        _Seg(4.9, 7.9, "It is the default thing to use now.", 0.02, -0.3),  # in the second
    ], sent)
    rows = process.transcribe_file(f)
    assert abs(rows[0]["start_ms"] - 13800) < 400, rows
    assert abs(rows[1]["start_ms"] - 29800) < 500, rows
    # the model was given only the sound: about 7 s plus the gap, not 40 s
    name, wav, mime = sent[0]["file"]
    assert mime == "audio/wav" and 7 * 32000 < len(wav) < 10 * 32000

    quiet = tmp_path / "mic-00000.wav"
    _tone_wav(quiet, 20, [])
    sent.clear()
    assert process.transcribe_file(quiet) == [] and sent == [], "a silent piece is not sent at all"


def test_misheard_names_are_corrected_and_nothing_else(monkeypatch):
    class Fake:
        def complete(self, messages, system=None, **kw):
            class R:
                content = json.dumps({"fixes": [
                    {"heard": "clod code", "meant": "Claude Code"},
                    {"heard": "not in the text", "meant": "Something"},
                    {"heard": "ok", "meant": "okay"},
                    {"heard": "Friday", "meant": "friday"}]})
            return R()

    monkeypatch.setattr(process, "_provider", lambda: Fake())
    text = "You: you write clod code skills. We host it on the cloud by Friday."
    fixes = process.find_corrections(text)
    assert fixes == [{"heard": "clod code", "meant": "Claude Code"}]
    assert process.apply_corrections(text, fixes) == "You: you write Claude Code skills. We host it on the cloud by Friday."
    assert process.apply_corrections("a clod codec", fixes) == "a clod codec"


def test_a_flat_answer_is_asked_for_again(monkeypatch):
    flat = "like you just launched your new ai crash course and your new skills like what was it you released"
    good = "Like, you just launched your new AI crash course and your new skills. What was it you released?"
    assert process.looks_flat(flat.split()) and not process.looks_flat(good.split())
    assert not process.looks_flat("yeah okay sure".split())

    class R:
        def __init__(self, text):
            self.segments = [_Seg(0, 5, text, 0.01, -0.3)]

    calls = []

    def ask(file_tuple, prompt, language=None):
        calls.append(prompt)
        return R(flat if not prompt else good)

    monkeypatch.setattr(process, "_ask_model", ask)
    assert process._plain_words(process._ask_well(("a", b"", "audio/wav"), "")) == good.split()
    assert calls == ["", process._STYLE_PROMPT]
    # a retry that lost half the words is not used
    monkeypatch.setattr(process, "_ask_model", lambda f, p, l=None: R(flat if not p else "Like, you just launched."))
    assert process._plain_words(process._ask_well(("a", b"", "audio/wav"), "")) == flat.split()


def test_sound_with_no_words_is_found():
    spans = [(0.0, 0.7), (17.4, 23.7), (24.2, 53.8), (54.6, 60.0)]
    rows = [{"start_ms": 17500, "end_ms": 23500, "text": "a"}, {"start_ms": 24300, "end_ms": 53600, "text": "b"},
            {"start_ms": 54756, "end_ms": 55676, "text": "Is that what you mean?"}]
    missed = process.unheard(spans, rows)
    assert len(missed) == 1 and abs(missed[0][0] - 55.98) < 0.05 and missed[0][1] == 60.0
    assert process.unheard(spans, rows + [{"start_ms": 56000, "end_ms": 59800, "text": "c"}]) == []


def test_a_time_in_the_gap_belongs_to_the_right_side():
    table = [(0.0, 0.7, 0.0), (1.15, 7.45, 17.4)]
    assert process.real_time(0.9, table, "start") == 17.4       # a line starting in the gap starts the next stretch
    assert abs(process.real_time(0.9, table, "end") - 0.7) < 1e-6
    assert abs(process.real_time(3.15, table, "start") - 19.4) < 1e-6


def test_the_calendar_event_at_that_time_is_picked():
    import datetime as dt

    from orchestrator.listen import calendar as cal

    def at(h, m):
        return dt.datetime(2026, 11, 24, h, m, tzinfo=dt.timezone.utc)

    def ev(title, h0, m0, h1, m1, people=(), **extra):
        return {"summary": title, "start": {"dateTime": at(h0, m0).isoformat()}, "end": {"dateTime": at(h1, m1).isoformat()},
                "attendees": [{"displayName": p} for p in people] + [{"email": "me@example.test", "self": True}], **extra}

    events = [
        ev("Lunch", 9, 0, 9, 55),
        ev("Vendor renewal", 10, 0, 10, 30, ["Priya Shah", "Sam Okoro"]),
        ev("Focus block", 10, 0, 12, 0, status="cancelled"),
        {"summary": "Holiday", "start": {"date": "2026-11-24"}, "end": {"date": "2026-11-25"}},
    ]
    got = cal.pick(events, at(10, 2), at(10, 31))
    assert got["title"] == "Vendor renewal" and got["attendees"] == ["Priya Shah", "Sam Okoro"]
    assert cal.pick(events, at(14, 0), at(14, 30)) is None
    # two minutes of overlap with the tail of lunch is not "that meeting"
    assert cal.pick([events[0]], at(9, 54), at(10, 40)) is None
    declined = ev("Sync", 10, 0, 10, 30, ["Priya Shah"])
    declined["attendees"][-1]["responseStatus"] = "declined"
    assert cal.pick([declined], at(10, 0), at(10, 30)) is None


def test_list_by_date_and_who_it_was_with(client):
    from orchestrator.tools.listen import _listen

    sid = client.post("/listen/sessions", headers=GOOD, json={}).json()["id"]
    client.made.append(sid)
    store.update(sid, status=store.READY, title="Vendor renewal", summary="Agreed the price.",
                 notes={"people": ["someone"], "calendar": {"title": "Vendor renewal", "attendees": ["Priya Shah"]}})
    day = store.get(sid)["started_at"][:10]
    import datetime as dt

    hour_before = (dt.datetime.fromisoformat(store.get(sid)["started_at"]) - dt.timedelta(hours=1)).isoformat()
    rows = client.get("/listen/sessions", headers=GOOD, params={"since": hour_before}).json()["sessions"]
    mine = [r for r in rows if r["id"] == sid][0]
    assert mine["people"] == ["Priya Shah"] and mine["started_at"].startswith(day)
    assert all(r["id"] != sid for r in client.get(
        "/listen/sessions", headers=GOOD, params={"until": "2020-01-01T00:00:00+00:00"}).json()["sessions"])
    assert client.get("/listen/sessions", headers=GOOD, params={"since": "yesterday"}).status_code == 400
    assert [r["id"] for r in client.get("/listen/sessions", headers=GOOD, params={"q": "agreed the price"}).json()["sessions"]] == [sid]
    text = _listen("list", date_from=day, date_to=day)
    assert f"#{sid}" in text and "with Priya Shah" in text
    assert "No conversation in that range" in _listen("list", date_from="2020-01-01", date_to="2020-01-02")


def test_a_memory_says_which_conversation_it_came_from(client):
    from orchestrator import memory_api

    sid = client.post("/listen/sessions", headers=GOOD, json={"title": "Vendor renewal"}).json()["id"]
    client.made.append(sid)
    store.link_memory(987654321, sid)
    items = memory_api._mark_imported([{"id": 987654321, "source": {"kind": "none"}}, {"id": 5, "source": {"kind": "x"}}])
    assert items[0]["source"]["kind"] == "listen" and "Vendor renewal" in items[0]["source"]["label"]
    assert items[1]["source"] == {"kind": "x"}


# ── noise, wrong languages and lost speech (a real 18 minute meeting) ───────

def test_stock_phrases_in_other_languages_and_counting_are_not_speech():
    keep = process._keep
    for junk in ["Дякую за перегляд!", "Дякуємо за перегляд і до зустрічі у наступному відео!",
                 "수고하셨습니다.", "See you in the next video.", "Transcribed by https://otter.ai",
                 "2nd day 4th day 6th day 7th day", "Okay. Okay. Okay. Okay.",
                 "Якщо вам подобається їжа, не забудьте поставити мені лайк і підписатися на канал."]:
        text = process.strip_foreign(junk)
        assert not text or not keep(text, 0.1, -0.3), junk


def test_real_speech_is_kept_and_a_stock_phrase_glued_to_it_is_cut_off():
    assert process.strip_foreign("Дякую за перегляд! Oh, yeah, I get that. So basically it is a 360 view.") \
        == "Oh, yeah, I get that. So basically it is a 360 view."
    assert process.strip_foreign("Es geht um den Lieferschein, nicht um die Rechnung.") \
        == "Es geht um den Lieferschein, nicht um die Rechnung."
    assert process._keep("Okay.", 0.1, -0.3) and process._keep("Okay. Yeah.", 0.1, -0.3)
    assert process._keep("Correct, otherwise it's done, right?", 0.1, -0.4)


def test_a_long_stretch_in_another_script_is_a_conversation_not_noise():
    hindi = "हम लोग कल मिलकर इस प्रोजेक्ट के बारे में बात करेंगे और सब कुछ तय करेंगे"
    assert process.strip_foreign(hindi) == hindi


def test_repeating_text_is_dropped_by_its_compression_ratio():
    assert not process._keep("one two three four five six seven", 0.1, -0.3, 3.1)
    assert process._keep("one two three four five six seven", 0.1, -0.3, 1.4)


def test_the_more_confident_reading_wins_per_line():
    own = [{"start_ms": 0, "end_ms": 4000, "text": "Ja, ich glaube, das ist ein guter Punkt", "lp": -0.9},
           {"start_ms": 5000, "end_ms": 8000, "text": "Der Junge ist nicht dumm", "lp": -0.3}]
    pinned = [{"start_ms": 0, "end_ms": 4100, "text": "Yes, I think that is a good point", "lp": -0.35},
              {"start_ms": 5000, "end_ms": 8000, "text": "The boy is not dumb", "lp": -0.8}]
    out = process.arbitrate(own, pinned)
    assert [r["text"] for r in out] == ["Yes, I think that is a good point", "Der Junge ist nicht dumm"]


def test_a_stretch_only_one_reading_heard_is_kept_once():
    own = [{"start_ms": 0, "end_ms": 2000, "text": "Hello there", "lp": -0.3}]
    pinned = [{"start_ms": 0, "end_ms": 2000, "text": "Hello there", "lp": -0.3},
              {"start_ms": 6000, "end_ms": 9000, "text": "We need GitLab access", "lp": -0.4}]
    out = process.arbitrate(own, pinned)
    assert [r["text"] for r in out] == ["Hello there", "We need GitLab access"]


def test_the_main_language_is_learned_from_long_stretches_only(monkeypatch):
    monkeypatch.delenv("AANYA_LISTEN_LANGUAGE", raising=False)
    process._LANG_VOTES.pop(991, None)
    process._vote(991, "english", 40.0)
    process._vote(991, "german", 3.0)
    assert process.primary_language(991) == "en"
    monkeypatch.setenv("AANYA_LISTEN_LANGUAGE", "de")
    assert process.primary_language(991) == "de"


def test_a_piece_that_came_back_in_another_language_is_read_again_in_the_main_one(monkeypatch):
    monkeypatch.delenv("AANYA_LISTEN_LANGUAGE", raising=False)
    process._LANG_VOTES.pop(992, None)
    process._vote(992, "english", 60.0)
    asked = []

    class Res:
        def __init__(self, language, text, lp):
            self.language = language
            self.words = []
            self.segments = [{"start": 0.0, "end": 3.0, "text": text, "avg_logprob": lp,
                              "no_speech_prob": 0.05, "compression_ratio": 1.2}]
            self.text = text

    def ask(file_tuple, prompt, language=None):
        asked.append(language)
        return Res("english", "We need GitLab access.", -0.3) if language == "en" else \
            Res("german", "Wir brauchen GitLab Zugriff, das ist ein guter Punkt.", -0.9)

    monkeypatch.setattr(process, "_ask_well", ask)
    rows = process._read_pass(("p.wav", b"", "audio/wav"), "", None, 992)
    assert asked == [None, "en"]
    assert [r["text"] for r in rows] == ["We need GitLab access."]


def test_a_session_spoken_in_another_script_keeps_its_short_lines():
    assert process.strip_foreign("ठीक है", keep_foreign=True) == "ठीक है"
    assert process.strip_foreign("ठीक है") == ""
