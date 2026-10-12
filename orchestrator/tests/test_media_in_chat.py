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
