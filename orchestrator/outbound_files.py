"""Files aanya sends BACK to the user — the mirror of attachments.py (files
the user sends TO aanya). Lets a tool (send_file) hand the user a real,
downloadable file in chat — a generated/edited PDF, an image, any document —
instead of only ever describing it in text.

Storage: ``~/.aanya/outbound/<uuid>_<safe-filename>``, served back via
``GET /files/{id}`` (pwa.py), gated by the same auth as every other PWA route.

Threading through to the chat: scoped per-run via the SAME `scratch_key`
core.run() already generates for the scratchpad (see memory/scratchpad.py's
own docstring for why a ContextVar-keyed dict, not just a ContextVar, is
needed — a tool call may run on a pool thread via
contextvars.copy_context().run(), which propagates the ContextVar's VALUE
but the actual list still needs a plain dict lookup to be found from there).
core.run() reads pending() right before logging the exchange (both the
success and the failure/turn-limit path — a partial success before running
out of budget can still have produced a real file) and merges the metadata
onto the exchange's `trace` JSON (the same column pwa.py already reads
activity/tasks/outcome from), then clears the pad in its finally block —
ephemeral, never leaks between runs.
"""

from __future__ import annotations

import contextvars
import mimetypes
import os
import re
import uuid
from pathlib import Path

from . import file_access

_OUTBOUND_ROOT = Path.home() / ".aanya" / "outbound"
_MAX_FILE_BYTES = 25 * 1024 * 1024  # matches attachments.py's upload cap

_EXT_TYPES = {
    ".txt": "text/plain", ".md": "text/markdown", ".json": "application/json",
    ".csv": "text/csv", ".pdf": "application/pdf", ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".svg": "image/svg+xml", ".zip": "application/zip",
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


def set_current(key: str | None) -> None:
    _current_key.set(key)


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
    if size > _MAX_FILE_BYTES:
        raise OutboundFileError(
            f"file too large ({size:,} bytes, max {_MAX_FILE_BYTES // (1024 * 1024)} MB): {src_path!r}"
        )

    safe = _safe_filename(filename or resolved.name)
    file_id = uuid.uuid4().hex
    file_access.record_owner(file_id)
    dest_name = f"{file_id}_{safe}"
    root = outbound_dir()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / dest_name
    dest.write_bytes(resolved.read_bytes())

    meta = {
        "id": file_id,
        "filename": safe,
        "content_type": guess_content_type(safe),
        "size": size,
    }
    key = _current_key.get()
    if key is not None:
        _FILES.setdefault(key, []).append(meta)
    return meta


def pending(key: str | None = None) -> list[dict]:
    if key is None:
        key = _current_key.get()
    if key is None:
        return []
    return list(_FILES.get(key, []))


def clear(key: str) -> None:
    _FILES.pop(key, None)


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
