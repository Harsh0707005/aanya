"""edit_file: real edits on real files, and nothing outside the person's folder."""
import json
import shutil
import subprocess
import zipfile
from types import SimpleNamespace as N

import pytest
from PIL import Image

from orchestrator import outbound_files, user_workspace
from orchestrator.tools import edit_file as ef
from orchestrator.tools import policy

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


@pytest.fixture
def home(tmp_path, monkeypatch):
    for sub in ("files", "out", "projects"):
        (tmp_path / "ws" / sub).mkdir(parents=True)
    root = tmp_path / "ws"
    monkeypatch.setattr(user_workspace, "confined", lambda *a: True)
    monkeypatch.setattr(user_workspace, "root", lambda *a: root)
    monkeypatch.setattr(ef.agent_sandbox, "prepare", lambda kind, argv, cwd: ([ef.sys.executable, *argv[1:]], None, None))
    monkeypatch.setattr(outbound_files, "save_outbound", lambda p, *a: {"filename": p.rsplit("/", 1)[-1]})
    return root


def _pdf(path, *lines, pages=1):
    from fpdf import FPDF

    d = FPDF()
    d.set_font("Helvetica", size=12)
    for n in range(pages):
        d.add_page()
        for ln in lines:
            d.cell(0, 8, ln.format(n=n + 1), new_x="LMARGIN", new_y="NEXT")
    d.output(str(path))


def _text(path):
    from pypdf import PdfReader

    return [p.extract_text() for p in PdfReader(str(path)).pages]


def test_pdf_pages_merge_and_order(home):
    _pdf(home / "files" / "a.pdf", "page {n} of a", pages=3)
    Image.new("RGB", (300, 400), "red").save(home / "files" / "pic.jpg")
    out = ef._edit_file(["a.pdf", "pic.jpg"], [{"do": "merge"}, {"do": "keep_pages", "pages": "3,1,4"}], "mix")
    assert "mix.pdf" in out and "3 pages" in out
    assert [t.strip()[:6] for t in _text(home / "out" / "mix.pdf")] == ["page 3", "page 1", ""]


def test_redacted_words_are_really_gone(home):
    _pdf(home / "files" / "a.pdf", "Account 998877 belongs to Kabir", "second line")
    out = ef._edit_file(["a.pdf"], [{"do": "redact", "texts": ["998877"]}])
    assert out.startswith("Done")
    assert "998877" not in "".join(_text(home / "out" / "a.pdf"))


def test_new_words_in_a_pdf(home):
    pytest.importorskip("pypdfium2")
    try:
        import weasyprint  # noqa: F401
    except OSError:
        pytest.skip("pango is not on this machine's library path")
    _pdf(home / "files" / "a.pdf", "Dear Kabir, the fee is 500 rupees.")
    out = ef._edit_file(["a.pdf"], [{"do": "replace_text", "changes": {"Kabir": "Rohan Deshpande", "500": "750"}}])
    assert "changed 2 place(s)" in out
    assert "Rohan Deshpande, the fee is 750 rupees." in _text(home / "out" / "a.pdf")[0].replace("\xa0", " ")


def test_word_split_across_styles_is_still_replaced(home):
    from docx import Document

    d = Document()
    p = d.add_paragraph("Due ")
    p.add_run("10 Dec").bold = True
    p.add_run("ember.")
    d.save(home / "files" / "n.docx")
    ef._edit_file(["n.docx"], [{"do": "replace_text", "changes": {"10 December": "12 January"}}])
    assert Document(home / "out" / "n.docx").paragraphs[0].text == "Due 12 January."


def test_cells_change_and_charts_survive(home):
    from openpyxl import load_workbook

    from orchestrator import docs_maker

    docs_maker.xlsx(home / "files" / "s.xlsx", "## Sheet: S\nMonth,Rev\nJan,10\nFeb,20\nTotal,=SUM(B2:B3)\nChart: column, Rev, A2:A3, B1:B3")
    out = ef._edit_file(["s.xlsx"], [{"do": "set_cells", "cells": {"B2": 100, "A6": "Note", "B6": "=B4*2"}}])
    assert out.startswith("Done"), out
    ws = load_workbook(home / "out" / "s.xlsx")["S"]
    assert (ws["B2"].value, ws["A6"].value, ws["B6"].value, len(ws._charts)) == (100, "Note", "=B4*2", 1)
    if shutil.which("soffice"):
        assert load_workbook(home / "out" / "s.xlsx", data_only=True)["S"]["B4"].value == 120


def test_picture_chain(home):
    Image.effect_noise((1200, 800), 60).convert("RGB").save(home / "files" / "p.png")
    out = ef._edit_file(["p.png"], [{"do": "crop", "aspect": "1:1"}, {"do": "text", "text": "Hello"}, {"do": "compress", "max_kb": 60}])
    made = next((home / "out").glob("p.*"))
    with Image.open(made) as im:
        assert im.width == im.height
    assert made.stat().st_size <= 60 * 1024 and "size" in out


@ffmpeg
def test_video_chain(home):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=6:r=15", "-f", "lavfi", "-i", "sine=d=6", "-pix_fmt", "yuv420p", str(home / "files" / "v.mp4")], check=True)
    out = ef._edit_file(["v.mp4"], [{"do": "trim", "start": "0:01", "end": 5}, {"do": "cut_out", "start": 1, "end": 2}, {"do": "aspect", "aspect": "9:16"}])
    assert "3.0s" in out or "3.1s" in out, out


def test_only_their_own_files(home, tmp_path):
    (tmp_path / "secret.pdf").write_bytes(b"x")
    assert ef._edit_file([str(tmp_path / "secret.pdf")], [{"do": "info"}]).startswith("error")
    Image.new("RGB", (50, 50)).save(home / "files" / "p.png")
    assert ef._edit_file(["p.png"], [{"do": "overlay", "image": str(tmp_path / "secret.pdf")}]).startswith("error")


def test_mistakes_say_what_can_be_done(home):
    Image.new("RGB", (50, 50)).save(home / "files" / "p.png")
    assert "remove_background" in ef._edit_file(["p.png"], [{"do": "explode"}])
    assert "p.png" in ef._edit_file(["nope.png"], [{"do": "info"}])
    assert policy.classify(N(name="edit_file", runs_on="server")) == policy.PLATFORM


@ffmpeg
def test_a_song_listed_beside_the_video_is_used_not_edited(home):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=3:r=15", "-pix_fmt", "yuv420p", str(home / "files" / "v.mp4")], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", str(home / "files" / "s.mp3")], check=True)
    out = ef._edit_file(["v.mp4", "s.mp3"], [{"do": "aspect", "aspect": "1:1"}, {"do": "add_audio"}])
    assert "v.mp4" in out and "3.0s" in out, out
    assert len(list((home / "out").iterdir())) == 1


def test_a_name_sent_twice_means_the_newest(home):
    import os

    for n, (name, colour) in enumerate((("p.png", "red"), ("p-2.png", "blue"))):
        Image.new("RGB", (40, 40), colour).save(home / "files" / name)
        os.utime(home / "files" / name, (1000 + n, 1000 + n))
    assert ef._find("p.png")[0].name == "p-2.png"
    assert ef._find("files/p.png")[0].name == "p.png"


def test_a_second_edit_replaces_the_first_on_the_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(outbound_files, "outbound_dir", lambda: tmp_path / "box")
    token = outbound_files._current_key.set("t-run")
    try:
        (tmp_path / "a.pdf").write_bytes(b"one")
        outbound_files.save_outbound(str(tmp_path / "a.pdf"))
        outbound_files.withdraw([str(tmp_path / "a.pdf")])
        assert outbound_files.pending("t-run") == []
    finally:
        outbound_files._current_key.reset(token)
        outbound_files._FILES.pop("t-run", None); outbound_files._SEEN.pop("t-run", None)


def test_a_photo_already_cut_out_just_gets_its_new_background(home):
    im = Image.new("RGBA", (60, 60), (0, 0, 0, 0))
    im.paste((200, 0, 0, 255), (20, 20, 40, 40))
    im.save(home / "files" / "c.png")
    out = ef._edit_file(["c.png"], [{"do": "remove_background", "background": "#FFD6E0"}])
    assert out.startswith("Done"), out
    made = Image.open(next((home / "out").glob("c.*"))).convert("RGB")
    assert made.getpixel((2, 2)) == (255, 214, 224) and made.getpixel((30, 30)) == (200, 0, 0)
    assert ef._edit_file(["c.png"], [{"do": "remove_background", "background": "transparent"}]).startswith("Done")
