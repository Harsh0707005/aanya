"""What is inside a spreadsheet, Word file or slide deck someone attached.

Text for the model to read, and for tables the totals worked out here: a
language model adding up a column in its head gets it slightly wrong.
Everything is best-effort and bounded; a file that can't be read returns None.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

_ROWS_SHOWN = 400
_MAX_ROWS = 200_000
_MAX_GROUPS = 25


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").lstrip("₹$€£").rstrip("%").strip()
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _fmt(x: float) -> str:
    return f"{int(x):,}" if float(x).is_integer() else f"{x:,.2f}"


def table_facts(rows: list[list]) -> str:
    """Exact totals for a table whose first row is its headings: per number
    column, and broken down by each column that repeats a few names."""
    rows = [r for r in rows if any(str(c if c is not None else "").strip() for c in r)]
    if len(rows) < 3:
        return ""
    head, body = [str(c if c is not None else "").strip() or f"column {i + 1}" for i, c in enumerate(rows[0])], rows[1:]
    cols = [[r[i] if i < len(r) else None for r in body] for i in range(len(head))]
    nums, names = {}, {}
    for i, col in enumerate(cols):
        filled = [c for c in col if c is not None and str(c).strip() != ""]
        if not filled:
            continue
        as_num = [_number(c) for c in filled]
        label = head[i].lower()
        looks_like_id = any(w in label.split() or label.endswith(w) for w in ("id", "no", "no.", "phone", "mobile", "year", "pin", "code", "zip"))
        if sum(n is not None for n in as_num) >= 0.9 * len(filled):
            if not looks_like_id:
                nums[i] = [_number(c) for c in col]
        elif 1 < len({str(c).strip() for c in filled}) <= _MAX_GROUPS and len(filled) >= 2 * len({str(c).strip() for c in filled}):
            names[i] = [str(c if c is not None else "").strip() for c in col]
    if not nums:
        return f"{len(body)} rows of data."
    out = [f"EXACT FIGURES, worked out from all {len(body)} rows (use these, do not add up the rows yourself):"]
    for i, col in nums.items():
        vals = [v for v in col if v is not None]
        out.append(f"- {head[i]}: total {_fmt(sum(vals))}, average {_fmt(sum(vals) / len(vals))}, lowest {_fmt(min(vals))}, highest {_fmt(max(vals))}")
    for g, labels in list(names.items())[:3]:
        for i, col in list(nums.items())[:4]:
            sums: dict[str, float] = {}
            for name, v in zip(labels, col):
                if name and v is not None:
                    sums[name] = sums.get(name, 0.0) + v
            ranked = sorted(sums.items(), key=lambda kv: -kv[1])
            out.append(f"- total {head[i]} by {head[g]}: " + ", ".join(f"{k} {_fmt(v)}" for k, v in ranked))
    return "\n".join(out)


def _as_csv(rows: list[list]) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows([["" if c is None else c for c in r] for r in rows])
    return buf.getvalue().strip()


def csv_facts(path: Path) -> str:
    try:
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
        delim = "\t" if path.suffix.lower() == ".tsv" else (";" if text.split("\n", 1)[0].count(";") > text.split("\n", 1)[0].count(",") else ",")
        rows = []
        for r in csv.reader(io.StringIO(text), delimiter=delim):
            rows.append(r)
            if len(rows) > _MAX_ROWS:
                return ""
        return table_facts(rows)
    except Exception:  # noqa: BLE001
        return ""


def _xlsx(path: Path) -> str:
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=True)
    parts = []
    for sheet in book.worksheets[:12]:
        rows = []
        for r in sheet.iter_rows(values_only=True):
            if any(c is not None for c in r):
                rows.append([c.isoformat()[:10] if hasattr(c, "isoformat") else c for c in r])
            if len(rows) > _MAX_ROWS:
                break
        if not rows:
            continue
        facts = table_facts(rows) if len(rows) <= _MAX_ROWS else ""
        more = f"\n(showing {_ROWS_SHOWN} of {len(rows)} rows)" if len(rows) > _ROWS_SHOWN else ""
        parts.append(f"Sheet \"{sheet.title}\"\n" + (facts + "\n\n" if facts else "") + _as_csv(rows[:_ROWS_SHOWN]) + more)
    book.close()
    return "\n\n".join(parts)


def _docx(path: Path) -> str:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc, out = Document(str(path)), []
    for block in doc.element.body.iterchildren():
        if block.tag.endswith("}p"):
            p = Paragraph(block, doc)
            if p.text.strip():
                style = (p.style.name or "") if p.style is not None else ""
                out.append(("## " if style.startswith(("Heading", "Title")) else "") + p.text)
        elif block.tag.endswith("}tbl"):
            out.append("\n".join(" | ".join(c.text.strip() for c in row.cells) for row in Table(block, doc).rows))
    return "\n".join(out)


def _pptx(path: Path) -> str:
    from pptx import Presentation

    out = []
    for n, slide in enumerate(Presentation(str(path)).slides, 1):
        lines = []
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                lines.append(shape.text_frame.text.strip())
            elif getattr(shape, "has_table", False) and shape.has_table:
                lines += [" | ".join(c.text.strip() for c in r.cells) for r in shape.table.rows]
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame and slide.notes_slide.notes_text_frame.text.strip():
            lines.append("Notes: " + slide.notes_slide.notes_text_frame.text.strip())
        out.append(f"Slide {n}\n" + "\n".join(lines))
    return "\n\n".join(out)


_READERS = {".xlsx": _xlsx, ".xlsm": _xlsx, ".docx": _docx, ".pptx": _pptx}


def read(path: Path, filename: str) -> str | None:
    reader = _READERS.get(Path(filename).suffix.lower())
    if reader is None:
        return None
    try:
        return reader(path).strip() or "(the file opens but has no text in it)"
    except Exception as exc:  # noqa: BLE001
        return f"(could not read this file: {str(exc)[:160]}. It may be damaged, password-protected or an older format.)"
