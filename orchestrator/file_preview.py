"""What a file looks like, for showing it inside an app without downloading it.

PDFs, Word files, sheets and slides become page pictures; text and code come
back as text. Pages are made once, by the same editor edit_file uses, inside
the person's own sandbox, and kept by file id (a stored file never changes).
"""

from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path

PAGED = {".pdf", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".odt", ".ods", ".odp", ".rtf"}
TEXT = {".txt", ".md", ".csv", ".tsv", ".json", ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".xml", ".yml", ".yaml", ".log", ".sql", ".sh", ".java", ".kt", ".swift", ".c", ".cpp", ".h", ".go", ".rs", ".rb", ".php", ".srt", ".ics", ".vcf", ".ini", ".toml"}
WEB = {".html", ".htm", ".svg"}
_MAX_TEXT = 200_000
_MAX_PAGES = 40
_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()


def _root() -> Path:
    return Path.home() / ".aanya" / "previews"


def _lock(file_id: str) -> threading.Lock:
    with _guard:
        if len(_locks) > 500:
            _locks.clear()
        return _locks.setdefault(file_id, threading.Lock())


def describe(file_id: str, path: Path, name: str) -> dict:
    """{"kind": "pages"|"text"|"web"|"none", ...} for a file the caller may already read."""
    ext = Path(name).suffix.lower()
    if ext in TEXT or ext in WEB:
        raw = path.read_bytes()[: _MAX_TEXT + 4]
        return {"kind": "web" if ext in WEB else "text", "text": raw.decode("utf-8", errors="replace")[:_MAX_TEXT], "cut": path.stat().st_size > _MAX_TEXT}
    if ext not in PAGED:
        return {"kind": "none"}
    folder = _root() / file_id
    with _lock(file_id):
        pages = _pages(folder)
        if not pages:
            problem = _render(path, ext, folder)
            pages = _pages(folder)
            if not pages:
                return {"kind": "none", "why": problem or "it could not be opened"}
    return {"kind": "pages", "pages": [_size(p) for p in pages], "cut": len(pages) >= _MAX_PAGES}


def page(file_id: str, number: int) -> Path | None:
    pages = _pages(_root() / file_id)
    return pages[number - 1] if 1 <= number <= len(pages) else None


def _pages(folder: Path) -> list[Path]:
    return sorted(folder.glob("p*.jpg")) if folder.is_dir() else []


def _size(p: Path) -> list[int]:
    from PIL import Image

    with Image.open(p) as im:
        return [im.width, im.height]


def _render(path: Path, ext: str, folder: Path) -> str | None:
    from . import agent_sandbox, user_workspace
    from .tools import edit_file

    # The sandbox sees only the person's own folder, so the file visits it.
    home = user_workspace.root() if user_workspace.confined() else _root()
    work = home / f".preview-{folder.name}"
    shutil.rmtree(work, ignore_errors=True)
    try:
        work.mkdir(parents=True)
        source = work / f"file{ext}"
        try:
            os.link(path, source)
        except OSError:
            shutil.copyfile(path, source)
        steps = [] if ext == ".pdf" else [{"do": "convert", "to": "pdf"}]
        steps.append({"do": "preview_pages", "limit": _MAX_PAGES})
        argv, env, problem = edit_file.command([str(source)], steps, work / "out")
        if problem:
            return "previews are not available on this server"
        result = edit_file._run(argv, env)
        if result.get("error"):
            return result["error"]
        folder.mkdir(parents=True, exist_ok=True)
        for n, made in enumerate(result.get("files") or [], 1):
            shutil.move(made, folder / f"p{n:03d}.jpg")
        return None
    except OSError as exc:
        return f"it could not be opened ({exc.__class__.__name__})"
    finally:
        shutil.rmtree(work, ignore_errors=True)
