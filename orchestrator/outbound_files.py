"""Files aanya sends BACK to the user — the mirror of attachments.py (files
the user sends TO aanya). Lets a tool (send_file) hand the user a real,
downloadable file in chat — a generated/edited PDF, an image, any document —
instead of only ever describing it in text.

Storage: ``~/.aanya/outbound/<uuid>_<safe-filename>``, served back via
``GET /files/{id}`` (chat_api.py), gated by the same auth as every other chat API route.

Threading through to the chat: scoped per-run via the SAME `scratch_key`
core.run() already generates for the scratchpad (see memory/scratchpad.py's
own docstring for why a ContextVar-keyed dict, not just a ContextVar, is
needed — a tool call may run on a pool thread via
contextvars.copy_context().run(), which propagates the ContextVar's VALUE
but the actual list still needs a plain dict lookup to be found from there).
core.run() reads pending() right before logging the exchange (both the
success and the failure/turn-limit path — a partial success before running
out of budget can still have produced a real file) and merges the metadata
onto the exchange's `trace` JSON (the same column chat_api.py already reads
activity/tasks/outcome from), then clears the pad in its finally block —
ephemeral, never leaks between runs.
"""

from __future__ import annotations

import contextvars
import mimetypes
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from . import file_access

_OUTBOUND_ROOT = Path.home() / ".aanya" / "outbound"
_MAX_FILE_BYTES = 25 * 1024 * 1024  # matches attachments.py's upload cap
# Video and audio are streamed to the chat (the endpoint honours Range), so a
# rendered film is allowed far past the document cap.
_MAX_MEDIA_BYTES = 1024 * 1024 * 1024

_EXT_TYPES = {
    ".txt": "text/plain", ".md": "text/markdown", ".json": "application/json",
    ".csv": "text/csv", ".pdf": "application/pdf", ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".svg": "image/svg+xml", ".zip": "application/zip",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".webm": "video/webm", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

# run key (same as scratchpad's scratch_key) -> ordered list of file metadata
# dicts. In-memory; never persisted beyond being merged onto the exchange.
_FILES: dict[str, list[dict]] = {}

_current_key: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "outbound_files_current_key", default=None
)


# run key -> wall-clock start, and the source paths already attached this run.
_STARTED: dict[str, float] = {}
_SEEN: dict[str, set[str]] = {}


def set_current(key: str | None) -> None:
    _current_key.set(key)
    if key is not None:
        _STARTED.setdefault(key, time.time())


def outbound_dir() -> Path:
    return _OUTBOUND_ROOT


def _safe_filename(name: str) -> str:
    base = os.path.basename(name or "file").strip() or "file"
    base = re.sub(r"[^\w.\- ()]", "_", base)
    return base[:180] or "file"


def guess_content_type(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in _EXT_TYPES:
        return _EXT_TYPES[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return (guessed or "application/octet-stream").lower()


class OutboundFileError(ValueError):
    pass


def withdraw(paths: list[str]) -> None:
    """Take files attached earlier in this run off the reply (an edited version replaces them)."""
    key = _current_key.get()
    if key is None:
        return
    for path in paths:
        try:
            src = os.stat(path)
            for meta in list(_FILES.get(key, [])):
                stored = resolve(meta["id"])
                if stored and os.path.samestat(src, stored.stat()):
                    _FILES[key].remove(meta)
        except (OSError, ValueError):
            continue


def save_outbound(src_path: str, filename: str | None = None) -> dict:
    """Copy a real file on disk into the outbound store. Raises
    OutboundFileError with a message safe to hand straight back to the LLM
    (no path-existence side channel, no attacker-controlled path escape)."""
    try:
        resolved = Path(src_path).expanduser().resolve()
    except OSError as exc:
        raise OutboundFileError(f"could not resolve path {src_path!r}: {exc}") from exc
    if not resolved.is_file():
        raise OutboundFileError(f"no such file: {src_path!r}")
    size = resolved.stat().st_size
    if size == 0:
        raise OutboundFileError(f"file is empty: {src_path!r}")
    is_media = guess_content_type(resolved.name).startswith(("video/", "audio/"))
    cap = _MAX_MEDIA_BYTES if is_media else _MAX_FILE_BYTES
    if size > cap:
        raise OutboundFileError(
            f"file too large ({size:,} bytes, max {cap // (1024 * 1024)} MB): {src_path!r}"
        )

    safe = _safe_filename(filename or resolved.name)
    file_id = uuid.uuid4().hex
    file_access.record_owner(file_id)
    dest_name = f"{file_id}_{safe}"
    root = outbound_dir()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / dest_name
    # A hard link costs nothing for a large render on the same volume; the
    # source can still be edited later because the store keeps its own name.
    try:
        os.link(resolved, dest)
    except OSError:
        shutil.copyfile(resolved, dest)

    meta = {
        "id": file_id,
        "filename": safe,
        "content_type": guess_content_type(safe),
        "size": size,
    }
    key = _current_key.get()
    if key is not None:
        _FILES.setdefault(key, []).append(meta)
        # So naming the same file in the answer doesn't attach it twice.
        _SEEN.setdefault(key, set()).add(str(resolved))
    return meta


def pending(key: str | None = None) -> list[dict]:
    if key is None:
        key = _current_key.get()
    if key is None:
        return []
    return list(_FILES.get(key, []))


def clear(key: str) -> None:
    _FILES.pop(key, None)
    _STARTED.pop(key, None)
    _SEEN.pop(key, None)


# Images and videos named in text (a generator's result, or the final answer)
# are attached so the chat shows them instead of a path.
_MEDIA_EXTS = ("png", "jpg", "jpeg", "gif", "webp", "mp4", "m4v", "mov", "webm")
_MEDIA_PATH_RE = re.compile(
    r"(?<![\w/])((?:~|/)[^\s`'\"<>()\[\]{}|]+\.(?:" + "|".join(_MEDIA_EXTS) + r"))(?![\w])",
    re.IGNORECASE,
)
# On the shared server a finished document exists only in the person's folder
# there, so one named in the final answer is attached as well: a path they can't
# open is no delivery.
_DOC_PATH_RE = re.compile(
    r"(?<![\w/])((?:~|/)[^\s`'\"<>()\[\]{}|]+\.(?:pdf|xlsx?|csv|docx?|pptx?|zip|mp3|m4a|wav))(?![\w])", re.IGNORECASE)
_SPACED_PATH_RE = re.compile(
    r"(?:^[\-*\s]*|`)((?:~|/)[^`\n]+?\.(?:" + "|".join(_MEDIA_EXTS) + r"))(?=`|\s*$|\s*\()", re.IGNORECASE | re.MULTILINE)
_MAX_AUTO_PER_RUN = 12
_MTIME_SLACK_SECONDS = 5.0


def _shared_workspace() -> Path | None:
    """The person's own folder on the shared server, or None elsewhere."""
    try:
        from . import user_workspace

        return user_workspace.root().resolve() if user_workspace.confined() else None
    except Exception:  # noqa: BLE001
        return None


def attach_media_paths(text: str, *, key: str | None = None) -> list[dict]:
    """Attach the image/video files named in `text` that were created or
    changed during this run. Older files are left alone (a path to an earlier
    render is a reference, not output), as are files already attached this
    run. Never raises."""
    if key is None:
        key = _current_key.get()
    if key is None or not text:
        return []
    started = _STARTED.get(key)
    seen = _SEEN.setdefault(key, set())
    added: list[dict] = []
    home = _shared_workspace()
    named = _MEDIA_PATH_RE.findall(text) + (_DOC_PATH_RE.findall(text) if home else [])
    # A name with spaces in it: whole when alone on its line or in backticks.
    named += [p for p in _SPACED_PATH_RE.findall(text) if " " in p]
    for raw in named:
        if len(seen) >= _MAX_AUTO_PER_RUN:
            break
        candidate = raw.rstrip(".,;:")
        try:
            path = Path(candidate).expanduser().resolve()
            if not path.is_file() or str(path) in seen:
                continue
            if path.is_relative_to(outbound_dir().resolve()):
                continue
            if home and path.suffix.lower().lstrip(".") not in _MEDIA_EXTS and not path.is_relative_to(home):
                continue
            if started is not None and path.stat().st_mtime < started - _MTIME_SLACK_SECONDS:
                continue
            seen.add(str(path))
            added.append(save_outbound(str(path)))
        except (OSError, OutboundFileError, ValueError):
            continue
    return added


def resolve(file_id: str) -> Path | None:
    """The on-disk path for a previously-saved outbound file, or None if it
    doesn't exist (never trusts a client-supplied path, only ever globs by
    the server-generated id prefix under the outbound root)."""
    file_id = (file_id or "").strip()
    if not file_id or not re.fullmatch(r"[0-9a-f]{32}", file_id):
        return None
    root = outbound_dir()
    matches = list(root.glob(f"{file_id}_*"))
    if not matches:
        return None
    candidate = matches[0].resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    if not file_access.may_access(file_id):
        return None
    return candidate if candidate.is_file() else None
