"""Files people attach are actually read, and table totals are exact."""
from orchestrator import attachments, office_read, outbound_files


def _rows():
    return [["month", "city", "units", "revenue"]] + [[f"2026-{m:02d}", c, u, u * 499] for m in range(1, 13) for c, u in (("Surat", 80 + m), ("Pune", 70 + 2 * m))]


def test_totals_are_exact():
    facts = office_read.table_facts(_rows())
    surat, pune = sum(80 + m for m in range(1, 13)), sum(70 + 2 * m for m in range(1, 13))
    assert f"units: total {surat + pune:,}" in facts and f"Surat {surat:,}" in facts and f"Pune {pune:,}" in facts
    assert "phone" not in office_read.table_facts([["name", "phone"], ["a", 99], ["b", 98], ["c", 97]])


def test_money_text_counts_as_numbers():
    facts = office_read.table_facts([["item", "price"], ["a", "₹1,200"], ["b", "₹300.50"], ["c", ""]])
    assert "total 1,500.50" in facts


def test_office_files_are_read(tmp_path):
    from docx import Document
    from openpyxl import Workbook
    from pptx import Presentation

    wb = Workbook(); [wb.active.append(r) for r in _rows()]; wb.save(tmp_path / "s.xlsx")
    d = Document(); d.add_heading("Offer"); d.add_paragraph("Salary 12 LPA"); t = d.add_table(1, 2); t.rows[0].cells[0].text = "Role"; t.rows[0].cells[1].text = "Engineer"; d.save(tmp_path / "d.docx")
    p = Presentation(); s = p.slides.add_slide(p.slide_layouts[0]); s.shapes.title.text = "Walk more"; p.save(tmp_path / "p.pptx")
    assert "EXACT FIGURES" in office_read.read(tmp_path / "s.xlsx", "s.xlsx")
    doc = office_read.read(tmp_path / "d.docx", "d.docx")
    assert "## Offer" in doc and "12 LPA" in doc and "Role | Engineer" in doc
    assert "Walk more" in office_read.read(tmp_path / "p.pptx", "p.pptx")
    (tmp_path / "bad.xlsx").write_bytes(b"nope")
    assert "could not read" in office_read.read(tmp_path / "bad.xlsx", "bad.xlsx")
    assert office_read.read(tmp_path / "x.bin", "x.bin") is None


def test_big_photos_are_shrunk_before_being_looked_at(tmp_path):
    import os

    from PIL import Image

    Image.frombytes("RGB", (2400, 2400), os.urandom(2400 * 2400 * 3)).save(tmp_path / "big.png")
    assert len(attachments._shrunk(tmp_path / "big.png")) < (tmp_path / "big.png").stat().st_size


def test_a_made_picture_with_spaces_in_its_name_is_attached(tmp_path, monkeypatch):
    monkeypatch.setattr(outbound_files, "outbound_dir", lambda: tmp_path / "outbox")
    f = tmp_path / "my diwali poster.png"
    f.write_bytes(b"\x89PNG....")
    key = "test-run"
    outbound_files._STARTED[key] = 0
    try:
        assert [a["filename"] for a in outbound_files.attach_media_paths(f"Made:\n{f}\nTo change it, see /tmp", key=key)] == ["my diwali poster.png"]
        assert outbound_files.attach_media_paths(f"Saved as `{f}` (12 KB).", key=key) == []
    finally:
        outbound_files._STARTED.pop(key, None); outbound_files._SEEN.pop(key, None)
