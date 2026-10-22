"""WhatsApp media: inbound (image/pdf/audio → interpreted) and outbound
(files aanya makes → sent). Hermetic — no network, no WhatsApp."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator import whatsapp_agent as agent
from orchestrator import whatsapp_cloud as wa


# --- parsing + transport shape ---------------------------------------------

def test_parse_inbound_carries_media_and_caption():
    payload = {"entry": [{"changes": [{"value": {"messages": [{
        "from": "15551230000", "id": "wamid.M1", "timestamp": "1",
        "type": "image", "image": {"id": "MEDIA1", "mime_type": "image/jpeg", "caption": "look"},
    }]}}]}]}
    res = wa.parse_inbound(payload)
    m = res.messages[0]
    assert m.media and m.media["kind"] == "image" and m.media["id"] == "MEDIA1"
    assert m.body == "look"  # caption becomes the body


def test_kind_for_mime():
    assert wa._kind_for_mime("image/jpeg") == "image"
    assert wa._kind_for_mime("image/webp") == "document"   # non-jpeg/png → document
    assert wa._kind_for_mime("application/pdf") == "document"
    assert wa._kind_for_mime("audio/ogg") == "audio"
    assert wa._kind_for_mime("video/mp4") == "video"


def test_send_media_builds_the_right_payload(monkeypatch):
    sent = {}
    monkeypatch.setattr(wa, "_post_messages", lambda p: sent.update(p) or {"messages": [{"id": "x"}]})
    wa.send_media("+1 555 123 0000", "document", "MID", caption="here", filename="report.pdf")
    assert sent["type"] == "document"
    assert sent["document"] == {"id": "MID", "caption": "here", "filename": "report.pdf"}
    # audio carries no caption
    sent.clear()
    wa.send_media("15551230000", "audio", "A1", caption="ignored")
    assert sent["audio"] == {"id": "A1"}


def test_download_media(monkeypatch):
    monkeypatch.setattr(wa, "_graph_request", lambda path: {"url": "https://media/x", "mime_type": "image/png", "file_size": 10})

    class _Resp:
        status = 200
        def read(self, *a): return b"PNGBYTES"
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(wa.urllib.request, "urlopen", lambda req, timeout=0: _Resp())
    data, mime = wa.download_media("MEDIA1")
    assert data == b"PNGBYTES" and mime == "image/png"


# --- inbound: _media_input -------------------------------------------------

def _img_msg():
    return wa.InboundMessage(wa_message_id="w", from_number="15551230000", timestamp="1",
                             msg_type="image", body="caption here", raw={},
                             media={"kind": "image", "id": "MID", "mime_type": "image/jpeg",
                                    "filename": "", "caption": "caption here", "voice": False})


def test_media_input_image_becomes_attachment(monkeypatch):
    monkeypatch.setattr(agent.whatsapp_cloud, "download_media", lambda mid: (b"JPGDATA", "image/jpeg"))
    monkeypatch.setattr(agent.attachments, "save_upload",
                        lambda data, filename, ct: {"id": "u1", "filename": filename, "content_type": ct, "path": "/x"})
    query, metas, direct = agent._media_input(_img_msg())
    assert direct is None
    assert query == "caption here"
    assert metas and metas[0]["id"] == "u1"


def test_media_input_audio_transcribes(monkeypatch):
    import orchestrator.chat_api as chat_api
    msg = wa.InboundMessage(wa_message_id="w", from_number="15551230000", timestamp="1",
                            msg_type="audio", body="", raw={},
                            media={"kind": "audio", "id": "A1", "mime_type": "audio/ogg",
                                   "filename": "", "caption": "", "voice": True})
    monkeypatch.setattr(agent.whatsapp_cloud, "download_media", lambda mid: (b"OGG", "audio/ogg"))
    monkeypatch.setattr(chat_api, "transcribe_bytes", lambda data, fn, ct: "turn on the lights")
    query, metas, direct = agent._media_input(msg)
    assert direct is None and metas == [] and query == "turn on the lights"


def test_media_input_download_failure_replies(monkeypatch):
    def boom(mid): raise RuntimeError("network")
    monkeypatch.setattr(agent.whatsapp_cloud, "download_media", boom)
    query, metas, direct = agent._media_input(_img_msg())
    assert direct and "couldn't download" in direct.lower()


# --- outbound: make_file + _send_outbound_files ----------------------------

def test_make_file_creates_and_attaches(monkeypatch, tmp_path):
    from orchestrator import outbound_files
    from orchestrator.tools import make_file

    captured = {}
    def fake_save(src, name=None):
        p = Path(src)
        captured["content"] = p.read_text()
        captured["name"] = name or p.name
        return {"id": "f1", "filename": captured["name"], "content_type": "text/markdown", "size": p.stat().st_size}
    monkeypatch.setenv("AANYA_WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(outbound_files, "save_outbound", fake_save)
    out = make_file._make_file("grocery.md", "- milk\n- eggs")
    assert "attached" in out
    assert captured["content"] == "- milk\n- eggs" and captured["name"] == "grocery.md"


def test_send_outbound_files_sends_each(monkeypatch, tmp_path):
    from orchestrator import outbound_files

    f = tmp_path / "note.md"
    f.write_text("hello")
    monkeypatch.setattr(agent, "_media_input", agent._media_input)  # noop, keep ref
    import orchestrator.logging_store as ls
    monkeypatch.setattr(ls, "latest_user_exchange_id", lambda c: 42)
    monkeypatch.setattr(ls, "get_exchange_trace", lambda eid: {"attachments": [{"id": "f1", "filename": "note.md", "content_type": "text/markdown"}]})
    monkeypatch.setattr(outbound_files, "resolve", lambda fid: f)
    calls = {}
    monkeypatch.setattr(agent.whatsapp_cloud, "upload_media", lambda data, mime, name: (calls.__setitem__("upload", (mime, name)), "MID")[1])
    monkeypatch.setattr(agent.whatsapp_cloud, "send_media", lambda to, kind, mid, **k: calls.__setitem__("send", (to, kind, mid)))
    agent._send_outbound_files("conv-1", "15551230000")
    assert calls["send"] == ("15551230000", "document", "MID")


def test_outbound_media_mime_coerces_unsupported_types():
    # WhatsApp rejects text/markdown — must become text/plain (the real bug).
    assert wa.outbound_media_mime("text/markdown") == "text/plain"
    assert wa.outbound_media_mime("text/csv") == "text/plain"
    assert wa.outbound_media_mime("application/json") == "text/plain"
    assert wa.outbound_media_mime("text/html; charset=utf-8") == "text/plain"
    # accepted types pass through unchanged
    assert wa.outbound_media_mime("application/pdf") == "application/pdf"
    assert wa.outbound_media_mime("image/jpeg") == "image/jpeg"
    assert wa.outbound_media_mime("audio/ogg") == "audio/ogg"
