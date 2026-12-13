"""Help and feedback: send, read your own, admin reply and close."""

import os
import uuid

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")

TOKEN = "feedback-test-token"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    from orchestrator import feedback, server

    sent = []
    monkeypatch.setattr(feedback, "_later", lambda fn, row: sent.append((fn.__name__, row)))
    monkeypatch.setattr(feedback, "_too_many", lambda key: False)
    c = TestClient(server.app)
    c.headers.update({"Authorization": f"Bearer {TOKEN}"})
    c.sent = sent
    yield c
    conn = feedback._connect()
    with conn, conn.cursor() as cur:
        cur.execute("DELETE FROM feedback WHERE body LIKE 'fbtest-%'")
    conn.close()


def test_send_list_reply_close(client):
    mark = f"fbtest-{uuid.uuid4().hex[:8]} the send button does nothing"
    r = client.post("/feedback", json={"kind": "problem", "text": mark, "app": "mobile 1.0.0", "device": "iPhone"})
    assert r.status_code == 200 and r.json()["item"]["status"] == "new"
    fid = r.json()["item"]["id"]
    assert client.sent[-1][0] == "_notify_operator"
    assert "user_key" not in r.json()["item"]  # the sender never sees internal fields

    mine = client.get("/feedback").json()
    assert any(i["id"] == fid and i["text"] == mark for i in mine["items"]) and mine["unread"] == 0

    admin = client.get("/admin/feedback?status=new").json()
    row = next(i for i in admin["items"] if i["id"] == fid)
    assert row["app"] == "mobile 1.0.0" and admin["counts"]["new"] >= 1

    r = client.post(f"/admin/feedback/{fid}/reply", json={"text": "Fixed in the next update."})
    assert r.status_code == 200 and r.json()["item"]["status"] == "replied"
    assert client.sent[-1][0] == "_notify_person"

    mine = client.get("/feedback").json()
    assert mine["unread"] == 1 and next(i for i in mine["items"] if i["id"] == fid)["reply"] == "Fixed in the next update."
    client.get("/feedback?seen=true")
    assert client.get("/feedback").json()["unread"] == 0

    assert client.post(f"/admin/feedback/{fid}/status", json={"status": "closed"}).json()["item"]["status"] == "closed"
    assert client.post(f"/admin/feedback/{fid}/status", json={"status": "nope"}).status_code == 400
    assert client.post("/admin/feedback/999999999/reply", json={"text": "x"}).status_code == 404


def test_rules(client):
    assert client.post("/feedback", json={"kind": "problem", "text": "a"}).status_code == 422
    r = client.post("/feedback", json={"kind": "whatever", "text": "fbtest-kind falls back"})
    assert r.json()["item"]["kind"] == "problem"
    anon = TestClient(__import__("orchestrator.server", fromlist=["app"]).app)
    assert anon.post("/feedback", json={"text": "fbtest-anon"}).status_code == 401
    assert anon.get("/admin/feedback").status_code == 401
