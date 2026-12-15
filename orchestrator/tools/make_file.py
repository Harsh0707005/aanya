"""make_file: create a file from content you write — a note, list, summary,
markdown/CSV/JSON/HTML document, or a simple PDF — save it to a real location
on disk AND attach it so it is sent to the user (shown in the desktop app, or
over WhatsApp).

For light documents the model can author directly from text. It does NOT run
code or build projects — that's cursor_agent/claude_code (owner-only).

Where the file lands:
  - If you pass `path` (a folder or a full file path), it is written exactly
    there — this is how "save the report to <location>" works.
  - Otherwise it goes to the canonical workspace folder
    (~/Documents/aanya/documents/), never a hidden temp dir.
  - On the shared production server there is no useful local path, so the file
    is delivered as an attachment only and no path is reported.

Either way the tool returns the REAL path it wrote (when there is one). Report
that path to the user — never invent one.
"""

from __future__ import annotations

import contextvars
import tempfile
from pathlib import Path

from .. import deployment, outbound_files, workspace_paths
from .base import Tool
from .registry import register

_TEXT_EXT = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".html", ".htm",
    ".log", ".xml", ".yaml", ".yml", ".rtf", ".ics", ".vcf", ".srt",
}
_MAX_CHARS = 200_000


def _resolve_dest(path: str | None, base: str) -> Path:
    """Where to write, honouring an explicit destination.

    `path` may be a directory (write base inside it) or a full file path (use
    it as-is). With no path, use the canonical workspace documents folder."""
    if path and path.strip():
        p = Path(path.strip()).expanduser()
        looks_like_dir = (
            path.strip().endswith(("/", "\\"))
            or (p.exists() and p.is_dir())
            or p.suffix == ""
        )
        return (p / base) if looks_like_dir else p
    return workspace_paths.kind_dir("documents") / base


def _make_file(filename: str, content: str, path: str | None = None) -> str:
    content = content or ""
    if not content.strip():
        return "error: content is empty — provide the text/body of the file."
    if len(content) > _MAX_CHARS:
        return f"error: content too long ({len(content):,} chars, max {_MAX_CHARS:,})."
    base = Path((filename or "").strip()).name or "note.txt"

    # On the shared production server the file goes into the caller's own
    # workspace (out/, or a path inside the workspace they named) and is
    # attached to the message. The path is the server's, not the person's, so
    # the model is told not to quote it — but it is real, so a coding agent
    # or a later tool can pick the file up again.
    from .. import user_workspace

    if user_workspace.confined():
        dest, err = user_workspace.confine(path, default=user_workspace.subdir("out") / base)
        if err:
            return err
        if dest is None or dest.is_dir() or (not dest.suffix and not dest.exists()):
            dest = (dest or user_workspace.subdir("out")) / base
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return "error: could not create the file."
        if not _write(dest, content):
            return "error: could not create the file."
        try:
            meta = outbound_files.save_outbound(str(dest), dest.name)
        except outbound_files.OutboundFileError as exc:
            return f"error: {exc}"
        return (
            f"Created '{meta['filename']}' and attached it to this message — it will be "
            f"sent to the user (kept at {dest} in your working folder if you need it again). "
            "Tell them it's ready and attached here; do not quote that path and do not paste "
            "the file's full contents into your reply." + _note()
        )
    if deployment.is_production():
        dest = Path(tempfile.mkdtemp(prefix="aanya_make_")) / base
        if not _write(dest, content):
            return "error: could not create the file."
        try:
            meta = outbound_files.save_outbound(str(dest), dest.name)
        except outbound_files.OutboundFileError as exc:
            return f"error: {exc}"
        return (
            f"Created '{meta['filename']}' and attached it to this message — it will be "
            "sent to the user. Tell them it's ready and attached here; do not paste the "
            "file's full contents into your reply." + _note()
        )

    # Owner's own machine: write a real file at a real, reportable path.
    try:
        dest = _resolve_dest(path, base)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not _write(dest, content):
            return "error: could not create the file."
        outbound_files.save_outbound(str(dest), dest.name)  # also attach for chat
    except outbound_files.OutboundFileError as exc:
        return f"error: {exc}"
    except Exception as exc:  # noqa: BLE001
        return f"error: could not create the file: {type(exc).__name__}: {exc}"
    disp = workspace_paths.display(dest)
    return (
        f"Saved the file to {disp} and attached it to this message. Tell the user it's "
        f"ready and give them the path `{disp}` in backticks so they can open it. Do not "
        "paste the file's full contents into your reply." + _note()
    )


# What a person should not be sent without a second look (a formula that gives an error).
_SIZE: contextvars.ContextVar[str] = contextvars.ContextVar("make_file_size", default="")
_PROBLEM: contextvars.ContextVar[str] = contextvars.ContextVar("make_file_problem", default="")


def _note() -> str:
    p, size = _PROBLEM.get(), _SIZE.get()
    return size + (f" CHECK: {p}. Fix it and make the file again before you answer." if p else "")


def _write(dest: Path, content: str) -> bool:
    """Write content to dest, picking PDF vs text by extension. Returns whether
    a non-empty file now exists. A PDF that can't be built falls back to .txt."""
    ext = dest.suffix.lower()
    _PROBLEM.set("")
    _SIZE.set("")
    try:
        if ext in (".xlsx", ".docx", ".pptx"):
            from .. import docs_maker

            problem = getattr(docs_maker, ext[1:])(dest, content)
            if ext == ".xlsx" and problem:
                _PROBLEM.set(problem)
            return dest.is_file() and dest.stat().st_size > 0
        if ext == ".pdf":
            from .. import docs_maker

            try:
                if docs_maker.pdf(dest, content):
                    pages = docs_maker.PAGES.pop(str(dest), 0)
                    if pages:
                        _SIZE.set(f" It is {pages} page{'s' if pages > 1 else ''} long.")
                    return True
            except Exception as exc:  # noqa: BLE001
                _PROBLEM.set(f"the designed layout failed ({type(exc).__name__}), so this is a plain one")
            if _write_pdf(dest, content):
                return True
            dest = dest.with_suffix(".txt")  # fall back to plain text
        elif not ext:
            dest = dest.with_name(dest.name + ".txt")
        dest.write_text(content, encoding="utf-8")
        return dest.is_file() and dest.stat().st_size > 0
    except Exception:  # noqa: BLE001
        return False


_UNICODE_ASCII = {
    "\u2014": "-", "\u2013": "-", "\u2012": "-", "\u2212": "-",   # — – ‒ −
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u2032": "'",   # ‘ ’ ‚ ′
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"',   # “ ” „ ″
    "\u2026": "...", "\u2022": "- ", "\u00a0": " ", "\u2009": " ", # … • nbsp thin-sp
    "\u2192": "->", "\u2190": "<-", "\u00b7": "- ", "\u2013": "-",
}


def _latin1(line: str) -> str:
    """Map common typographic Unicode to ASCII so fpdf's latin-1 core fonts
    show a real dash/quote instead of a '?' replacement character."""
    for u, a in _UNICODE_ASCII.items():
        line = line.replace(u, a)
    return line.encode("latin-1", "replace").decode("latin-1")


def _wrap_token(line: str, limit: int = 100) -> str:
    """Insert soft breaks into any unbroken run longer than `limit` chars so
    fpdf can lay it out (a long URL / no-space string otherwise errors with
    'Not enough horizontal space to render a single character')."""
    out = []
    for word in line.split(" "):
        while len(word) > limit:
            out.append(word[:limit])
            word = word[limit:]
        out.append(word)
    return " ".join(out)


def _write_pdf(dest: Path, content: str) -> bool:
    try:
        from fpdf import FPDF
        from fpdf.enums import XPos, YPos
    except Exception:  # noqa: BLE001 — library not installed
        return False
    try:
        pdf = FPDF()
        pdf.set_auto_page_break(auto=True, margin=15)
        pdf.add_page()
        pdf.set_font("Helvetica", size=11)
        width = pdf.epw  # effective page width — multi_cell(0,…) errors on fpdf2 2.8.x
        for line in content.split("\n"):
            safe = _latin1(line)  # typographic unicode -> ascii, then latin-1
            # Explicit new_x=LMARGIN, new_y=NEXT: fpdf2 2.8.x defaults multi_cell
            # to new_x=RIGHT, so every line after the first would start at the
            # right margin and render OFF the page (text present but invisible).
            pdf.multi_cell(width, 6, _wrap_token(safe) or " ",
                           new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.output(str(dest))
        return dest.is_file() and dest.stat().st_size > 0
    except Exception:  # noqa: BLE001
        return False


register(Tool(
    name="make_file",
    description=(
        "Create a finished file from text you write and attach it for the user, in ONE call: documents, "
        "spreadsheets, slides, checklists, letters, notes. It does the layout; do not write a script for "
        "these. Formats by extension: "
        ".xlsx = CSV text, each sheet starting with a line '## Sheet: Name'; a lone cell on a line is a title, a blank "
        "line starts a new table (its first row is the header), a line 'Chart: column, Title, A2:A13, B1:B13' draws a chart beside the data (column, bar, line or pie; label cells, then each series including its heading; chart lines don't count as rows); cells starting with = are live formulas (count rows from "
        "the top of the sheet, blank and title lines included), and money like ₹60,000, percents and dates become real "
        "values; quote any text or money cell that has a comma in it, but write formulas bare: =IF(D4<0,\"Owes\",\"Gets back\"). "
        ".pptx = Markdown, one slide per '# Title' (the first is the cover: title plus a line or two); short bullets, a "
        "| table |, a chart as a ```chart bar (or line, pie) block of CSV rows with a header, and a last line 'Notes: ...' "
        "for the speaker. "
        ".docx and .pdf = Markdown (headings, lists, '- [ ]' checkboxes, tables, bold, quotes); a .pdf may instead be a "
        "complete HTML page with its own CSS when a special design is wanted. An optional first line 'accent: 1F7A6D' "
        "sets the colour; pick one that suits the subject. For a .pdf that must be one page add a line 'fit: 1 page'. All scripts and ₹ print correctly. "
        "Also .txt, .md, .csv, .json, .html as they are. Short writing meant to be read or pasted (a message, an email, a letter, a poem, a few lines of code) goes in your "
        "reply, not in a file, unless they asked for a file. Use it when the user asks you to write something down, make "
        "a note, or save/send a document or report. Pass `path` when the user names where it "
        "should go (a folder or a full file path) — it is written exactly there; otherwise it "
        "goes to ~/Documents/aanya/documents/. The tool returns the real path it wrote — give "
        "that exact path to the user, never a guessed one. Not for code projects (that's a "
        "coding agent)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "filename": {"type": "string", "description": "File name with extension, e.g. 'budget.xlsx', 'deck.pptx' or 'summary.pdf'."},
            "content": {"type": "string", "description": "The full text/body of the file."},
            "path": {"type": "string", "description": "Optional destination: a folder (e.g. '~/Documents/aanya/reports') or a full file path. Use it when the user says where to put the file. If omitted, the file goes to ~/Documents/aanya/documents/."},
        },
        "required": ["filename", "content"],
    },
    handler=_make_file,
    parallel_safe=False,
))
