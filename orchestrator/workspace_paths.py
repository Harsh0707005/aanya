"""One predictable home for the documents, datasets and reports aanya
generates, so they stop landing in random places (the cwd of whatever task,
the home folder, /tmp) where the user can't find them.

Everything a person might want to keep goes under ~/Documents/aanya/<kind>/,
grouped by kind and, for research, by a dated topic folder. Throwaway scratch
(intermediate files only aanya itself reads) still belongs in a temp dir and is
not this module's concern.

AANYA_WORKSPACE_DIR overrides the base; nothing here ever runs on the shared
production server (it's about the owner's own machine).
"""

from __future__ import annotations

import datetime as _dt
import os
import re
from pathlib import Path

_KINDS = ("research", "reports", "data", "documents", "exports")


def base_dir() -> Path:
    override = os.environ.get("AANYA_WORKSPACE_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Documents" / "aanya"


def slugify(text: str, *, max_len: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return (s[:max_len].rstrip("-")) or "untitled"


def kind_dir(kind: str) -> Path:
    kind = kind if kind in _KINDS else "documents"
    return base_dir() / kind


def research_dir(topic: str, *, date: _dt.date | None = None) -> Path:
    """A dated folder for one research effort: ~/Documents/aanya/research/<slug>-YYYY-MM-DD/."""
    d = (date or _dt.date.today()).isoformat()
    return kind_dir("research") / f"{slugify(topic)}-{d}"


def ensure(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def display(path: Path) -> str:
    """The path written for the user, home-relative with a leading ~ (the app
    turns a ~-path in backticks into a clickable Finder link)."""
    path = Path(path)
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def guidance() -> str:
    """One paragraph for the system prompt telling aanya where generated files
    go. Lists the real, already-created base path so it's concrete."""
    base = base_dir()
    return (
        "When you generate a file the user may want to keep — a research document, "
        "a report, a dataset, an export, anything that is itself the deliverable — "
        f"put it under `{display(base)}/` in the right subfolder "
        "(research/ for a researched write-up, in a dated topic folder like "
        "research/web-pentest-2026-10-18/; reports/ for a report; data/ for a "
        "dataset or raw pull; documents/ otherwise), never in the current "
        "directory, the home folder, or a random path. Create the folder if it "
        "isn't there. Purely temporary scratch that only you read goes in a temp "
        "dir instead. Always tell the user the full ~-path in backticks so they "
        "can open it."
    )
