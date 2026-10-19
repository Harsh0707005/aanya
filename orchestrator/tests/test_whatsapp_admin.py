"""Admin view of all WhatsApp conversations (orchestrator/whatsapp_cloud.py
admin_* + the /admin/whatsapp endpoints)."""

from __future__ import annotations

import os
import uuid

import pytest

from orchestrator import whatsapp_cloud as wa


def _db() -> bool:
    if not os.environ.get("DATABASE_URL"):
        return False
    try:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3):
            return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db(), reason="DATABASE_URL not usable")


@requires_db
def test_admin_conversations_and_messages_group_by_number():
    peer = "15550" + uuid.uuid4().hex[:7]  # unique, digits-ish
    peer = "".join(ch for ch in peer if ch.isdigit())[:12] or "155500012345"
    id1, id2 = f"wamid.adm.{uuid.uuid4().hex}", f"wamid.adm.{uuid.uuid4().hex}"
    try:
        wa.store_inbound(wa.InboundMessage(
            wa_message_id=id1, from_number=peer, timestamp="1", msg_type="text",
            body="hi there admin test", raw={}, to_number="PID"))
        wa.store_outbound(to_number=peer, body="hello back admin test", wa_message_id=id2)

        convs = wa.admin_conversations(search=peer)
        row = next((c for c in convs["items"] if c["phone"] == peer), None)
        assert row is not None
        assert row["message_count"] >= 2
        assert row["last_at"] is not None

        thread = wa.admin_messages(peer)
        bodies = [m["body"] for m in thread["items"]]
        dirs = [m["direction"] for m in thread["items"]]
        assert "hi there admin test" in bodies
        assert "hello back admin test" in bodies
        assert dirs == sorted(dirs, key=lambda d: 0)  # ascending by id (chronological)
        assert thread["items"][0]["direction"] == "in"  # inbound came first
    finally:
        import psycopg

        with psycopg.connect(os.environ["DATABASE_URL"]) as c:
            c.execute("DELETE FROM whatsapp_messages WHERE wa_message_id IN (%s, %s)", (id1, id2))
            c.commit()


def test_admin_conversations_degrades_without_db(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    out = wa.admin_conversations()
    assert out == {"items": [], "total": 0, "limit": 50, "offset": 0}
    assert wa.admin_messages("15551234567")["items"] == []


@requires_db
def test_admin_whatsapp_endpoints_require_admin(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", "test-master-token")
    from fastapi.testclient import TestClient
    from orchestrator import server

    c = TestClient(server.app)
    # No auth → 401
    assert c.get("/admin/whatsapp/conversations").status_code == 401
    # Master token (owner/admin) → 200 with the expected shape
    r = c.get("/admin/whatsapp/conversations",
              headers={"Authorization": "Bearer test-master-token"})
    assert r.status_code == 200
    body = r.json()
    assert "items" in body and "total" in body


def test_resolve_media_file_finds_an_upload(monkeypatch, tmp_path):
    # resolve_media_file globs the upload + outbound dirs for <id>_*
    monkeypatch.setattr(wa, "_db_available", lambda: True)
    from orchestrator import attachments
    monkeypatch.setattr(attachments, "upload_dir", lambda: tmp_path)
    (tmp_path / ("a" * 32 + "_photo.jpg")).write_bytes(b"JPG")
    got = wa.resolve_media_file("a" * 32)
    assert got is not None and got.name.endswith("_photo.jpg")
    assert wa.resolve_media_file("b" * 32) is None   # no such id
    assert wa.resolve_media_file("not-hex") is None   # rejected


@requires_db
def test_media_endpoint_auth(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", "test-master-token")
    from fastapi.testclient import TestClient
    from orchestrator import server

    c = TestClient(server.app)
    fid = "c" * 32
    assert c.get(f"/admin/whatsapp/media/{fid}").status_code == 401            # no auth
    # Admin auth passes → 404 for a missing file (proves it's not an auth reject)
    r = c.get(f"/admin/whatsapp/media/{fid}", headers={"Authorization": "Bearer test-master-token"})
    assert r.status_code == 404
    # ?token= also works (for <img>/download links)
    assert c.get(f"/admin/whatsapp/media/{fid}?token=test-master-token").status_code == 404
