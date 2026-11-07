"""fetch_from_device / save_to_device: files between the person's computer
and their workspace on the server."""
from __future__ import annotations

import base64
import uuid
from pathlib import Path

import pytest

from orchestrator import credentials, device_exec, device_link, device_routing, outbound_files, user_scope, user_workspace
from orchestrator.device_registry import registry as global_registry
from orchestrator.tools import load_tools
from orchestrator.tools.registry import execute

OTHER = uuid.uuid4()


@pytest.fixture(autouse=True)
def _setup(monkeypatch, tmp_path):
    load_tools()
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    monkeypatch.setattr(credentials, "_aanya_root", lambda: tmp_path)
    monkeypatch.setattr(device_routing, "brain_is_remote", lambda: True)
    monkeypatch.setattr(outbound_files, "_OUTBOUND_ROOT", tmp_path / "outbound")
    global_registry.register(str(OTHER), "mac-1", 0, "Mac", transport="ws",
                             capabilities=["run_shell", "fetch_file", "save_file"], platform="darwin")
    yield
    global_registry.unregister(str(OTHER), "mac-1")


class FakeHub:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, user_id, device_id, tool, args=None, timeout_s=60.0):
        self.calls.append((tool, dict(args or {}), timeout_s))
        return self.handler(tool, dict(args or {}))


def test_fetch_inline_lands_in_the_workspace_files_folder(monkeypatch):
    data = b"%PDF-1.4 fake"
    hub = FakeHub(lambda tool, args: {"ok": True, "payload": {
        "text": "read", "name": "report.pdf", "size": len(data), "b64": base64.b64encode(data).decode()}})
    monkeypatch.setattr(device_link.hub, "call", hub)
    with user_scope.acting_as(OTHER):
        out = execute("fetch_from_device", {"path": "~/Desktop/report.pdf"})
        files = user_workspace.subdir("files")
        assert (files / "report.pdf").read_bytes() == data
        assert "Fetched report.pdf" in out and str(files / "report.pdf") in out
        assert hub.calls[0][0] == "fetch_file" and hub.calls[0][1]["path"] == "~/Desktop/report.pdf"
        # a second fetch of the same name never overwrites the first
        execute("fetch_from_device", {"path": "~/Desktop/report.pdf"})
        assert (files / "report-2.pdf").exists()


def test_fetch_via_upload_id_uses_the_users_own_upload(monkeypatch, tmp_path):
    from orchestrator import attachments

    monkeypatch.setattr(attachments, "_UPLOAD_ROOT", tmp_path / "uploads")
    with user_scope.acting_as(OTHER):
        meta = attachments.save_upload(b"big" * 10, "video.mp4", "video/mp4")
        hub = FakeHub(lambda tool, args: {"ok": True, "payload": {
            "text": "uploaded", "name": "video.mp4", "size": 30, "upload_id": meta["id"]}})
        monkeypatch.setattr(device_link.hub, "call", hub)
        out = execute("fetch_from_device", {"path": "~/Movies/video.mp4"})
        assert "Fetched video.mp4" in out
        assert (user_workspace.subdir("files") / "video.mp4").read_bytes() == b"big" * 10
    # another user cannot fetch through someone else's upload id
    with user_scope.acting_as(uuid.uuid4()):
        global_registry.register(user_scope.effective_user_id().__str__(), "mac-2", 0, "Mac2", transport="ws",
                                 capabilities=["fetch_file"], platform="darwin")
        out = execute("fetch_from_device", {"path": "~/x.mp4"})
        assert out.startswith("error:") and "could not be found" in out


def test_fetch_errors_from_the_device_are_passed_through(monkeypatch):
    hub = FakeHub(lambda tool, args: {"ok": False, "error": "error: no such file on this computer: ~/nope.pdf"})
    monkeypatch.setattr(device_link.hub, "call", hub)
    with user_scope.acting_as(OTHER):
        out = execute("fetch_from_device", {"path": "~/nope.pdf"})
        assert out.startswith("error:") and "no such file" in out


def test_save_to_device_sends_a_workspace_file_and_attaches_it(monkeypatch):
    hub = FakeHub(lambda tool, args: {"ok": True, "payload": {
        "text": "saved", "saved_path": "/Users/p/Downloads/summary.md"}})
    monkeypatch.setattr(device_link.hub, "call", hub)
    with user_scope.acting_as(OTHER):
        src = user_workspace.subdir("out") / "summary.md"
        src.write_text("# done")
        outbound_files.set_current("run-1")
        try:
            out = execute("save_to_device", {"path": "out/summary.md", "destination": "~/Downloads"})
            assert "Saved summary.md" in out and "/Users/p/Downloads/summary.md" in out
            tool, args, timeout = hub.calls[0]
            assert tool == "save_file" and args["filename"] == "summary.md" and args["destination"] == "~/Downloads"
            assert len(args["file_id"]) == 32
            assert outbound_files.pending("run-1")[0]["filename"] == "summary.md"
        finally:
            outbound_files.clear("run-1")
        # a path outside the workspace is refused before anything is sent
        out = execute("save_to_device", {"path": "/etc/hosts"})
        assert out.startswith("error:") and "outside your workspace" in out
        assert len(hub.calls) == 1


def test_in_dev_the_file_is_already_here(monkeypatch, tmp_path):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    monkeypatch.setattr(device_routing, "brain_is_remote", lambda: False)
    f = tmp_path / "local.txt"
    f.write_text("x")
    out = execute("fetch_from_device", {"path": str(f)})
    assert "already on this computer" in out and str(f) in out
    out = execute("save_to_device", {"path": str(f), "destination": str(tmp_path / "dest")})
    assert out.startswith("Saved local.txt") and (tmp_path / "dest" / "local.txt").read_text() == "x"


def test_a_confined_users_chat_upload_lands_in_their_workspace(monkeypatch, tmp_path):
    from orchestrator import attachments

    monkeypatch.setattr(attachments, "_UPLOAD_ROOT", tmp_path / "uploads")
    with user_scope.acting_as(OTHER):
        meta = attachments.save_upload(b"hello", "notes.txt", "text/plain")
        ws = Path(meta["workspace_path"])
        assert ws == user_workspace.subdir("files") / "notes.txt" and ws.read_text() == "hello"
        text = attachments.augment_query("summarise this", [meta])
        assert str(ws) in text and "use that path with your tools" in text
