"""make_file must write a real file at a real, reportable path — the bug that
made aanya claim a report was at ~/Documents/aanya/reports/ while nothing was
ever written there (it had gone to a throwaway temp dir)."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator import deployment, outbound_files
from orchestrator.tools import make_file


@pytest.fixture(autouse=True)
def _attach_noop(monkeypatch):
    # The attachment store needs a real file; we only care that it's called
    # with the written file, not about the outbound copy itself.
    seen = {}
    def fake_save(src, name=None):
        p = Path(src)
        seen["src"] = str(p)
        assert p.is_file() and p.stat().st_size > 0, "attached a missing/empty file"
        return {"id": "x", "filename": name or p.name, "content_type": "text/plain", "size": p.stat().st_size}
    monkeypatch.setattr(outbound_files, "save_outbound", fake_save)
    return seen


@pytest.fixture(autouse=True)
def _dev(monkeypatch):
    monkeypatch.setattr(deployment, "is_production", lambda: False)


def test_no_path_writes_to_workspace_and_reports_it(monkeypatch, tmp_path):
    monkeypatch.setenv("AANYA_WORKSPACE_DIR", str(tmp_path / "ws"))
    out = make_file._make_file("note.md", "# hi\nbody")
    dest = tmp_path / "ws" / "documents" / "note.md"
    assert dest.is_file() and dest.read_text() == "# hi\nbody"
    assert str(dest) in out  # the reported path is the real one


def test_explicit_folder(tmp_path):
    folder = tmp_path / "reports"
    out = make_file._make_file("r.txt", "finding one", path=str(folder))
    dest = folder / "r.txt"
    assert dest.is_file() and dest.read_text() == "finding one"
    assert str(dest) in out


def test_explicit_full_file_path(tmp_path):
    full = tmp_path / "deep" / "exact-name.txt"
    make_file._make_file("ignored.txt", "content", path=str(full))
    assert full.is_file() and full.read_text() == "content"


def test_empty_content_refused(tmp_path):
    assert make_file._make_file("x.txt", "   ").startswith("error:")


def test_production_is_attachment_only_no_local_path(monkeypatch, tmp_path):
    monkeypatch.setattr(deployment, "is_production", lambda: True)
    monkeypatch.setenv("AANYA_WORKSPACE_DIR", str(tmp_path / "ws"))
    out = make_file._make_file("note.md", "body")
    # No workspace file on the shared server, and no invented local path reported.
    assert not (tmp_path / "ws").exists()
    assert "attached" in out and "~/Documents" not in out


def test_pdf_lines_render_on_page_not_off_right_edge(tmp_path):
    """fpdf2 2.8.x defaults multi_cell to new_x=RIGHT, which put every line
    after the first off the right edge — present in the file but invisible.
    Assert multiple lines start near the LEFT margin and all stay on-page."""
    pytest.importorskip("fpdf")
    from pypdf import PdfReader
    dest = tmp_path / "multi.pdf"
    body = "\n".join(f"Line number {i} with some words" for i in range(1, 8))
    assert make_file._write_pdf(dest, body)
    page = PdfReader(str(dest)).pages[0]
    width = float(page.mediabox.width)
    xs = []
    page.extract_text(visitor_text=lambda t, cm, tm, *a: xs.append(tm[4]) if t.strip() else None)
    assert xs, "no text drawn"
    assert all(0 <= x <= width for x in xs), "text drawn off the page"
    near_left = [x for x in xs if x < width * 0.25]
    assert len(near_left) >= 5, "lines are not starting at the left margin (off-page regression)"


def test_pdf_unicode_dashes_become_ascii_not_question_marks(tmp_path):
    pytest.importorskip("fpdf")
    from pypdf import PdfReader
    dest = tmp_path / "dash.pdf"
    assert make_file._write_pdf(dest, "Title — Subtitle ’ done")
    text = "\n".join((p.extract_text() or "") for p in PdfReader(str(dest)).pages)
    assert "?" not in text and "-" in text
