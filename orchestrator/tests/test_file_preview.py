"""Files can be looked at in the app, by the person they belong to only."""
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator import attachments, chat_api, file_preview, outbound_files


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(outbound_files, "outbound_dir", lambda: tmp_path / "out")
    monkeypatch.setattr(attachments, "upload_dir", lambda: tmp_path / "up")
    monkeypatch.setattr(file_preview, "_root", lambda: tmp_path / "previews")
    a = FastAPI(); a.include_router(chat_api.router)
    return TestClient(a)


def _store(tmp_path, name, data):
    f = tmp_path / name
    f.write_bytes(data)
    return outbound_files.save_outbound(str(f))["id"]


def test_a_pdf_becomes_pages_once(app, tmp_path, monkeypatch):
    from fpdf import FPDF

    d = FPDF(); d.set_font("Helvetica", size=14)
    for n in range(3):
        d.add_page(); d.cell(0, 10, f"page {n}")
    d.output(str(tmp_path / "x.pdf"))
    fid = _store(tmp_path, "x.pdf", (tmp_path / "x.pdf").read_bytes())
    got = app.get(f"/files/{fid}/preview").json()
    assert got["kind"] == "pages" and len(got["pages"]) == 3 and got["pages"][0][0] > 800
    r = app.get(f"/files/{fid}/preview/2")
    assert r.headers["content-type"] == "image/jpeg" and r.content[:2] == b"\xff\xd8"
    assert app.get(f"/files/{fid}/preview/9").status_code == 404
    monkeypatch.setattr(file_preview, "_render", lambda *a: (_ for _ in ()).throw(AssertionError("made twice")))
    assert len(app.get(f"/files/{fid}/preview").json()["pages"]) == 3


def test_text_web_and_unknown(app, tmp_path):
    assert app.get(f"/files/{_store(tmp_path, 'a.py', b'print(1)')}/preview").json() == {"kind": "text", "text": "print(1)", "cut": False}
    assert app.get(f"/files/{_store(tmp_path, 'a.html', b'<b>hi</b>')}/preview").json()["kind"] == "web"
    assert app.get(f"/files/{_store(tmp_path, 'a.zip', b'PK')}/preview").json()["kind"] == "none"
    assert app.get(f"/files/{uuid.uuid4().hex}/preview").status_code == 404


def test_a_broken_file_says_so(app, tmp_path):
    got = app.get(f"/files/{_store(tmp_path, 'bad.pdf', b'not a pdf')}/preview").json()
    assert got["kind"] == "none" and got["why"]


def test_somebody_elses_file_is_not_shown(app, tmp_path, monkeypatch):
    fid = _store(tmp_path, "a.txt", b"secret")
    monkeypatch.setattr(outbound_files, "resolve", lambda i: None)
    assert app.get(f"/files/{fid}/preview").status_code == 404 and app.get(f"/files/{fid}/preview/1").status_code == 404
