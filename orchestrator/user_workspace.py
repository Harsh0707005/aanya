"""Each person's working folder on the server, and the rule that confines a
non-owner's file tools and coding agents to it.

Why: coding agents (cursor_agent / claude_code) used to run on the USER'S own
Mac over the device link, which meant a person without Cursor or Claude Code
installed could not have aanya make them so much as a PDF, and the model was
told to ask them to update the app. Now the agents run ON THE SERVER, the way
hosted coding agents do, and each person has a folder of their own there:

    <user root>/workspace/
        files/      what the person sent (chat uploads, fetch_from_device)
        projects/   repositories and project folders the agents work in
        out/        results the agents and make_file produce

In dev (the owner's own Mac) and for the owner in production nothing is
confined: the workspace is the owner's home directory, exactly as before.
For every other signed-in person in production (`confined()`), a path given
to a file tool or a coding agent is resolved INSIDE their workspace and
refused if it escapes it (symlinks included), and the agents run in a
sandbox that can see nothing else (see agent_sandbox.py).

Nothing here knows about any particular tool.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import deployment, user_scope

SUBDIRS = ("files", "projects", "out")
_SAFE_NAME_RE = re.compile(r"[^\w.\- ()]+")


def confined(user_id=None) -> bool:
    """True when the current (or given) user's files live in a confined
    workspace: production, and not the owner."""
    if not deployment.is_production():
        return False
    uid = user_id if user_id is not None else user_scope.effective_user_id()
    try:
        return not user_scope.is_owner(uid)
    except Exception:
        return True  # fail closed: an unknown identity is not the owner


def root(user_id=None) -> Path:
    """The workspace root. Owner / dev: the home directory (unchanged
    behaviour). Confined user: ``<user root>/workspace``, created 0700."""
    if not confined(user_id):
        return Path.home()
    from . import credentials

    path = credentials.user_root(user_id) / "workspace"
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
        for sub in SUBDIRS:
            (path / sub).mkdir(exist_ok=True)
    except OSError:
        pass
    return path


def subdir(name: str, user_id=None) -> Path:
    """``files`` / ``projects`` / ``out`` for the current user. For the owner
    these are plain folders under the home directory's aanya workspace so a
    tool that needs "somewhere to put received files" has one in dev too."""
    if name not in SUBDIRS:
        raise ValueError(f"unknown workspace subdir {name!r}")
    if confined(user_id):
        path = root(user_id) / name
    else:
        from . import workspace_paths

        path = workspace_paths.base_dir() / {"files": "received", "projects": "projects", "out": "documents"}[name]
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return path


def confine(path: str | None, *, default: Path | None = None, user_id=None) -> tuple[Path | None, str | None]:
    """Resolve ``path`` for the current user. Returns ``(path, None)`` or
    ``(None, "error: ...")``.

    Unconfined (dev / owner): ``~`` and env vars expanded, nothing else
    checked — the caller does its own existence checks as before.

    Confined: an empty path is the workspace root (or ``default``); a
    relative path is taken from the workspace root; an absolute path must
    already lie inside the workspace. The real path (symlinks resolved) must
    stay inside too, so a link planted in the workspace cannot reach out."""
    raw = (path or "").strip()
    if not confined(user_id):
        if not raw:
            return (default if default is not None else Path.home()), None
        return Path(os.path.expanduser(os.path.expandvars(raw))), None

    base = root(user_id)
    if not raw:
        return (default if default is not None else base), None
    raw = os.path.expandvars(raw)
    if raw.startswith("~"):
        # "~" means the person's own space here, not the server's home.
        raw = str(base) + raw[1:] if raw in ("~", "~/") or raw.startswith("~/") else raw
    candidate = Path(raw) if os.path.isabs(raw) else base / raw
    try:
        base_real = base.resolve()
        # Resolve the deepest existing ancestor so a not-yet-created file
        # still gets a verdict.
        probe = candidate
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        probe_real = probe.resolve()
    except OSError as exc:
        return None, f"error: could not resolve path {path!r}: {exc}"
    if probe_real != base_real and base_real not in probe_real.parents:
        return None, (
            f"error: {path!r} is outside your workspace. On this shared server your files live "
            f"under {base} (files/ = what the person sent you, projects/ = code, out/ = results); "
            "use a path inside it, or fetch_from_device to bring a file over from the person's "
            "own computer first."
        )
    # Rebuild the path from the real base so the returned path is inside it
    # even when the caller gave a symlinked spelling.
    try:
        rel = candidate.resolve(strict=False).relative_to(base_real)
        return base_real / rel, None
    except (ValueError, OSError):
        return candidate, None


def safe_filename(name: str) -> str:
    base = os.path.basename(name or "file").strip() or "file"
    return _SAFE_NAME_RE.sub("_", base)[:180] or "file"


def unique_destination(folder: Path, filename: str) -> Path:
    """``folder/filename``, with ``-2``, ``-3``… appended before the extension
    when the name is taken, so a second fetch never overwrites the first."""
    name = safe_filename(filename)
    dest = folder / name
    if not dest.exists():
        return dest
    stem, suffix = os.path.splitext(name)
    for n in range(2, 1000):
        cand = folder / f"{stem}-{n}{suffix}"
        if not cand.exists():
            return cand
    return folder / f"{stem}-{os.getpid()}{suffix}"


def prompt_block(user_id=None) -> str:
    """One paragraph for a confined user's request context: where their
    files are, so the model and its agents work in the right place. Empty
    when nothing is confined (dev / owner), so the cached prompt is untouched."""
    if not confined(user_id):
        return ""
    base = root(user_id)
    return (
        f"Your working folder for this person on the server is `{base}`. Files they sent you "
        f"are in `{base}/files/` (every chat attachment is saved there too), code and projects "
        f"go in `{base}/projects/`, and anything you produce for them goes in `{base}/out/`. "
        "The coding agents (cursor_agent / claude_code) run on this server inside that folder "
        "and cannot see anything outside it. A file that exists only on the person's own "
        "computer is brought over with fetch_from_device(path) before an agent can work on it; "
        "a finished file is handed back with send_file (it appears in the chat) or "
        "save_to_device (written onto their computer). Ordinary documents, sheets and decks take one "
        "make_file call, and a change to any existing file (PDF, Office, picture, video, audio) takes one edit_file call: use it before writing any script for an edit, and for a tweak run it again on the original file with the changed values (older notes or saved routines that do such an edit with ffmpeg, rembg or python scripts are out of date). For custom work the shell's python3 already has openpyxl, python-docx, python-pptx, "
        "pandas, matplotlib, reportlab, weasyprint, Pillow, pypdf and beautifulsoup4, with soffice, pdftoppm and "
        "ffmpeg beside it; nothing needs installing. Never quote this server path to the "
        "person, nor folders like out/ or files/; describe files by name."
    )
