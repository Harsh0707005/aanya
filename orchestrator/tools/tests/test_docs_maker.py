"""Office files from plain text: what opens must be right, not only exist."""
import pytest

from orchestrator import docs_maker as d
from orchestrator.tools import make_file as mf

BUDGET = """## Sheet: Budget
Monthly budget

Income,Amount
Salary,"₹60,000"
Total income,=SUM(B4:B4)

Expense,Planned,% of income
Rent,"₹18,000",=B8/$B$5
Total,=SUM(B8:B8),=B9/$B$5

Savings left,=B5-B9
## Sheet: Goals
Goal,By,Phone
Trip,2027-01-31,0987654321
"""


def test_a_sheet_has_real_numbers_formulas_and_formats(tmp_path):
    from openpyxl import load_workbook

    assert d.xlsx(tmp_path / "b.xlsx", BUDGET) is None
    wb = load_workbook(tmp_path / "b.xlsx")
    ws = wb["Budget"]
    assert wb.sheetnames == ["Budget", "Goals"] and ws["B4"].value == 60000 and "₹" in ws["B4"].number_format
    assert str(ws["B5"].value).startswith("=SUM(B4") and "%" in ws["C8"].number_format and ws["A11"].font.bold
    assert wb["Goals"]["C2"].value == "0987654321"      # a phone number keeps its zero
    assert wb["Goals"]["B2"].value.year == 2027


def test_a_broken_formula_is_reported_before_it_is_sent(tmp_path, monkeypatch):
    import shutil

    if not shutil.which("soffice"):
        pytest.skip("needs LibreOffice")
    assert "B2" in (d.xlsx(tmp_path / "x.xlsx", "A,B\n1,=A2/0\n") or "")


def test_slides_have_notes_tables_and_native_charts(tmp_path):
    from pptx import Presentation

    n = d.pptx(tmp_path / "p.pptx", "# Cover\nFor class 8\n\n# Why\n- One\n- Two\nNotes: Ask them.\n\n# Rise\n```chart line\nYear,ppm\n1960,317\n2025,427\n```\n\n# Table\n| A | B |\n|---|---|\n| 1 | 2 |\n")
    prs = Presentation(tmp_path / "p.pptx")
    assert n == 4 == len(prs.slides)
    assert prs.slides[1].notes_slide.notes_text_frame.text == "Ask them."
    assert any(s.has_chart for s in prs.slides[2].shapes) and any(s.has_table for s in prs.slides[3].shapes)


def test_word_keeps_structure(tmp_path):
    from docx import Document

    d.docx(tmp_path / "w.docx", "# Title\nHello **there**\n\n## Part\n- [ ] one\n- two\n\n| A | B |\n|--|--|\n| 1 | 2 |\n")
    doc = Document(tmp_path / "w.docx")
    assert doc.paragraphs[0].style.name == "Title" and any(r.bold for p in doc.paragraphs for r in p.runs)
    assert any("☐ one" in p.text for p in doc.paragraphs) and doc.tables[0].cell(1, 1).text == "2"


def test_pdf_cannot_read_the_servers_files(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET")
    try:
        ok = d.pdf(tmp_path / "a.pdf", f"<html><body>hi<iframe src='file://{secret}'></iframe><img src='file://{secret}'><object data='file://{secret}'></object></body></html>")
    except OSError:
        ok = False
    if not ok:
        pytest.skip("needs pango")
    from pypdf import PdfReader

    assert "TOPSECRET" not in "".join(p.extract_text() for p in PdfReader(tmp_path / "a.pdf").pages)
    with pytest.raises(ValueError):
        d._nothing_outside().fetch("file:///etc/passwd")


def test_make_file_builds_office_files(tmp_path):
    out = mf._make_file("b.xlsx", BUDGET, str(tmp_path))
    assert (tmp_path / "b.xlsx").read_bytes()[:2] == b"PK" and "CHECK" not in out


def test_research_is_told_when_enough_is_enough():
    from orchestrator import effort

    w = effort.EffortWatch(effort.DEEP, True)
    call = type("C", (), {"name": "web_search"})()
    other = type("C", (), {"name": "run_shell"})()
    notes = []
    for _ in range(60):
        w.note(other)
        w.note(call)
        notes.append(w.take())
    hits = [i for i, n in enumerate(notes) if n]
    assert hits == [19, 31] and "Stop searching" in notes[31]
    asked = [w2.check(call) for w2 in [effort.EffortWatch(effort.STANDARD, True)] for _ in range(26)]
    assert asked[:24] == [None] * 24 and asked[24].startswith("refused:")
    assert effort.EffortWatch(effort.STANDARD, True).check(other) is None


def test_formulas_keep_their_commas_and_words(tmp_path):
    from openpyxl import load_workbook

    assert d._split('Asha,"₹14,000",=IF(C4<0,"Owes, pays","Gets back"),x') == ["Asha", "₹14,000", '=IF(C4<0,"Owes, pays","Gets back")', "x"]
    assert d._split('"say ""hi""",,') == ['say "hi"', "", ""]
    d.xlsx(tmp_path / "s.xlsx", 'Name,Paid,Status\nAsha,5,=IF(B2<0,"Owes","Gets back")\n')
    ws = load_workbook(tmp_path / "s.xlsx").active
    assert ws["C2"].value.startswith("=IF(") and ws["D2"].value is None


def test_one_page_means_one_page(tmp_path):
    text = "fit: 1 page\n# Plan 4 days\n" + "".join(f"## Day {n}\n" + "".join(f"- Exercise {k}: 3 x 12\n" for k in range(8)) for n in range(7))
    try:
        ok = d.pdf(tmp_path / "o.pdf", text)
    except OSError:
        ok = False
    if not ok:
        pytest.skip("needs pango")
    from pypdf import PdfReader

    assert len(PdfReader(tmp_path / "o.pdf").pages) == 1 and d.PAGES[str(tmp_path / "o.pdf")] == 1


def test_a_sheet_can_have_charts_and_counts_stay_counts(tmp_path):
    from openpyxl import load_workbook

    text = ("## Sheet: Sales\nMonth,Revenue,Units\nJan,₹1000,3\nFeb,₹2000,4\nTotal,=SUM(B2:B3),=SUM(C2:C3)\n"
            "Chart: column, Revenue by month, A2:A3, B1:B3\nChart: pie, Share, A2:A3, B1:B3\nChart: bar, oops")
    problem = d.xlsx(tmp_path / "s.xlsx", text)
    assert "oops" in problem
    ws = load_workbook(tmp_path / "s.xlsx")["Sales"]
    assert ws.max_row == 4 and "₹" in ws["B4"].number_format and "₹" not in ws["C4"].number_format
    assert len(ws._charts) == 2
