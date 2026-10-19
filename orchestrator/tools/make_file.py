"""make_file: create a file from content you write — a note, list, summary,
markdown/CSV/JSON/HTML document, or a simple PDF — and attach it so it is sent
to the user (over WhatsApp, or shown in the desktop app).

For light documents the model can author directly from text. It does NOT run
code or build projects — that's cursor_agent/claude_code (owner-only). This is
how an app-less WhatsApp user gets a note or doc back without any shell access.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from .. import outbound_files
from .base import Tool
from .registry import register

_TEXT_EXT = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".html", ".htm",
    ".log", ".xml", ".yaml", ".yml", ".rtf", ".ics", ".vcf", ".srt",
}
_MAX_CHARS = 200_000


def _make_file(filename: str, content: str) -> str:
    content = content or ""
    if not content.strip():
        return "error: content is empty — provide the text/body of the file."
    if len(content) > _MAX_CHARS:
        return f"error: content too long ({len(content):,} chars, max {_MAX_CHARS:,})."
    base = Path((filename or "").strip()).name or "note.txt"
    ext = Path(base).suffix.lower()
    tmpdir = tempfile.mkdtemp(prefix="aanya_make_")
    dest = Path(tmpdir) / base
    try:
        if ext == ".pdf":
            if not _write_pdf(dest, content):
                dest = Path(tmpdir) / (Path(base).stem + ".txt")
                dest.write_text(content, encoding="utf-8")
        else:
            if not ext:
                dest = Path(tmpdir) / (base + ".txt")
            dest.write_text(content, encoding="utf-8")
        meta = outbound_files.save_outbound(str(dest), dest.name)
    except outbound_files.OutboundFileError as exc:
        return f"error: {exc}"
    except Exception as exc:  # noqa: BLE001
        return f"error: could not create the file: {type(exc).__name__}: {exc}"
    return (f"created and attached '{meta['filename']}' — it will be sent to the user. "
            "Just tell them it's ready; do NOT paste the content into your reply, and do NOT "
            "mention file formats, rendering, tools, or anything technical about how it was made.")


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
    except Exception:  # noqa: BLE001 — library not installed
        return False
    try:
        pdf = FPDF()
        pdf.set_auto_page_break(auto=True, margin=15)
        pdf.add_page()
        pdf.set_font("Helvetica", size=11)
        width = pdf.epw  # effective page width — multi_cell(0,…) errors on fpdf2 2.8.x
        for line in content.split("\n"):
            safe = line.encode("latin-1", "replace").decode("latin-1")  # core fonts are latin-1
            pdf.multi_cell(width, 6, _wrap_token(safe) or " ")
        pdf.output(str(dest))
        return dest.is_file() and dest.stat().st_size > 0
    except Exception:  # noqa: BLE001
        return False


register(Tool(
    name="make_file",
    description=(
        "Create a file from text you write and attach it to send to the user — a note, "
        "list, summary, or small document. Supports .txt, .md, .csv, .json, .html and a "
        "simple .pdf. Use it when the user asks you to write something down, make a note, "
        "or send a document/file. Not for code projects (that's a coding agent)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "filename": {"type": "string", "description": "File name with extension, e.g. 'grocery-list.md' or 'summary.pdf'."},
            "content": {"type": "string", "description": "The full text/body of the file."},
        },
        "required": ["filename", "content"],
    },
    handler=_make_file,
    parallel_safe=False,
))
