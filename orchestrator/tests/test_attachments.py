"""Tests for file upload + attachment context injection."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orchestrator import attachments

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def upload_root(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "_UPLOAD_ROOT", tmp_path / "uploads")
    return attachments.upload_dir()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.2.{n}"}


def test_save_upload_writes_uuid_prefixed_file(upload_root):
    meta = attachments.save_upload(b"hello world", "notes.txt", "text/plain")
    assert meta["filename"] == "notes.txt"
    assert meta["content_type"] == "text/plain"
    assert meta["size"] == 11
    assert meta["id"]
    path = Path(meta["path"])
    assert path.is_file()
    assert path.name.startswith(meta["id"])
    assert path.read_bytes() == b"hello world"


def test_augment_query_injects_text_file(upload_root):
    meta = attachments.save_upload(b"line one\nline two", "data.csv", "text/csv")
    out = attachments.augment_query("Summarize this", [meta])
    assert "[Attached File: data.csv]" in out
    assert "line one" in out
    assert "Summarize this" in out


def test_display_query_strips_attached_file_blocks():
    """The chat bubble must show only the user's typed text, not the vision dump."""
    injected = attachments.format_attachment_block(
        "IMG_1037.png",
        "Here's a detailed, plain-language description of the screenshot:\n"
        "- Dark monospace panel\n"
        "- Bullet list of UI chrome",
    )
    augmented = f"{injected}\n\nwhat does this mean?"
    assert attachments.display_query(augmented) == "what does this mean?"
    assert attachments.display_query(injected) == ""
    assert attachments.display_query("just hello") == "just hello"
    # Nested fences (body itself contains ```) use a longer fence.
    nested = attachments.format_attachment_block(
        "snippet.md",
        "see:\n```\ncode\n```\nend",
    )
    assert attachments.display_query(f"{nested}\n\nexplain") == "explain"


def test_display_query_strips_multiple_attachment_blocks():
    a = attachments.format_attachment_block("a.txt", "aaa")
    b = attachments.format_attachment_block("b.txt", "bbb")
    assert attachments.display_query(f"{a}\n\n{b}\n\nmy question") == "my question"


def test_public_attachment_meta_omits_path():
    meta = {
        "id": "abc",
        "filename": "x.png",
        "content_type": "image/png",
        "size": 12,
        "path": "/secret/path",
    }
    pub = attachments.public_attachment_meta(meta)
    assert pub == {
        "id": "abc",
        "filename": "x.png",
        "content_type": "image/png",
        "size": 12,
    }
    assert "path" not in pub


def test_resolve_upload_by_id(upload_root):
    meta = attachments.save_upload(b"png-bytes", "shot.png", "image/png")
    path = attachments.resolve_upload(meta["id"])
    assert path is not None
    assert path.read_bytes() == b"png-bytes"
    assert attachments.resolve_upload("not-a-real-id") is None
    assert attachments.resolve_upload("../etc/passwd") is None


def test_augment_query_noop_without_attachments():
    assert attachments.augment_query("hello", []) == "hello"
    assert attachments.augment_query("hello", None) == "hello"


def test_augment_query_truncates_large_text(upload_root, monkeypatch):
    monkeypatch.setattr(attachments, "_MAX_TEXT_CHARS", 20)
    meta = attachments.save_upload(b"x" * 100, "big.txt", "text/plain")
    out = attachments.augment_query("q", [meta])
    assert "truncated" in out


def test_augment_query_rejects_path_outside_upload_dir(upload_root):
    outside = upload_root.parent / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    meta = {
        "id": "x",
        "filename": "outside.txt",
        "content_type": "text/plain",
        "size": 6,
        "path": str(outside),
    }
    out = attachments.augment_query("q", [meta])
    assert "not found on server" in out


def test_upload_endpoint_requires_auth(client):
    c, _ = client
    r = c.post(
        "/upload",
        files={"file": ("a.txt", b"hi", "text/plain")},
        headers=_ip(1),
    )
    assert r.status_code == 401


def test_upload_endpoint_returns_metadata(client, upload_root):
    c, _ = client
    r = c.post(
        "/upload",
        files={"file": ("hello.py", b"print('hi')", "text/x-python")},
        headers={**GOOD, **_ip(2)},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["filename"] == "hello.py"
    assert body["size"] == len(b"print('hi')")
    assert Path(body["path"]).is_file()


def test_ask_stream_with_attachment_injects_context(client, upload_root, monkeypatch):
    c, srv = client
    seen = {}

    def fake_core_run(query, **kwargs):
        seen["query"] = query
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_core_run)

    up = c.post(
        "/upload",
        files={"file": ("note.txt", b"ATTACHED_CONTENT", "text/plain")},
        headers={**GOOD, **_ip(3)},
    )
    meta = up.json()

    r = c.post(
        "/ask/stream",
        json={"text": "What does the file say?", "attachments": [meta]},
        headers={**GOOD, **_ip(3)},
    )
    assert r.status_code == 200
    assert "ATTACHED_CONTENT" in seen["query"]
    assert "What does the file say?" in seen["query"]


def test_ask_without_attachments_unchanged(client, monkeypatch):
    c, srv = client
    seen = {}

    def fake_core_run(query, **kwargs):
        seen["query"] = query
        return "42"

    monkeypatch.setattr(srv, "core_run", fake_core_run)

    r = c.post("/ask", json={"text": "12 times 12"}, headers={**GOOD, **_ip(4)})
    assert r.status_code == 200
    assert seen["query"] == "12 times 12"


def test_files_endpoint_accepts_query_token(client, upload_root, tmp_path):
    """The app renders attachments inside <img>/<object>/<iframe>, which cannot
    send an Authorization header — the /files route must accept the same
    ?token= fallback the WebSocket uses (scoped to /files only)."""
    test_client, srv = client
    data = b"\x89PNG\r\n\x1a\nfake-png-bytes"
    meta = attachments.save_upload(data, "shot.png", "image/png")
    fid = meta["id"]

    # Query-token auth: this is what an <img src="/files/..?token=.."> sends.
    resp = test_client.get(f"/files/{fid}", params={"token": TOKEN}, headers=_ip(41))
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("image/png")
    assert "inline" in resp.headers.get("content-disposition", "")
    assert resp.content == data

    # Bearer auth still works (defense in depth).
    resp = test_client.get(f"/files/{fid}", headers={**_ip(42), **GOOD})
    assert resp.status_code == 200
    assert resp.content == data

    # No auth at all -> 401 (never open).
    srv._auth_failures.clear()
    resp = test_client.get(f"/files/{fid}", headers=_ip(43))
    assert resp.status_code == 401

    # Query token must NOT open non-file endpoints.
    srv._auth_failures.clear()
    resp = test_client.get("/conversations", params={"token": TOKEN}, headers=_ip(44))
    assert resp.status_code == 401
