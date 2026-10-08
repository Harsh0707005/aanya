"""Learn mode: privacy filter, timeline, keyframes, extraction parsing, persistence
into the existing stores, the API routes, the learn_mode tool, and the full
pipeline on a real (tiny, generated) video. Model calls are always faked.
DB tests use the scratch database (agent_test) and clean up after themselves."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import subprocess
import uuid

import numpy as np
import pytest

from orchestrator.learn import extract, persist, privacy, process, store, timeline
from orchestrator.providers.base import Response

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}
SCRATCH = (os.environ.get("DATABASE_URL") or "").rstrip("/").rsplit("/", 1)[-1] == "agent_test"
needs_db = pytest.mark.skipif(not SCRATCH, reason="needs DATABASE_URL pointing at agent_test")


def fake_embed(text: str):
    v = np.zeros(256, dtype=np.float32)
    for w in (text or "").lower().replace(".", " ").replace(",", " ").split():
        v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 256] += 1.0
    n = np.linalg.norm(v)
    return (v / n).tolist() if n else v.tolist()


# ── privacy ──────────────────────────────────────────────────────────────

def test_secure_field_text_is_redacted():
    ev = privacy.scrub_event({"type": "typed", "t_ms": 1, "text": "hunter2!", "secure": False,
                              "field": {"role": "AXTextField", "subrole": "AXSecureTextField", "title": "Password"}})
    assert ev["text"] == "<redacted>" and ev["secure"] is True and ev["length"] == 8


def test_password_labelled_field_and_otp_and_token_are_redacted():
    by_label = privacy.scrub_event({"type": "typed", "t_ms": 1, "text": "abc", "field": {"label": "Enter your passcode"}})
    otp = privacy.scrub_event({"type": "typed", "t_ms": 1, "text": "482913", "field": {"title": "Code"}})
    tok = privacy.scrub_event({"type": "typed", "t_ms": 1, "text": "sk_Live9dQ!x7Zp2Lm4", "field": {}})
    for ev in (by_label, otp, tok):
        assert ev["text"] == "<redacted>"


def test_normal_text_kept_clipboard_dropped_secure_value_stripped():
    kept = privacy.scrub_event({"type": "typed", "t_ms": 1, "text": "attendance report", "field": {"title": "Search"}})
    assert kept["text"] == "attendance report"
    assert privacy.scrub_event({"type": "clipboard", "t_ms": 1, "text": "secret"}) is None
    click = privacy.scrub_event({"type": "click", "t_ms": 1, "element": {"role": "AXTextField", "secure": True, "value": "pw"}})
    assert "value" not in click["element"]


# ── timeline ─────────────────────────────────────────────────────────────

EVENTS = """{"type":"start","t_ms":0}
{"type":"app","t_ms":5,"bundle_id":"com.google.Chrome","name":"Google Chrome"}
{"type":"url","t_ms":800,"url":"https://portal.example.edu/home","title":"Home"}
{"type":"window","t_ms":900,"title":"Home ◐","bundle_id":"com.google.Chrome"}
{"type":"window","t_ms":1900,"title":"Home ◑","bundle_id":"com.google.Chrome"}
{"type":"click","t_ms":5000,"x":10,"y":20,"button":"left","element":{"role":"AXLink","title":"Academics"}}
{"type":"url","t_ms":5600,"url":"https://portal.example.edu/academics/attendance","title":"Attendance"}
{"type":"typed","t_ms":9000,"text":"CS101","field":{"title":"Course"},"end":"return"}
{"type":"url","t_ms":9100"""   # torn last line from a killed recorder


def test_parse_normalize_merge_and_render():
    evs = timeline.parse_events(EVENTS)
    assert len(evs) == 8  # torn line ignored
    norm = timeline.normalize(evs)
    assert sum(1 for e in norm if e["type"] == "window") == 1  # spinner-only title change collapsed
    items = timeline.merge(evs, [{"start": 4.5, "end": 6.0, "text": "If you want attendance, go to Academics."}])
    kinds = [i.kind for i in items]
    assert kinds.index("say") < kinds.index("click")
    text = timeline.render(items)
    assert 'user says: "If you want attendance' in text
    assert 'left click on "Academics" link' in text
    assert "browser at https://portal.example.edu/academics/attendance" in text


def test_keyframes_settle_dedupe_and_cap():
    items = timeline.merge(timeline.parse_events(EVENTS), [])
    frames = timeline.select_keyframes(items, 12000)
    ts = [f["t_ms"] for f in frames]
    assert ts == sorted(ts)
    assert all(b - a >= 1500 for a, b in zip(ts, ts[1:]))
    assert any(5600 <= t <= 7000 for t in ts)  # after the click / url change, not at it
    many = [timeline.Item(i * 2000, "click", {}) for i in range(200)]
    capped = timeline.select_keyframes(many, 400000, cap=40)
    assert len(capped) == 40


def test_chunks_split_frames_and_cover_timeline():
    items = timeline.merge(timeline.parse_events(EVENTS), [])
    frames = [{"t_ms": t, "reason": "click"} for t in range(0, 30000, 2000)]
    chs = timeline.chunks(items, frames, per_chunk=10)
    assert [len(c["frames"]) for c in chs] == [10, 5]
    assert chs[0]["start_ms"] == 0 and chs[1]["end_ms"] is None


# ── extraction ───────────────────────────────────────────────────────────

KNOWLEDGE = {
    "title": "Attendance on the portal", "summary": "Shows where attendance lives.", "topic": "college portal",
    "sites": [{"host": "portal.example.edu", "landmarks": [
        {"kind": "page", "note": "Attendance: Academics > Attendance (https://portal.example.edu/academics/attendance)"},
        {"kind": "bogus", "note": "kind gets coerced"}, {"note": ""}]}],
    "apps": [{"app": "Excel", "notes": [{"kind": "path", "note": "Export via File > Export"}]}],
    "procedures": [{"title": "Check attendance", "description": "Open the attendance page", "where": "portal.example.edu",
                    "params": [{"name": "course", "description": "course code"}, {"name": "unused"}],
                    "steps": [{"tool": "browser_navigate", "arguments": {"url": "https://portal.example.edu/academics/attendance"}},
                              {"tool": "browser_type", "arguments": {"element": "Course", "text": "{{course}}"}},
                              {"tool": "rm_rf", "arguments": {}}],
                    "steps_text": ["Open the attendance page", "Type the course code"]}],
    "facts": ["Attendance is under Academics"],
}


class FakeVision:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, messages, tools=None, system=None):
        self.calls.append({"messages": messages, "tools": tools, "system": system})
        return Response(content=self.replies.pop(0), tool_calls=[], model="fake-vision")


def test_normalize_drops_malformed_and_unknown_tools():
    k = extract.normalize(KNOWLEDGE)
    assert [lm["kind"] for lm in k["sites"][0]["landmarks"]] == ["page", "note"]
    assert [s["tool"] for s in k["procedures"][0]["steps"]] == ["browser_navigate", "browser_type"]
    assert extract.normalize(None, "topic x")["title"] == "topic x"


def test_extract_single_chunk_sends_images_and_no_tools():
    fv = FakeVision(["Here you go:\n" + json.dumps(KNOWLEDGE)])
    chunks = [{"frames": [{"t_ms": 1000, "reason": "url"}, {"t_ms": 3000, "reason": "click"}], "text": "[00:01] x"}]
    out = extract.extract(chunks, {1000: "QUJD", 3000: "REVG"}, topic="college portal", provider=fv)
    assert out["title"] == "Attendance on the portal"
    assert len(fv.calls) == 1 and fv.calls[0]["tools"] is None
    msg = fv.calls[0]["messages"][0]
    assert msg.images == ["QUJD", "REVG"] and "college portal" in msg.content


def test_extract_multi_chunk_merges_with_one_text_call():
    part = json.dumps(KNOWLEDGE)
    fv = FakeVision([part, part, json.dumps({**KNOWLEDGE, "title": "Merged"})])
    chunks = [{"frames": [{"t_ms": 1, "reason": "a"}], "text": "a"}, {"frames": [{"t_ms": 2, "reason": "b"}], "text": "b"}]
    out = extract.extract(chunks, {1: "QQ==", 2: "Qg=="}, provider=fv)
    assert len(fv.calls) == 3 and fv.calls[2]["messages"][0].images == []
    assert out["title"] == "Merged"


# ── persistence + retrieval (scratch DB) ─────────────────────────────────

@pytest.fixture
def unique_host():
    host = f"lp{uuid.uuid4().hex[:8]}.edu"
    yield host
    from orchestrator import app_memory, site_memory

    site_memory.forget(host)
    app_memory.forget("LearnTestApp")


@needs_db
def test_persist_writes_site_map_workflow_and_memory(monkeypatch, unique_host):
    from orchestrator import site_memory
    from orchestrator.tools import memory_self, workflow_manage
    from orchestrator.workflows import retrieval as wf_retrieval
    from orchestrator.workflows import store as wf_store

    monkeypatch.setattr(workflow_manage, "embed", fake_embed)
    monkeypatch.setattr(wf_retrieval, "embed", fake_embed)
    remembered = []
    monkeypatch.setattr(memory_self, "_remember", lambda c, type="user", entities=None: remembered.append((c, entities)) or "Saved to memory (#1).")
    k = json.loads(json.dumps(KNOWLEDGE).replace("portal.example.edu", unique_host).replace("Excel", "LearnTestApp"))
    k["procedures"][0]["title"] = f"Check attendance {unique_host}"
    saved = persist.persist(extract.normalize(k), session_id=7)
    try:
        assert saved["site_landmarks"] >= 2 and saved["hosts"] == [unique_host]
        assert saved["app_notes"] == 1
        assert saved["workflows"] and saved["workflows"][0]["id"]
        assert any("learn session #7" in c for c, _ in remembered)
        # A later request naming the site gets the learned map before navigating.
        brand = unique_host.split(".")[0]
        assert "Academics > Attendance" in site_memory.maps_for_query(f"what is my attendance on {brand}")
        # ...and the learned procedure comes back as a saved workflow pointer.
        wf = wf_retrieval.relevant_workflows("check my attendance on the portal")
        assert f"Check attendance {unique_host}" in wf and "Steps:" in wf
        row = wf_store.get(saved["workflows"][0]["id"])
        assert row["mode"] == "guided" and json.loads(row["params"])[0]["name"] == "course"
    finally:
        for w in saved["workflows"]:
            if w.get("id"):
                wf_store.delete(w["id"])


@needs_db
def test_core_run_injects_learned_map_and_workflow(monkeypatch, unique_host):
    from orchestrator import core
    from orchestrator.tools import memory_self, workflow_manage
    from orchestrator.workflows import retrieval as wf_retrieval
    from orchestrator.workflows import store as wf_store

    monkeypatch.setattr(workflow_manage, "embed", fake_embed)
    monkeypatch.setattr(wf_retrieval, "embed", fake_embed)
    monkeypatch.setattr(memory_self, "_remember", lambda *a, **k: "Saved to memory (#1).")
    k = json.loads(json.dumps(KNOWLEDGE).replace("portal.example.edu", unique_host))
    k["procedures"][0]["title"] = f"Check attendance {unique_host}"
    saved = persist.persist(extract.normalize(k))
    seen = {}

    class P:
        def complete(self, messages, tools=None, system=None):
            seen["text"] = (system or "") + "\n".join(m.content or "" for m in messages)
            return Response(content="ok", tool_calls=[], model="fake")

    monkeypatch.setattr(core, "load_provider", lambda *a, **kw: P())
    monkeypatch.setattr(core.retrieval, "relevant_memories", lambda *a, **kw: "")
    try:
        brand = unique_host.split(".")[0]
        core.run(f"check my attendance on the {brand} portal")
        assert "Academics > Attendance" in seen["text"]          # site map
        assert f"Check attendance {unique_host}" in seen["text"]  # saved workflow pointer
    finally:
        for w in saved["workflows"]:
            if w.get("id"):
                wf_store.delete(w["id"])


# ── store scoping ────────────────────────────────────────────────────────

@needs_db
def test_sessions_are_user_scoped(tmp_path, monkeypatch):
    from orchestrator import user_scope

    monkeypatch.setenv("AANYA_LEARN_DIR", str(tmp_path))
    a, b = uuid.uuid4(), uuid.uuid4()
    with user_scope.acting_as(a):
        sid = store.create("alice portal")
        assert store.get(sid)["topic"] == "alice portal"
    with user_scope.acting_as(b):
        assert store.get(sid) is None
        assert all(r["id"] != sid for r in store.list_sessions())
        assert store.delete(sid) is False
    with user_scope.acting_as(a):
        assert store.delete(sid) is True


# ── API ──────────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.setenv("AANYA_LEARN_DIR", str(tmp_path))
    import orchestrator.server as srv

    importlib.reload(srv)
    return TestClient(srv.app)


def test_learn_routes_need_auth(client):
    assert client.get("/learn/sessions").status_code == 401
    assert client.post("/learn/sessions", files={"events": ("e.jsonl", b"{}")}).status_code == 401


@needs_db
def test_upload_list_get_delete(client, monkeypatch, tmp_path):
    from orchestrator.learn import api as learn_api

    started = []
    monkeypatch.setattr(learn_api.process, "start_background", lambda sid, user_id=None: started.append(sid))
    r = client.post("/learn/sessions", headers=GOOD,
                    data={"topic": "college portal", "meta": json.dumps({"duration_ms": 1234}), "device": "mac"},
                    files={"events": ("events.jsonl", EVENTS.encode()), "video": ("screen.mp4", b"\x00" * 10)})
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    try:
        assert started == [sid]
        assert (tmp_path / str(sid) / "events.jsonl").exists() and (tmp_path / str(sid) / "screen.mp4").exists()
        assert json.loads((tmp_path / str(sid) / "meta.json").read_text())["topic"] == "college portal"
        listed = client.get("/learn/sessions", headers=GOOD).json()["sessions"]
        assert any(s["id"] == sid and s["status"] == "processing" for s in listed)
        assert client.get(f"/learn/sessions/{sid}", headers=GOOD).json()["duration_ms"] == 1234
    finally:
        assert client.delete(f"/learn/sessions/{sid}", headers=GOOD).json()["deleted"] is True
    assert client.get(f"/learn/sessions/{sid}", headers=GOOD).status_code == 404
    assert not (tmp_path / str(sid)).exists()


# ── the learn_mode tool ──────────────────────────────────────────────────

def test_tool_without_a_connected_mac_says_so(monkeypatch):
    from orchestrator.tools import learn_mode

    monkeypatch.setattr(learn_mode, "_device", lambda: ("u", None))
    out = learn_mode._learn_mode("start", topic="portal")
    assert out.startswith("error:") and "desktop app" in out


def test_tool_forwards_start_stop_to_the_users_mac(monkeypatch):
    from orchestrator import device_link, device_registry, user_scope
    from orchestrator.tools import learn_mode

    uid = str(user_scope.effective_user_id())
    info = device_registry.DeviceInfo(device_id="mac-1", bridge_port=0, name="Mac", user_id=uid,
                                      transport="ws", capabilities=("run_shell", "learn_mode"))
    other = device_registry.DeviceInfo(device_id="mac-0", bridge_port=0, name="Old", user_id=uid,
                                       transport="ws", capabilities=("run_shell",))
    monkeypatch.setattr(device_registry.registry, "list_live", lambda u: [other, info] if u == uid else [])
    calls = []

    def fake_call(user_id, device_id, tool, args, timeout_s=60.0):
        calls.append((user_id, device_id, tool, args))
        return {"ok": True, "payload": {"text": f"{args['action']} ok"}}

    monkeypatch.setattr(device_link.hub, "call", fake_call)
    assert learn_mode._learn_mode("start", topic="grades") == "start ok"
    assert learn_mode._learn_mode("stop") == "stop ok"
    assert calls[0] == (uid, "mac-1", "learn_mode", {"action": "start", "topic": "grades"})
    assert calls[1][3] == {"action": "stop"}


def test_tool_is_registered_and_allowed_for_platform_users():
    from orchestrator.tools import load_tools, policy, registry

    load_tools()
    assert "learn_mode" in registry.registered_names()
    assert policy.classify(type("T", (), {"name": "learn_mode", "runs_on": "server"})()) == policy.PLATFORM


@needs_db
def test_nothing_demonstrated_is_not_learned(tmp_path, monkeypatch):
    monkeypatch.setenv("AANYA_LEARN_DIR", str(tmp_path))
    monkeypatch.setattr(process, "transcribe", lambda wav: [])
    sid = store.create("idle")
    d = store.session_dir(sid)
    d.mkdir(parents=True)
    (d / "events.jsonl").write_text('{"type":"app","t_ms":1,"bundle_id":"com.apple.Terminal"}\n'
                                    '{"type":"window","t_ms":900,"title":"logs"}\n')
    fv = FakeVision([])
    try:
        assert process.process_session(sid, provider=fv) is None
        row = store.get(sid)
        assert row["status"] == "failed" and "Nothing to learn" in row["error"]
        assert fv.calls == []  # no model call, nothing persisted
    finally:
        store.delete(sid)


# ── the whole pipeline on a real tiny video ──────────────────────────────

@needs_db
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_process_session_end_to_end(tmp_path, monkeypatch, unique_host):
    from orchestrator.tools import memory_self, workflow_manage
    from orchestrator.workflows import store as wf_store

    monkeypatch.setenv("AANYA_LEARN_DIR", str(tmp_path))
    monkeypatch.delenv("AANYA_LEARN_KEEP_RAW", raising=False)
    monkeypatch.setattr(workflow_manage, "embed", fake_embed)
    monkeypatch.setattr(memory_self, "_remember", lambda *a, **k: "Saved to memory (#1).")
    monkeypatch.setattr(process, "transcribe", lambda wav: [{"start": 4.5, "end": 6, "text": "Attendance is under Academics."}])
    sid = store.create("portal")
    d = store.session_dir(sid)
    d.mkdir(parents=True)
    # 8 s test pattern with a sine tone, like the recorder's H.264 + AAC output.
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x400:rate=2",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "8", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(d / "screen.mp4")], check=True)
    (d / "events.jsonl").write_text(EVENTS.replace("portal.example.edu", unique_host)
                                    + '\n{"type":"typed","t_ms":7000,"text":"pa55word","field":{"subrole":"AXSecureTextField"}}\n')
    (d / "meta.json").write_text(json.dumps({"topic": "portal", "duration_ms": 8000}))
    k = json.loads(json.dumps(KNOWLEDGE).replace("portal.example.edu", unique_host))
    k["procedures"][0]["title"] = f"Check attendance {unique_host}"
    fv = FakeVision([json.dumps(k)])
    try:
        out = process.process_session(sid, provider=fv)
        assert out is not None, store.get(sid)
        row = store.get(sid)
        assert row["status"] == "learned" and row["summary"]
        assert row["knowledge"]["keyframes"] >= 3 and row["knowledge"]["saved"]["site_landmarks"] >= 2
        # Real frames reached the model; the narration is in the timeline it saw.
        msg = fv.calls[0]["messages"][0]
        assert len(msg.images) >= 3 and "Attendance is under Academics" in msg.content
        # Raw video gone, scrubbed log + keyframes kept, no plaintext password anywhere.
        assert not (d / "screen.mp4").exists() and list((d / "keyframes").glob("*.jpg"))
        assert "pa55word" not in (d / "events.jsonl").read_text()
        assert "pa55word" not in msg.content
    finally:
        for w in ((store.get(sid) or {}).get("knowledge") or {}).get("saved", {}).get("workflows", []):
            if w.get("id"):
                wf_store.delete(w["id"])
        store.delete(sid)
