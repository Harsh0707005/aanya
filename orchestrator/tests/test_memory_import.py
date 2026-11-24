"""Bringing memory over from another assistant: reading ChatGPT and Claude
exports, planning the work, the background job, labels, undo and isolation.

The model and the embeddings are stand-ins; nothing leaves the machine. The
store tests run against the scratch database under fresh user ids.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from orchestrator import db, user_scope
from orchestrator.memory_import import parse, process, prompts, store

needs_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")
A, B = uuid.uuid4(), uuid.uuid4()


def _chatgpt_conv(title, turns, when=1_760_000_000.0, instructions=None):
    mapping = {}
    if instructions:
        mapping["ctx"] = {"message": {"author": {"role": "user"}, "create_time": when,
                                      "content": {"content_type": "user_editable_context",
                                                  "user_profile": instructions[0], "user_instructions": instructions[1]}}}
    for i, (role, text) in enumerate(turns):
        mapping[f"n{i}"] = {"message": {"author": {"role": role}, "create_time": when + i,
                                        "content": {"content_type": "text", "parts": [text, {"asset": "img"}]}}}
    mapping["sys"] = {"message": None}
    return {"title": title, "create_time": when, "update_time": when + 50, "mapping": mapping}


def _zip(tmp_path, name, members: dict) -> "os.PathLike":
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        for member, obj in members.items():
            zf.writestr(member, obj if isinstance(obj, str) else json.dumps(obj))
    return p


# ------------------------------------------------------------------ reading

def test_chatgpt_export_reads_the_persons_words_and_instructions_once(tmp_path):
    ins = ("I am a nurse in Pune who works nights.", "Always answer in short bullet points.")
    convs = [
        _chatgpt_conv("Shift plan", [("user", "I work night shifts at Ruby Hall and need a sleep plan for them."),
                                     ("assistant", "A" * 900), ("user", "yes, go with the second one")], instructions=ins),
        _chatgpt_conv("Other", [("user", "My sister Meera is moving to Berlin in June and I am helping her pack.")],
                      when=1_700_000_000.0, instructions=ins),
        _chatgpt_conv("Tiny", [("user", "hi")]),
    ]
    path = _zip(tmp_path, "export.zip", {"conversations.json": convs, "user.json": {"email": "x@example.test"},
                                         "chat.html": "<html></html>"})
    docs = list(parse.read(path))
    stated = [d for d in docs if d["kind"] == "stated"]
    chats = [d for d in docs if d["kind"] == "chat"]
    assert sorted(d["text"] for d in stated) == sorted(ins)          # once, not once per conversation
    assert len(chats) == 2                                            # "hi" is not worth a model call
    first = next(d for d in chats if d["title"] == "Shift plan")
    assert "User: I work night shifts at Ruby Hall" in first["text"]
    assert "User: yes, go with the second one" in first["text"]
    reply = next(l for l in first["text"].splitlines() if l.startswith("Assistant: "))
    assert len(reply) < 300                                           # replies are clipped, context only
    assert first["at"].year == 2025


def test_claude_export_reads_chats_projects_and_memories(tmp_path):
    convs = [{"uuid": "u1", "name": "Thesis", "created_at": "2026-03-01T10:00:00Z", "updated_at": "2026-03-02T10:00:00Z",
              "chat_messages": [
                  {"sender": "human", "text": "My thesis at IIT Madras is on graph neural networks for traffic."},
                  {"sender": "assistant", "text": "Sounds good."},
                  {"sender": "human", "text": "", "content": [{"type": "text", "text": "My advisor is Dr Rao and she wants a draft by May."}]}]}]
    projects = [{"name": "Shop site", "description": "Online store for my mother's saree shop.",
                 "prompt_template": "Use British spelling. Never suggest paid plugins.", "docs": []}]
    memories = [{"conversations_memory": "The user is vegetarian and lives in Chennai.", "account": "skip-me-1234567890"}]
    path = _zip(tmp_path, "data.zip", {"conversations.json": convs, "projects.json": projects,
                                       "memories.json": memories, "users.json": [{"email_address": "x@example.test"}]})
    docs = list(parse.read(path))
    chat = next(d for d in docs if d["kind"] == "chat")
    assert "IIT Madras" in chat["text"] and "Dr Rao" in chat["text"] and chat["title"] == "Thesis"
    stated = "\n".join(d["text"] for d in docs if d["kind"] == "stated")
    assert "saree shop" in stated and "British spelling" in stated
    assert "vegetarian" in stated and "skip-me" not in stated


def test_plain_text_and_bad_files(tmp_path):
    p = tmp_path / "handover.md"
    p.write_text("## Who I am\nThe user is a baker in Leeds who opens at 6am.\n")
    docs = list(parse.read(p))
    assert len(docs) == 1 and docs[0]["kind"] == "stated" and "baker" in docs[0]["text"]
    with pytest.raises(ValueError):
        list(parse.read(_zip(tmp_path, "wrong.zip", {"photos/readme.txt": "nope"})))
    empty = tmp_path / "e.txt"
    empty.write_text("  ")
    with pytest.raises(ValueError):
        list(parse.read(empty))


def test_a_large_conversations_file_is_read_item_by_item():
    items = [{"mapping": {}, "n": i, "pad": "x" * 500} for i in range(200)]
    seen = [o["n"] for o in parse.iter_json_array(io.StringIO(json.dumps(items)), chunk=257)]
    assert seen == list(range(200))


# ----------------------------------------------------------------- planning

def test_plan_puts_stated_first_newest_chats_next_and_counts_what_it_skips():
    now = datetime.now(timezone.utc)
    docs = [{"kind": "chat", "title": f"c{i}", "at": now - timedelta(days=i), "text": "u" * 5000} for i in range(10)]
    docs.append({"kind": "stated", "title": "s", "at": None, "text": "\n".join(["line " * 20] * 300)})
    parts, skipped = process.plan(docs, max_chars=30_000 + 30_000)
    assert parts[0][0]["kind"] == "stated"
    chat_titles = [d["title"] for p in parts for d in p if d["kind"] == "chat"]
    assert chat_titles == [f"c{i}" for i in range(len(chat_titles))]   # newest first
    assert skipped == 10 - len(chat_titles) and skipped > 0
    assert all(sum(len(d["text"]) for d in p) <= 21_000 for p in parts)


def test_the_transfer_prompt_covers_what_a_handover_needs():
    p = prompts.TRANSFER_PROMPT
    for must in ("## Who I am", "## People", "## How I like you to work", "(inferred)", "third person", "passwords"):
        assert must in p


# -------------------------------------------------------------- the job

class _FakeModel:
    def __init__(self, facts=None, fail=False):
        self.calls, self.facts, self.fail = [], facts, fail

    def complete(self, messages, tools=None, system=None):
        self.calls.append(messages[0].content)
        if self.fail:
            raise RuntimeError("model down")
        facts = self.facts if self.facts is not None else []
        return SimpleNamespace(content=json.dumps({"facts": facts}), tool_calls=[])


def _fake_embed(text):
    h = hashlib.sha256(text.encode()).digest()
    v = [((h[i % 32] / 255.0) - 0.5) for i in range(1536)]
    v[h[0] % 1536] += 5.0          # make different texts clearly different
    v[(h[1] * 7) % 1536] -= 5.0
    return v


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AANYA_IMPORT_DIR", str(tmp_path / "imports"))
    from orchestrator.memory import consolidate

    monkeypatch.setattr(consolidate, "embed", _fake_embed)
    tag = f"zq{uuid.uuid4().hex[:10]}"
    yield SimpleNamespace(tag=tag, tmp=tmp_path)
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM memory_origins WHERE memory_id IN (SELECT id FROM memories WHERE content LIKE %s)", (f"%{tag}%",))
            cur.execute("DELETE FROM memories WHERE content LIKE %s", (f"%{tag}%",))
            cur.execute("DELETE FROM memory_imports WHERE user_id IN (%s, %s)", (A, B))
        conn.commit()
    finally:
        conn.close()


def _facts(tag):
    return [
        {"type": "user", "content": f"The user is a nurse in Pune who works nights {tag}.", "confidence": 0.95,
         "entities": ["Ruby Hall"], "doc": 1},
        {"type": "project", "content": f"As of 2023 the shop site is currently in progress {tag}.", "confidence": 0.9,
         "entities": [], "doc": 2},
        {"type": "nonsense", "content": f"dropped, bad type {tag}", "doc": 1},
        {"type": "user", "content": "short", "doc": 1},
    ]


@needs_db
def test_an_import_saves_labelled_memories_and_can_be_undone(env):
    from orchestrator import memory_api
    from orchestrator.memory_import import api

    old = 1_600_000_000.0
    path = _zip(env.tmp, "export.zip", {"conversations.json": [
        _chatgpt_conv("New", [("user", "I work night shifts at Ruby Hall and need a sleep plan for them.")], instructions=("I am a nurse in Pune who works nights.", "")),
        _chatgpt_conv("Old", [("user", "The shop site is still in progress and I want it live soon please.")], when=old),
    ]})
    model = _FakeModel(_facts(env.tag))
    with user_scope.acting_as(A):
        iid = store.create("chatgpt", filename="export.zip")
        folder = store.import_dir(iid)
        folder.mkdir(parents=True)
        (folder / "upload.zip").write_bytes(open(path, "rb").read())
        row = process.process_import(iid, provider=model)
        assert row["status"] == "done" and row["conversations"] == 2 and row["saved"] >= 2
        assert not folder.exists()                                   # the raw export is deleted after success
        ids = store.memory_ids(iid)
        items = memory_api.list_items(section="about", q=env.tag)["items"] + memory_api.list_items(section="work", q=env.tag)["items"]
        assert items and all(i["source"]["label"] == "Imported from ChatGPT" for i in items)
        assert all(i["confirmed"] is False for i in items)           # never trusted like something told directly
        pub = api.list_imports()
        assert pub["imports"][0]["name"] == "ChatGPT" and pub["active"] == 0
        # another user sees none of it
        with user_scope.acting_as(B):
            assert store.get(iid) is None and api.list_imports()["imports"] == []
            assert memory_api.list_items(section="about", q=env.tag)["items"] == []
        out = api.delete_import(iid, forget=True)
        assert out["memories_removed"] == len(ids)
        assert memory_api.list_items(section="about", q=env.tag)["items"] == []
        assert store.get(iid) is None
    assert "User: I work night shifts" in "\n".join(model.calls)


@needs_db
def test_old_time_sensitive_facts_go_straight_to_needs_a_look(env):
    from orchestrator import memory_api

    p = env.tmp / "old.json"
    p.write_text(json.dumps([_chatgpt_conv("Old", [("user", "The shop site is still in progress and I want it live soon please.")], when=1_600_000_000.0)]))
    model = _FakeModel([{"type": "project", "content": f"The shop site is currently in progress {env.tag}.", "confidence": 0.9, "doc": 1}])
    with user_scope.acting_as(A):
        iid = store.create("claude", filename="old.json")
        folder = store.import_dir(iid)
        folder.mkdir(parents=True)
        (folder / "upload.json").write_text(p.read_text())
        assert process.process_import(iid, provider=model)["saved"] == 1
        review = memory_api.list_items(section="review", q=env.tag)["items"]
        assert len(review) == 1 and review[0]["status"] == "may_be_outdated"
        assert review[0]["source"]["label"] == "Imported from Claude"


@needs_db
def test_failures_are_reported_and_the_file_is_kept_for_a_retry(env):
    from orchestrator.memory_import import api

    with user_scope.acting_as(A):
        iid = store.create("other", kind="text", label="Gemini")
        folder = store.import_dir(iid)
        folder.mkdir(parents=True)
        (folder / "upload.txt").write_text("The user is a baker in Leeds who opens at six every morning.")
        row = process.process_import(iid, provider=_FakeModel(fail=True))
        assert row["status"] == "failed" and "Try again" in row["error"]
        pub = api.get_import(iid)
        assert pub["can_retry"] is True and pub["name"] == "Gemini"
        row = process.process_import(iid, provider=_FakeModel([{"type": "user", "content": f"The user is a baker in Leeds {env.tag}.", "doc": 1}]))
        assert row["status"] == "done" and row["saved"] == 1


@needs_db
def test_an_unreadable_file_fails_with_a_plain_reason(env):
    with user_scope.acting_as(A):
        iid = store.create("chatgpt", filename="x.zip")
        folder = store.import_dir(iid)
        folder.mkdir(parents=True)
        with zipfile.ZipFile(folder / "upload.zip", "w") as zf:
            zf.writestr("photos/a.txt", "x")
        row = process.process_import(iid, provider=_FakeModel())
        assert row["status"] == "failed" and "no conversations file" in row["error"]


@needs_db
def test_routes_validate_input(env):
    from fastapi import HTTPException

    from orchestrator.memory_import import api

    with user_scope.acting_as(A):
        with pytest.raises(HTTPException) as e:
            api.text_import(api.TextBody(source="other", text="too short"))
        assert e.value.status_code == 400
        with pytest.raises(HTTPException) as e:
            api.text_import(api.TextBody(source="telepathy", text="x" * 100))
        assert e.value.status_code == 400
        with pytest.raises(HTTPException) as e:
            api.browser_import(api.BrowserBody(source="other"))
        assert e.value.status_code == 400
        with pytest.raises(HTTPException) as e:
            api.get_import(987654321)
        assert e.value.status_code == 404
        assert "## Who I am" in api.transfer_prompt()["prompt"]


@needs_db
def test_the_tool_starts_an_import_from_pasted_text(env, monkeypatch):
    from orchestrator.tools import import_memory as tool

    started = []
    monkeypatch.setattr(process, "start_background", lambda iid, user_id=None: started.append(iid))
    with user_scope.acting_as(A):
        assert tool._import_memory(source="nope").startswith("error")
        assert tool._import_memory(source="other", text="hi").startswith("error")
        out = tool._import_memory(source="other", label="Gemini", text="The user is a baker in Leeds who opens at six every morning.")
        assert "Started import" in out and len(started) == 1
        assert (store.import_dir(started[0]) / "upload.txt").exists()
        assert "Gemini" in tool._import_memory(source="other", action="status")


# ------------------------------------------- "let aanya get it" must stop and ask

class _FakeTask:
    def __init__(self, tid):
        import threading

        self.id, self.cancel_event, self._done = tid, threading.Event(), False

    def is_terminal(self):
        return self._done


@pytest.fixture
def fetch(env, monkeypatch):
    """start_fetch with the task runner stood in: no real task, no browser."""
    from orchestrator.tasks import runner

    made = []

    def fake_dispatch(title, request, voice=True, **k):
        t = _FakeTask(f"t{len(made) + 1}")
        made.append((t, request))
        return t

    monkeypatch.setattr(runner, "dispatch", fake_dispatch)
    monkeypatch.setattr(runner, "add_event_listener", lambda fn: 1)
    monkeypatch.setattr(runner, "registry", lambda: SimpleNamespace(get=lambda tid: next((t for t, _ in made if t.id == tid), None)))
    process._fetches.clear()
    yield made
    process._fetches.clear()


@needs_db
def test_the_fetch_task_can_say_what_it_needs_and_is_stopped(fetch, monkeypatch):
    from orchestrator.memory_import import api
    from orchestrator.tasks import progress
    from orchestrator.tools import import_memory as tool

    with user_scope.acting_as(A):
        row = api.browser_import(api.BrowserBody(source="chatgpt"))
        assert row["status"] == "waiting" and row["task_id"] == "t1"
        task, brief = fetch[0]
        assert "need_user" in brief and "stop" in brief.lower() and f"import_id={row['id']}" in brief
        monkeypatch.setattr(progress, "current_task_id", lambda: "t1")
        assert tool._import_memory(source="chatgpt", import_id=row["id"], action="need_user", message="x").startswith("error")
        out = tool._import_memory(source="chatgpt", import_id=row["id"], action="need_user",
                                  message="Sign in to ChatGPT in my browser, then press Try again.")
        assert "STOP" in out and task.cancel_event.is_set()          # it cannot go on wandering
        got = api.get_import(row["id"])
        assert got["status"] == "needs_you" and got["message"].startswith("Sign in to ChatGPT")
        assert got["can_fetch_again"] is True and got["error"] is None
        assert api.list_imports()["active"] == 0
        # the person did their part: the SAME import goes again
        again = api.fetch_again(row["id"])
        assert again["status"] == "waiting" and again["task_id"] == "t2" and again["message"] is None
        assert api.browser_import(api.BrowserBody(source="chatgpt"))["id"] == row["id"]


@needs_db
def test_a_fetch_that_ends_or_runs_out_of_time_hands_over_instead_of_spinning(fetch):
    from orchestrator.memory_import import api

    with user_scope.acting_as(A):
        row = api.browser_import(api.BrowserBody(source="claude"))
        task = fetch[0][0]
        task._done = True
        process._on_task_event("done", task)                          # ended without handing in a file
        got = api.get_import(row["id"])
        assert got["status"] == "needs_you" and "Claude" in got["message"] and "drop it here" in got["message"]

        api.fetch_again(row["id"])
        task2 = fetch[1][0]
        process._settle(task2.id, timed_out=True)                     # still waiting when time ran out
        assert task2.cancel_event.is_set()
        assert api.get_import(row["id"])["status"] == "needs_you"

        # a fetch that DID hand in a file is left alone when its task ends
        api.fetch_again(row["id"])
        store.update(row["id"], status="processing", stage="reading")
        process._on_task_event("done", fetch[2][0])
        assert api.get_import(row["id"])["status"] == "processing"


@needs_db
def test_removing_a_waiting_import_stops_its_task_and_other_people_cannot_restart_it(fetch):
    from fastapi import HTTPException

    from orchestrator.memory_import import api

    with user_scope.acting_as(A):
        row = api.browser_import(api.BrowserBody(source="chatgpt"))
    with user_scope.acting_as(B):
        with pytest.raises(HTTPException) as e:
            api.fetch_again(row["id"])
        assert e.value.status_code == 404
    with user_scope.acting_as(A):
        api.delete_import(row["id"])
        assert fetch[0][0].cancel_event.is_set() and store.get(row["id"]) is None
