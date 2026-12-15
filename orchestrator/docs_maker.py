"""Real office files from plain text: .xlsx, .docx, .pptx and designed PDFs.

``make_file`` hands the model's text here. Before this, a spreadsheet or a deck
meant a background worker writing a script for each one (150-200 s measured on
production, with no office library even installed). The formats are the simplest
text that still says everything:

  .xlsx   CSV. Start each sheet with a line "## Sheet: Name". A cell that starts
          with "=" is a live formula. The first row of a block is its header.
          "Chart: column, Title, A2:A13, B1:B13" on its own line draws one
          (column, bar, line or pie; labels, then each series with its header).
  .docx / .pdf   Markdown (headings, lists, checkboxes, tables, bold, quotes).
          A .pdf may also be a complete HTML page with its own CSS.
  .pptx   Markdown, one slide per "# Title". Bullets, one table, a chart block,
          an image line and "Notes: ..." for the speaker.

Nothing in the text can make the server fetch or read anything: HTML is
rendered with every outside reference refused.
"""

from __future__ import annotations

import csv
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ACCENT = "2F5D8A"
_HEX = re.compile(r"^\s*accent\s*:\s*#?([0-9a-fA-F]{6})\s*$", re.I | re.M)


def _accent(text: str) -> tuple[str, str]:
    m = _HEX.search(text[:400])
    return (m[1].upper(), text[: m.start()] + text[m.end():]) if m else (ACCENT, text)


# ------------------------------------------------------------------- xlsx

_SHEET = re.compile(r"^\s*#{1,3}\s*(?:sheet\s*:\s*)?(.+?)\s*$", re.I)
_NUM = re.compile(r"^-?\d{1,3}(?:,\d{2,3})+(?:\.\d+)?$|^-?\d+(?:\.\d+)?$")
_MONEY = {"₹": '[$₹-4009]#,##0.##', "$": '"$"#,##0.00', "€": '[$€-2]#,##0.00', "£": '[$£-809]#,##0.00'}


def _cell(raw: str):
    """(value, number format or None)."""
    v = raw.strip()
    if v.startswith("="):
        return v, None
    if v[:1] in _MONEY and _NUM.match(v[1:].strip()):
        n = float(v[1:].replace(",", ""))
        return (int(n) if n.is_integer() else n), _MONEY[v[0]].replace(".##", "" if n.is_integer() else ".00")
    if v.endswith("%") and _NUM.match(v[:-1].strip()):
        return float(v[:-1].replace(",", "")) / 100, "0%" if "." not in v else "0.0%"
    if _NUM.match(v) and not (len(v) > 1 and v[0] == "0" and "." not in v) and len(v.replace(",", "")) < 12:
        n = float(v.replace(",", ""))
        return (int(n) if n.is_integer() else n), "#,##0" if n.is_integer() and abs(n) >= 1000 else None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", v):
        from datetime import datetime

        try:
            return datetime.strptime(v, "%Y-%m-%d").date(), "dd mmm yyyy"
        except ValueError:
            pass
    return v, None


def _split(line: str) -> list[str]:
    """One CSV row. A formula keeps its own commas and quotes
    (=IF(B2<0,"Owes","Gets back")), which plain CSV would cut into pieces."""
    out, i, n = [], 0, len(line)
    while i <= n:
        while i < n and line[i] == " ":
            i += 1
        if i < n and line[i] == '"':                       # "quoted, cell"
            j, cell = i + 1, ""
            while j < n:
                if line[j] == '"':
                    if line[j + 1: j + 2] == '"':
                        cell, j = cell + '"', j + 2
                        continue
                    break
                cell, j = cell + line[j], j + 1
            k = line.find(",", j)
            out.append(cell)
            i = (k if k >= 0 else n) + 1
            continue
        depth, quoted, j, formula = 0, False, i, line[i: i + 1] == "="
        while j < n:
            c = line[j]
            if formula and c == '"':
                quoted = not quoted
            elif formula and not quoted and c in "({":
                depth += 1
            elif formula and not quoted and c in ")}":
                depth -= 1
            elif c == "," and not quoted and depth <= 0:
                break
            j += 1
        out.append(line[i:j].strip())
        i = j + 1
    return out


def xlsx(dest: Path, text: str) -> str | None:
    """Write a workbook; returns a problem with its formulas, or None."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties

    accent, text = _accent(text)
    wb = Workbook()
    wb.remove(wb.active)
    blocks: list[tuple[str, list[str]]] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        m = _SHEET.match(line) if line.lstrip().startswith("#") else None
        if m:
            blocks.append((m[1], []))
        elif blocks or line.strip():
            if not blocks:
                blocks.append(("Sheet1", []))
            blocks[-1][1].append(line)
    thin = Side(style="thin", color="D5DAE1")
    charts, problems = [], []
    for title, lines in blocks:
        # Chart lines are instructions, not rows: taken out first, so the cell
        # references everywhere else stay what the writer counted.
        asked = [ln for ln in lines if re.match(r"(?i)^\s*chart\s*:", ln)]
        wanted = [m for m in (_CHART.match(ln) for ln in asked) if m]
        problems += [f"this chart line was not understood: {ln.strip()[:80]}" for ln in asked if not _CHART.match(ln)]
        lines = [ln for ln in lines if ln not in asked]
        ws = wb.create_sheet(re.sub(r"[\[\]:*?/\\]", " ", title)[:31] or "Sheet")
        ws.sheet_view.showGridLines = False
        rows = [_split(ln) for ln in "\n".join(lines).strip("\n").split("\n")]
        header, widths, percent = True, {}, set()
        for r, row in enumerate(rows, 1):
            if not any(c.strip() for c in row):
                header = True                      # a blank line starts a new table
                continue
            lone = sum(1 for c in row if c.strip()) == 1 and not row[0].strip().startswith("=")
            heading = header and lone and len(row) == 1
            if header and not heading and len(row) > 1 and all(not c.strip() or c.strip()[0] in "=₹$€£-" or _NUM.match(c.strip().rstrip("%")) for c in row[1:]):
                header = False                     # a figure on its own line ("Savings left, =B5-C11"), not a table
                summary = True
            else:
                summary = False
            if header and not heading:
                percent = {c for c, v in enumerate(row, 1) if "%" in v or "percent" in v.lower()}
                under = rows[r] if r < len(rows) else []
                numeric = {c for c, v in enumerate(under, 1) if v.strip()[:1] in set("=₹$€£") or _NUM.match(v.strip().rstrip("%") or "x")}
            total = summary or bool(re.match(r"(?i)^(grand |sub)?total\b|^net\b|^balance\b|^savings left", row[0].strip()))
            for c, raw in enumerate(row, 1):
                if not raw.strip():
                    continue
                cell = ws.cell(r, c)
                cell.value, fmt = _cell(raw)
                if fmt:
                    cell.number_format = fmt
                shown = raw if not raw.startswith("=") else "0,00,000.00"
                widths[c] = max(widths.get(c, 8), min(len(shown) + 3, 46)) if not heading else widths.get(c, 8)
                cell.alignment = Alignment(vertical="center", wrap_text=len(raw) > 44,
                                           horizontal="right" if isinstance(cell.value, (int, float)) or raw.startswith("=") else None)
                if heading and r > 1 and len(raw) > 34:      # a remark under a table, not a title
                    cell.font = Font(name="Calibri", italic=True, color="5B6673")
                    cell.alignment = Alignment(wrap_text=False)
                elif heading:
                    cell.font = Font(name="Calibri", bold=True, size=15, color=accent)
                    cell.alignment = Alignment(wrap_text=False)
                elif header:
                    cell.font = Font(name="Calibri", bold=True, color="FFFFFF")
                    cell.alignment = Alignment(horizontal="right" if c in numeric else None, vertical="center", wrap_text=True)
                    cell.fill = PatternFill("solid", fgColor=accent)
                else:
                    cell.border = Border(bottom=thin, top=Side(style="medium", color=accent) if total else None)
                    if total:
                        cell.font = Font(name="Calibri", bold=True)
            if not heading:
                # Formula cells take the look of the money above them.
                for c, raw in enumerate(row, 1):
                    if raw.strip().startswith("=") and not header:
                        up = next((ws.cell(u, c).number_format for u in range(r - 1, 0, -1) if ws.cell(u, c).number_format != "General"), None)
                        if up is None and isinstance(ws.cell(r - 1, c).value, (int, float)):
                            up = "#,##0" if isinstance(ws.cell(r - 1, c).value, int) else "#,##0.00"    # a plain count stays a count
                        ws.cell(r, c).number_format = "0.0%" if c in percent else up or next(
                            (ws.cell(r, k).number_format for k in range(c - 1, 0, -1) if ws.cell(r, k).number_format not in ("General", "0.0%", "0%")), "#,##0.##")
                header = False
        for c, w in widths.items():
            ws.column_dimensions[get_column_letter(c)].width = w
        first = next((i for i, row in enumerate(rows, 1) if len([x for x in row if x.strip()]) > 1), 1)
        ws.freeze_panes = ws.cell(first + 1, 1)
        ws.page_setup.orientation = "landscape" if wanted or sum(widths.values()) > 95 else "portrait"
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, (1 if wanted and len(rows) < 50 else 0)
        ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
        charts.append((ws, wanted))
    if not wb.sheetnames:
        wb.create_sheet("Sheet1")
    for ws, wanted in charts:
        for n, m in enumerate(wanted):
            problem = _add_chart(wb, ws, n, m, accent)
            if problem:
                problems.append(problem)
    wb.save(dest)
    if "=" in text:
        problems.append(_recalculate(dest))
    return "; ".join(p for p in problems if p) or None


_CHART = re.compile(r"^\s*chart\s*:\s*(column|bar|line|pie)\s*,\s*(.+?)\s*,\s*([^,]+?\d)\s*,\s*(.+?)\s*$", re.I)
_REF = re.compile(r"^(?:'?([^'!]+)'?!)?\$?([A-Z]{1,2})\$?(\d+)\s*:\s*\$?([A-Z]{1,2})\$?(\d+)$", re.I)
_PALETTE = ("C2542D", "5B8C7B", "D9A441", "7A5C8E", "6B7280")


def _add_chart(wb, ws, n: int, m, accent: str) -> str | None:
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.chart.label import DataLabelList
    from openpyxl.drawing.line import LineProperties
    from openpyxl.utils import column_index_from_string, get_column_letter

    kind, title = m[1].lower(), m[2]

    def ref(text: str):
        r = _REF.match(text.strip())
        if not r or (r[1] and r[1] not in wb.sheetnames):
            return None
        return Reference(wb[r[1]] if r[1] else ws, min_col=column_index_from_string(r[2].upper()), min_row=int(r[3]),
                         max_col=column_index_from_string(r[4].upper()), max_row=int(r[5]))

    labels, series = ref(m[3]), [ref(x) for x in m[4].split(",")]
    if labels is None or not series or any(s is None for s in series):
        return f'the chart "{title}" was skipped: give ranges like A2:A13, B1:B13'
    chart = {"line": LineChart, "pie": PieChart}.get(kind, BarChart)()
    if kind in ("bar", "column"):
        chart.type = "bar" if kind == "bar" else "col"
        chart.gapWidth = 60
    long = labels.max_row - labels.min_row + 1
    for s in series:
        # With a heading the range is one row longer than its labels.
        chart.add_data(s, titles_from_data=(s.max_row - s.min_row + 1) > long)
    chart.set_categories(labels)
    chart.title, chart.height, chart.width = title, 8.5, 17
    if kind == "pie":
        chart.dataLabels = DataLabelList()
        chart.dataLabels.showPercent, chart.dataLabels.showSerName, chart.dataLabels.showVal = True, False, False
        chart.dataLabels.showCatName = chart.dataLabels.showLegendKey = False
        from openpyxl.chart.series import DataPoint

        for k in range(min(long, 12)):
            point = DataPoint(idx=k)
            point.graphicalProperties.solidFill = (accent, *_PALETTE)[k % (len(_PALETTE) + 1)]
            chart.series[0].dPt.append(point)
    else:
        from openpyxl.chart.shapes import GraphicalProperties

        chart.y_axis.majorGridlines.spPr = GraphicalProperties(ln=LineProperties(solidFill="E3E7EC"))
        chart.x_axis.delete = chart.y_axis.delete = False      # newer Excel hides them otherwise
        if len(chart.series) == 1:
            chart.legend = None
        else:
            chart.legend.position = "b"
        for s, colour in zip(chart.series, (accent, *_PALETTE)):
            if kind == "line":
                s.graphicalProperties.line.solidFill, s.graphicalProperties.line.width, s.smooth = colour, 28000, False
            else:
                s.graphicalProperties.solidFill = colour
    ws.add_chart(chart, f"{get_column_letter(ws.max_column + 2)}{2 + n * 19}")
    return None


def _recalculate(dest: Path) -> str | None:
    """Work the formulas out (so a phone preview shows numbers, not blanks) and
    report any that fail. Skipped where LibreOffice is not installed."""
    soffice = shutil.which("soffice")
    if not soffice:
        return None
    from openpyxl import load_workbook

    with tempfile.TemporaryDirectory() as tmp:
        try:
            subprocess.run([soffice, f"-env:UserInstallation=file://{tmp}/profile", "--headless", "--convert-to", "xlsx",
                            "--outdir", f"{tmp}/out", str(dest)], capture_output=True, timeout=45, check=True)
            made = Path(tmp) / "out" / (dest.stem + ".xlsx")
            bad = [f"{ws.title}!{c.coordinate} {c.value}" for ws in load_workbook(made, data_only=True) for row in ws.iter_rows() for c in row
                   if isinstance(c.value, str) and re.match(r"^#(REF|NAME|VALUE|DIV/0|N/A|NUM)|^Err:", c.value)]
            if bad:
                return "these formulas give errors: " + ", ".join(bad[:8])
            shutil.copyfile(made, dest)
        except Exception:  # noqa: BLE001 — the workbook itself is fine without this
            return None
    return None


# --------------------------------------------------------- markdown, shared

def _markdown_html(text: str) -> str:
    import html as _h

    import markdown

    # Raw HTML inside Markdown is shown, not rendered. ">" must stay for quotes.
    safe = re.sub(r"<(?=[a-zA-Z/!])", "&lt;", text)
    safe = re.sub(r"(?m)^(\s*)[-*]\s+\[( |x|X)\]\s+", lambda m: f"{m[1]}- {'☑' if m[2].strip() else '☐'} ", safe)
    safe = re.sub(r"(?m)([^\n])\n(\s*(?:[-*]|\d+\.)\s)", lambda m: m[0] if re.match(r"\s*(?:[-*]|\d+\.)\s", _line_of(safe, m.start())) else f"{m[1]}\n\n{m[2]}", safe)
    safe = re.sub(r"(?m)^(?!\s*\|)(.*\S.*)\n(?=\s*\|.*\|\s*\n\s*\|[\s:|-]+\|)", r"\1\n\n", safe)      # a table needs a blank line above it
    body = markdown.markdown(safe, extensions=["tables", "sane_lists", "fenced_code"])
    return body if body else f"<p>{_h.escape(text)}</p>"


def _line_of(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return text[start: end if end >= 0 else len(text)]


PAGES: dict[str, int] = {}      # how long each PDF came out, for the caller to say


_CSS = """
@page { size: A4; margin: 17mm 17mm 16mm; @bottom-right { content: counter(page) " / " counter(pages); font: 8pt "Noto Sans"; color: #98a0ab } }
body { font: 10.4pt/1.5 "Noto Sans", "Noto Sans Devanagari", "Noto Sans Tamil", "Helvetica Neue", Arial, sans-serif; color: #1d232b }
h1 { font-size: 21pt; line-height: 1.2; margin: 0 0 3mm; color: #ACC; letter-spacing: -.2pt }
h2 { font-size: 13pt; margin: 6.5mm 0 2mm; color: #ACC; break-after: avoid }
h3 { font-size: 11pt; margin: 4.5mm 0 1.2mm; break-after: avoid }
p { margin: 0 0 2.4mm } ul, ol { margin: 0 0 3mm; padding-left: 5.5mm } li { margin: .9mm 0 }
ul.check { list-style: none; padding-left: 0; columns: COLS; column-gap: 9mm } ul.check li { break-inside: avoid; padding-left: 6mm; text-indent: -6mm } .box { color: #ACC; font-size: 12pt; margin-right: 1.8mm; text-indent: 0 }
table { width: 100%; border-collapse: collapse; margin: 2mm 0 4mm; font-size: 9.6pt } th { background: #ACC; color: #fff; text-align: left; font-weight: 600 }
th, td { padding: 1.7mm 2.4mm; border-bottom: .25mm solid #dde2e8; vertical-align: top } tr { break-inside: avoid }
blockquote { margin: 2mm 0 3mm; padding: 2mm 4mm; border-left: 1mm solid #ACC; background: #f5f7f9 } code { font: 9pt "DejaVu Sans Mono", monospace; background: #f1f3f6; padding: 0 1mm }
pre { background: #f5f7f9; padding: 3mm; white-space: pre-wrap } hr { border: 0; border-top: .25mm solid #dde2e8; margin: 5mm 0 } a { color: #ACC }
"""


def _nothing_outside():
    """Only pictures written into the page itself (data:) are loaded: a page may
    not make the server read its own files or fetch an address."""
    from weasyprint.urls import URLFetcher

    return URLFetcher(allowed_protocols=("data",), allow_redirects=False)


_FIT = re.compile(r"^\s*(?:fit|pages?)\s*:\s*(?:1|one)(?:\s*page)?\s*$", re.I | re.M)


def pdf(dest: Path, text: str) -> bool:
    """A designed PDF from Markdown, or from a full HTML page. A line "fit: 1 page"
    tightens the type until it is one page. False when the
    renderer is not available here (the caller falls back to plain text)."""
    try:
        from weasyprint import HTML
    except Exception:  # noqa: BLE001 — needs system libraries (pango)
        return False
    one = bool(_FIT.search(text[:400]))
    text = _FIT.sub("", text, count=1) if one else text
    if re.match(r"\s*(<!doctype|<html)", text, re.I):
        page = text
    else:
        accent, text = _accent(text)
        body = _markdown_html(text)
        body = re.sub(r"<ul>((?:(?!<ul>).)*?[☐☑].*?)</ul>", r'<ul class="check">\1</ul>', body, flags=re.S)
        body = re.sub(r"([☐☑])\s*", r'<span class="box">\1</span>', body)
        checks = body.count('class="box"')
        page = f"<meta charset=utf-8><style>{_CSS.replace('#ACC', '#' + accent).replace('COLS', '2' if checks > 14 else '1')}</style><body>{body}"
    doc = HTML(string=page, url_fetcher=_nothing_outside()).render()
    for scale, cols in ((0.94, 1), (0.88, 1), (0.86, 2), (0.79, 2), (0.72, 2), (0.66, 2)) if one else ():
        if len(doc.pages) <= 1:
            break
        tight = (f"<style>@page {{ margin: {max(9, 17 * scale ** 2):.0f}mm {max(10, 17 * scale):.0f}mm }} "
                 f"body {{ font-size: {10.4 * scale:.1f}pt; line-height: 1.38 }} h1 {{ font-size: {21 * scale:.0f}pt }} "
                 f"h2 {{ font-size: {13 * scale:.1f}pt; margin: {6 * scale ** 2:.1f}mm 0 1.4mm }} table {{ font-size: {9.6 * scale:.1f}pt; margin: 1mm 0 2.5mm }} "
                 f"th, td {{ padding: {1.5 * scale ** 2:.1f}mm 2mm }} li {{ margin: .4mm 0 }} p {{ margin-bottom: 1.6mm }}"
                 + (" body { columns: 2; column-gap: 8mm } h1, h1 + p { column-span: all } ul.check { columns: 1 }" if cols == 2 else "") + "</style>")
        doc = HTML(string=page + tight, url_fetcher=_nothing_outside()).render()
    doc.write_pdf(str(dest))
    PAGES[str(dest)] = len(doc.pages)
    return dest.is_file() and dest.stat().st_size > 0


_SPAN = re.compile(r"(\*\*.+?\*\*|__.+?__|(?<![*\w])\*[^*\n]+\*|`[^`]+`|\[[^\]]+\]\([^)\s]+\))")


def _runs(text: str):
    """(text, bold, italic) pieces of one line of Markdown."""
    for part in _SPAN.split(text):
        if not part:
            continue
        if part[:2] in ("**", "__"):
            yield part[2:-2], True, False
        elif part[0] == "*" and part[-1] == "*" and len(part) > 2:
            yield part[1:-1], False, True
        elif part[0] == "`":
            yield part[1:-1], False, False
        elif part[0] == "[" and "](" in part:
            name, url = part[1:-1].split("](", 1)
            yield (name if name in url else f"{name} ({url})"), False, False
        else:
            yield part, False, False


def _table(lines: list[str], i: int) -> tuple[list[list[str]], int]:
    rows = []
    while i < len(lines) and lines[i].strip().startswith("|"):
        cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
        if not all(re.match(r"^:?-{2,}:?$", c) for c in cells):
            rows.append(cells)
        i += 1
    return rows, i


# ------------------------------------------------------------------- docx

def docx(dest: Path, text: str) -> None:
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    accent, text = _accent(text)
    doc = Document()
    base = doc.styles["Normal"]
    base.font.name, base.font.size = "Calibri", Pt(11)
    for n, size in ((0, 24), (1, 17), (2, 13.5), (3, 12)):
        st = doc.styles["Title" if n == 0 else f"Heading {n}"]
        st.font.name, st.font.size, st.font.color.rgb = "Calibri", Pt(size), RGBColor.from_string(accent)

    def put(p, line):
        for t, b, i in _runs(line):
            run = p.add_run(t)
            run.bold, run.italic = b or None, i or None
        return p
    lines, i, first = text.replace("\r\n", "\n").split("\n"), 0, True
    while i < len(lines):
        ln = lines[i]
        s = ln.strip()
        m = re.match(r"^(#{1,4})\s+(.*)", s)
        if s.startswith("|"):
            rows, i = _table(lines, i)
            if rows:
                t = doc.add_table(rows=0, cols=max(len(r) for r in rows))
                t.style = "Table Grid"
                for n, r in enumerate(rows):
                    cells = t.add_row().cells
                    for c, v in enumerate(r):
                        put(cells[c].paragraphs[0], f"**{v}**" if n == 0 and v else v)
                        if n == 0:
                            shade = OxmlElement("w:shd")
                            shade.set(qn("w:val"), "clear")
                            shade.set(qn("w:fill"), "E8EEF4")
                            cells[c]._tc.get_or_add_tcPr().append(shade)
                doc.add_paragraph()
            continue
        if m:
            doc.add_heading(re.sub(r"[*_`]", "", m[2]), level=0 if first and len(m[1]) == 1 else min(len(m[1]), 3))
            first = False
        elif re.match(r"^[-*]\s+", s):
            body = re.sub(r"^[-*]\s+(?:\[( |x|X)\]\s+)?", lambda k: {" ": "☐ ", "x": "☑ ", "X": "☑ "}.get(k[1], "") if k[1] else "", s)
            put(doc.add_paragraph(style="List Bullet 2" if len(ln) - len(ln.lstrip()) >= 2 else "List Bullet"), body)
        elif re.match(r"^\d+[.)]\s+", s):
            put(doc.add_paragraph(style="List Number"), re.sub(r"^\d+[.)]\s+", "", s))
        elif s.startswith(">"):
            put(doc.add_paragraph(style="Intense Quote"), s.lstrip("> "))
        elif s in ("---", "***", "___"):
            pass
        elif s:
            put(doc.add_paragraph(), s)
            first = False
        i += 1
    doc.save(str(dest))


# ------------------------------------------------------------------- pptx

def pptx(dest: Path, text: str) -> int:
    """Returns how many slides were made."""
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR
    from pptx.util import Emu, Inches, Pt

    accent, text = _accent(text)
    ac = RGBColor.from_string(accent)
    ink, soft, white = RGBColor(0x1D, 0x23, 0x2B), RGBColor(0x5B, 0x66, 0x73), RGBColor(0xFF, 0xFF, 0xFF)
    pale = RGBColor(*(int(int(accent[k:k + 2], 16) * 0.10 + 255 * 0.90) for k in (0, 2, 4)))
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    slides = [s for s in re.split(r"(?m)^(?=#\s+)|^\s*---+\s*$", text.replace("\r\n", "\n")) if s.strip()]

    def words(shape_or_frame, line, size, color=ink, bold=False, first=False, space=8):
        tf = shape_or_frame
        p = tf.paragraphs[0] if first else tf.add_paragraph()
        p.space_after = Pt(space)
        for t, b, i in _runs(line):
            r = p.add_run()
            r.text = t
            r.font.size, r.font.bold, r.font.italic, r.font.color.rgb, r.font.name = Pt(size), b or bold, i, color, "Calibri"
        return p

    def box(slide, x, y, w, h, fill):
        s = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, x, y, w, h)
        s.fill.solid()
        s.fill.fore_color.rgb = fill
        s.line.fill.background()
        s.shadow.inherit = False
        return s

    for n, raw in enumerate(slides):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        lines = raw.strip("\n").split("\n")
        title = re.sub(r"^#+\s*", "", lines[0]).strip() if lines[0].lstrip().startswith("#") else ""
        rest = lines[1:] if title else lines
        bullets, rows, chart, image, notes, i = [], [], None, None, [], 0
        while i < len(rest):
            s = rest[i].strip()
            if s.lower().startswith("notes:"):
                notes = [s[6:].strip()] + [x.strip() for x in rest[i + 1:]]
                break
            if s.startswith("|"):
                rows, i = _table(rest, i)
                continue
            if s.startswith("```chart"):
                kind, data = (s[8:].strip().lower() or "bar"), []
                i += 1
                while i < len(rest) and not rest[i].strip().startswith("```"):
                    data.append(next(csv.reader([rest[i]])))
                    i += 1
                chart = (kind, [d for d in data if d])
            elif m := re.match(r"^!\[[^\]]*\]\(([^)]+)\)", s):
                image = m[1]
            elif s:
                bullets.append((1 if len(rest[i]) - len(rest[i].lstrip()) >= 2 else 0, re.sub(r"^(?:[-*]|\d+[.)]|#{2,})\s+", "", s), bool(re.match(r"^[-*]|^\d+[.)]", s))))
            i += 1
        if n == 0 and not rows and not chart:
            box(slide, 0, 0, prs.slide_width, prs.slide_height, ac)
            tf = slide.shapes.add_textbox(Inches(0.9), Inches(2.3), Inches(11.5), Inches(3.4)).text_frame
            tf.word_wrap, tf.vertical_anchor = True, MSO_ANCHOR.MIDDLE
            words(tf, title or "Presentation", 46 if len(title) < 44 else 36, white, True, True, 14)
            for _l, b, _is in bullets[:4]:
                words(tf, b, 21, white)
        else:
            box(slide, 0, 0, Inches(0.22), prs.slide_height, ac)
            tf = slide.shapes.add_textbox(Inches(0.75), Inches(0.45), Inches(11.9), Inches(1.0)).text_frame
            tf.word_wrap = True
            words(tf, title, 32 if len(title) < 48 else 26, ac, True, True)
            side = bool(chart or image)
            top, high = 1.65, 5.2
            plain = [b for b in bullets if not b[0]]
            if plain and len(plain) == len(bullets) and 2 <= len(plain) <= 5 and not side and not rows and all(len(b[1]) < 150 for b in plain):
                # A few points on their own: one card each, so the slide is full and readable from the back row.
                gap, tall = 0.18, min(1.3, (5.1 - 0.18 * (len(plain) - 1)) / len(plain))
                for k, (_lvl, b, _it) in enumerate(plain):
                    y = top + k * (tall + gap)
                    box(slide, Inches(0.75), Inches(y), Inches(11.9), Inches(tall), pale)
                    box(slide, Inches(0.75), Inches(y), Inches(0.09), Inches(tall), ac)
                    tf = slide.shapes.add_textbox(Inches(1.05), Inches(y), Inches(11.4), Inches(tall)).text_frame
                    tf.word_wrap, tf.vertical_anchor = True, MSO_ANCHOR.MIDDLE
                    words(tf, b, 24 if len(b) < 90 else 20, first=True, space=0)
            elif bullets:
                wide = 5.3 if side else 11.9
                tall = min(high, 0.62 * len(bullets) + 0.8) if rows else high
                tf = slide.shapes.add_textbox(Inches(0.75), Inches(top), Inches(wide), Inches(tall)).text_frame
                tf.word_wrap = True
                size = 24 if len(bullets) <= 4 and not side else 21 if len(bullets) <= 6 else 17
                for k, (lvl, b, is_item) in enumerate(bullets):
                    p = words(tf, ("•  " if is_item and not lvl else "–  " if is_item else "") + b, size - 3 * lvl, soft if lvl else ink, first=k == 0, space=12 if len(bullets) < 6 else 7)
                    if lvl:
                        p.level = 1
                top += tall if rows else 0
            if rows:
                cols = max(len(r) for r in rows)
                t = slide.shapes.add_table(len(rows), cols, Inches(0.75), Inches(top), Inches(11.9), Emu(int(Inches(min(0.55, 4.9 / len(rows)))) * len(rows))).table
                for a, r in enumerate(rows):
                    for c in range(cols):
                        cell = t.cell(a, c)
                        cell.fill.solid()
                        cell.fill.fore_color.rgb = ac if a == 0 else pale if a % 2 == 0 else white
                        cell.text_frame.word_wrap = True
                        words(cell.text_frame, r[c] if c < len(r) else "", 16 if len(rows) < 8 else 13, white if a == 0 else ink, a == 0, True, 0)
            if chart and len(chart[1]) > 1:
                kind, data = chart
                cd, head = CategoryChartData(), data[0]
                numeric = lambda v: bool(_NUM.match(str(v).strip().lstrip("₹$€£").rstrip("%")))  # noqa: E731
                body = data if len(head) > 1 and numeric(head[1]) else data[1:]
                names = head[1:] if body is not data else [title or "Value"]
                cd.categories = [d[0] for d in body]
                for k, nm in enumerate(names, 1):
                    cd.add_series(nm, [float(re.sub(r"[^\d.\-]", "", d[k]) or 0) if k < len(d) else 0 for d in body])
                ty = {"line": XL_CHART_TYPE.LINE_MARKERS, "pie": XL_CHART_TYPE.PIE, "column": XL_CHART_TYPE.COLUMN_CLUSTERED}.get(kind.split()[0], XL_CHART_TYPE.COLUMN_CLUSTERED)
                x, w = (6.4, 6.3) if bullets else (0.9, 11.5)
                ch = slide.shapes.add_chart(ty, Inches(x), Inches(1.6), Inches(w), Inches(5.2), cd).chart
                ch.font.size = Pt(13)
                ch.has_legend = len(names) > 1 or kind.startswith("pie")
                if ch.has_legend:
                    ch.legend.position, ch.legend.include_in_layout = XL_LEGEND_POSITION.BOTTOM, False
                ch.has_title = False
                ch.plots[0].has_data_labels = True
                if kind.startswith("line"):
                    from pptx.enum.chart import XL_LABEL_POSITION

                    ch.plots[0].data_labels.position = XL_LABEL_POSITION.ABOVE
                if not kind.startswith("pie"):
                    ch.series[0].format.fill.solid() if not kind.startswith("line") else None
                    (ch.series[0].format.line.color if kind.startswith("line") else ch.series[0].format.fill.fore_color).rgb = ac
                    ch.value_axis.major_gridlines.format.line.color.rgb = RGBColor(0xE3, 0xE7, 0xEC)
            if image and Path(image).is_file():
                pic = slide.shapes.add_picture(image, Inches(6.7 if bullets else 1.2), Inches(1.65), width=Inches(5.9 if bullets else 10.9))
                if pic.height > Inches(5.2):
                    pic.width, pic.height = int(pic.width * Inches(5.2) / pic.height), Inches(5.2)
            tf = slide.shapes.add_textbox(Inches(12.3), Inches(6.95), Inches(0.8), Inches(0.35)).text_frame
            words(tf, str(n + 1), 11, soft, first=True)
        if notes:
            slide.notes_slide.notes_text_frame.text = "\n".join(x for x in notes if x)
    prs.save(str(dest))
    return len(slides)
