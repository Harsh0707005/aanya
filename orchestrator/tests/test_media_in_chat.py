"""Images and videos a turn creates are attached to that turn, so the chat
can show them inline instead of a file path."""

import os
import time
from types import SimpleNamespace

import pytest

from orchestrator import outbound_files, ws_hub
from orchestrator.tools import registry


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setattr(outbound_files, "_OUTBOUND_ROOT", tmp_path / "outbound")
    monkeypatch.setattr(outbound_files.file_access, "record_owner", lambda _id: None)
    key = "run:test"
    outbound_files.set_current(key)
    yield key
    outbound_files.clear(key)
    outbound_files.set_current(None)


def _make(path, data=b"\x89PNG....", age=0.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if age:
        t = time.time() - age
        os.utime(path, (t, t))
    return path


def test_attaches_new_media_named_in_text(run, tmp_path):
    img = _make(tmp_path / "work" / "mockup front.png".replace(" ", "_"))
    vid = _make(tmp_path / "work" / "film.mp4", b"\x00\x00\x00\x18ftypmp42")
    text = f"Done. Front: {img}\nFilm: `{vid}`. Also see {img}."
    added = outbound_files.attach_media_paths(text)
    assert [a["filename"] for a in added] == [img.name, "film.mp4"]
    assert added[1]["content_type"] == "video/mp4"
    assert len(outbound_files.pending(run)) == 2
    # Mentioning them again later in the run adds nothing.
    assert outbound_files.attach_media_paths(text) == []


def test_skips_old_files_relative_paths_and_non_media(run, tmp_path):
    old = _make(tmp_path / "old.png", age=3600)
    doc = _make(tmp_path / "notes.pdf", b"%PDF-1.4")
    _make(tmp_path / "out" / "rel.png")
    text = f"old {old}, doc {doc}, relative out/rel.png, missing /nope/x.png"
    assert outbound_files.attach_media_paths(text) == []


def test_no_run_means_nothing_attached(tmp_path):
    img = _make(tmp_path / "a.png")
    outbound_files.set_current(None)
    assert outbound_files.attach_media_paths(str(img)) == []


def test_large_video_allowed_and_linked_not_copied(run, tmp_path):
    vid = _make(tmp_path / "big.mp4", b"\x00" * (30 * 1024 * 1024))
    meta = outbound_files.attach_media_paths(str(vid))[0]
    dest = next((tmp_path / "outbound").glob(meta["id"] + "_*"))
    assert dest.stat().st_ino == vid.stat().st_ino  # hard link, no second copy


def test_generators_are_marked_as_media_output():
    from orchestrator.tools import load_tools

    load_tools()
    assert registry.media_output("grok_image") and registry.media_output("grok_video")
    assert not registry.media_output("run_shell")


def test_task_event_carries_attachments_only_when_present():
    files = [{"id": "a" * 32, "filename": "x.png", "content_type": "image/png"}]
    task = SimpleNamespace(id="t1", title="draw", result="ok", conversation_id=None, attachments=files)
    assert ws_hub.task_event("done", task)["attachments"] == files
    task.attachments = []
    assert "attachments" not in ws_hub.task_event("done", task)


def test_send_file_then_naming_it_does_not_duplicate(run, tmp_path):
    img = _make(tmp_path / "pic.png")
    outbound_files.save_outbound(str(img))
    assert outbound_files.attach_media_paths(f"here: {img}") == []
    assert len(outbound_files.pending(run)) == 1


def test_files_survive_the_review_recheck(monkeypatch):
    """A code task whose reviewer raises a severe concern runs aanya a second
    time (adjudication). That logs a newer exchange under the same source with
    no files, so the files must be collected from the first run before it."""
    from orchestrator import core
    from orchestrator.tasks import review, runner
    from orchestrator.tasks.registry import TaskStatus

    video = {"id": "a" * 32, "filename": "changes.diff", "content_type": "text/x-diff"}
    state = {"rechecked": False}

    def fake_attachments(source, conversation_id):
        # Reads the NEWEST exchange for the source: the recheck run has none.
        return [] if state["rechecked"] else [video]

    def fake_adjudicate(*a, **k):
        state["rechecked"] = True
        return "fair point, corrected"

    def fake_core_run(query, **kw):
        kw["on_tool_start"]("claude_code")
        return "fixed it, diff at ~/changes.diff"

    emitted = []
    monkeypatch.setattr(core, "run", fake_core_run)
    monkeypatch.setattr(runner, "_worker_attachments", fake_attachments)
    monkeypatch.setattr(runner, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_persist_chat_trail", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_emit", lambda kind, task, *a: emitted.append((kind, list(task.attachments))))
    monkeypatch.setattr(review, "review", lambda req, res: ("concerns", "major", "overclaims"))
    monkeypatch.setattr(review, "adjudicate", fake_adjudicate)

    task = runner._registry.create("login fix", "fix the login bug")
    runner._run_task_body(task, voice=False)

    assert task.status == TaskStatus.DONE
    assert task.result == "fair point, corrected"
    assert task.attachments == [video]
    assert ("done", [video]) in emitted


def _run_code_task(monkeypatch, title, request, files):
    from orchestrator import core
    from orchestrator.tasks import review, runner

    reviewed = []

    def fake_core_run(query, **kw):
        kw["on_tool_start"]("claude_code")
        return "done"

    monkeypatch.setattr(core, "run", fake_core_run)
    monkeypatch.setattr(runner, "_worker_attachments", lambda s, c: list(files))
    monkeypatch.setattr(runner, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_persist_chat_trail", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(review, "review", lambda req, res: reviewed.append(req) or ("ok", "", ""))
    task = runner._registry.create(title, request)
    runner._run_task_body(task, voice=False)
    return task, reviewed


@pytest.mark.parametrize("title,request_text,files", [
    ("Auditdog demo v2", "make the demo film faster", []),
    ("Aanya tees v2", "big name on the front of the T-shirt", []),
    ("Ishita v59 deck", "update the slides", []),
    ("Round 3", "keep going", [{"id": "b" * 32, "filename": "cover.png", "content_type": "image/png"}]),
    ("Round 4", "keep going", [{"id": "c" * 32, "filename": "talk.pptx", "content_type": ""}]),
])
def test_media_tasks_skip_review(monkeypatch, title, request_text, files):
    from orchestrator.tasks.registry import TaskStatus

    task, reviewed = _run_code_task(monkeypatch, title, request_text, files)
    assert task.status == TaskStatus.DONE
    assert reviewed == []


def test_code_tasks_still_get_reviewed(monkeypatch):
    task, reviewed = _run_code_task(monkeypatch, "Monitors tab", "add an enable toggle to the monitors tab", [])
    assert reviewed == ["add an enable toggle to the monitors tab"]


def test_a_finished_document_is_attached_on_the_shared_server(run, tmp_path, monkeypatch):
    home = tmp_path / "ws"
    doc, other = _make(home / "out" / "invoice.pdf", b"%PDF-1.4"), _make(tmp_path / "elsewhere.pdf", b"%PDF-1.4")
    monkeypatch.setattr(outbound_files, "_shared_workspace", lambda: home.resolve())
    assert [a["filename"] for a in outbound_files.attach_media_paths(f"Ready: {doc} and {other}")] == ["invoice.pdf"]


def test_the_shared_folder_is_only_used_for_confined_people(monkeypatch, tmp_path):
    from orchestrator import user_workspace

    assert outbound_files._shared_workspace() is None
    monkeypatch.setattr(user_workspace, "confined", lambda *a: True)
    monkeypatch.setattr(user_workspace, "root", lambda *a: tmp_path)
    assert outbound_files._shared_workspace() == tmp_path.resolve()


def test_an_upload_keeps_the_name_the_person_gave_it(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from orchestrator import attachments, chat_api

    monkeypatch.setattr(attachments, "upload_dir", lambda: tmp_path)
    app = FastAPI(); app.include_router(chat_api.router)
    c = TestClient(app)
    r = c.post("/upload", files={"file": ("3F2A-11.pdf", b"%PDF-1.4", "application/pdf")}, data={"name": "Offer letter.pdf"})
    assert r.json()["filename"].replace("_", " ") == "Offer letter.pdf"
    assert c.post("/upload", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}).json()["filename"] == "a.pdf"
