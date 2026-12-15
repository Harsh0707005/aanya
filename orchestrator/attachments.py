"""File upload storage and attachment context injection for the chat API.

Uploaded files land under ``~/.aanya/uploads/`` with UUID-prefixed names.
``augment_query()`` turns attachment metadata into prompt text prepended to
the user's message — ``core.run()`` itself is unchanged.
"""

from __future__ import annotations

import base64
import mimetypes
import os
import re
import uuid
from pathlib import Path

from . import file_access

_UPLOAD_ROOT = Path.home() / ".aanya" / "uploads"
_MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # a short phone video is easily 60 MB
_MAX_TEXT_CHARS = 50_000

# Rough extension → MIME when the client omits content_type.
_EXT_TYPES = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".json": "application/json",
    ".csv": "text/csv",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".ts": "text/typescript",
    ".html": "text/html",
    ".css": "text/css",
    ".xml": "application/xml",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}

_TEXT_PREFIXES = ("text/",)
_TEXT_TYPES = {
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-yaml",
    "application/yaml",
    "application/csv",
    "application/x-csv",
}
_CODE_EXTENSIONS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".rb", ".php",
    ".c", ".cpp", ".h", ".hpp", ".cs", ".swift", ".kt", ".scala", ".sh", ".bash",
    ".zsh", ".sql", ".toml", ".ini", ".cfg", ".env", ".yaml", ".yml", ".json",
    ".md", ".markdown", ".txt", ".html", ".css", ".xml", ".csv", ".log",
}


def upload_dir() -> Path:
    return _UPLOAD_ROOT


def _safe_filename(name: str) -> str:
    base = os.path.basename(name or "upload").strip() or "upload"
    base = re.sub(r"[^\w.\- ()]", "_", base)
    return base[:180] or "upload"


def _guess_content_type(filename: str, supplied: str) -> str:
    ct = (supplied or "").split(";", 1)[0].strip().lower()
    if ct and ct != "application/octet-stream":
        return ct
    ext = Path(filename).suffix.lower()
    if ext in _EXT_TYPES:
        return _EXT_TYPES[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return (guessed or "application/octet-stream").lower()


def save_upload(data: bytes, filename: str, content_type: str = "") -> dict:
    """Persist one upload and return metadata for the client + /ask payload."""
    if not data:
        raise ValueError("empty upload")
    if len(data) > _MAX_UPLOAD_BYTES:
        raise ValueError(f"file too large (max {_MAX_UPLOAD_BYTES // (1024 * 1024)} MB)")

    safe = _safe_filename(filename)
    upload_id = uuid.uuid4().hex
    dest_name = f"{upload_id}_{safe}"
    root = upload_dir()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / dest_name
    dest.write_bytes(data)
    file_access.record_owner(upload_id)

    ct = _guess_content_type(safe, content_type)
    meta = {
        "id": upload_id,
        "filename": safe,
        "content_type": ct,
        "size": len(data),
        "path": str(dest),
    }
    # On the shared server the person's workspace is where their tools and
    # coding agents look, so the upload is placed there too (a hard link:
    # one copy on disk), under its own name.
    try:
        from . import user_workspace

        if user_workspace.confined():
            ws = user_workspace.unique_destination(user_workspace.subdir("files"), safe)
            try:
                os.link(dest, ws)
            except OSError:
                ws.write_bytes(data)
            meta["workspace_path"] = str(ws)
    except Exception:  # noqa: BLE001 — the upload itself succeeded
        pass
    return meta


def _resolve_upload_path(path: str) -> Path | None:
    """Return the path only if it is a real file under the upload directory."""
    if not path:
        return None
    try:
        resolved = Path(path).expanduser().resolve()
        root = upload_dir().resolve()
    except OSError:
        return None
    if not str(resolved).startswith(str(root) + os.sep) and resolved != root:
        return None
    if not resolved.is_file():
        return None
    # A client-supplied path must also belong to the caller (production).
    if not file_access.may_access(file_access.file_id_of(resolved)):
        return None
    return resolved


def _truncate(text: str, limit: int | None = None) -> str:
    if limit is None:
        limit = _MAX_TEXT_CHARS
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n… (truncated — {len(text) - limit:,} more characters not shown)"


def _is_text_like(content_type: str, filename: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct.startswith(_TEXT_PREFIXES) or ct in _TEXT_TYPES:
        return True
    ext = Path(filename).suffix.lower()
    return ext in _CODE_EXTENSIONS


def _read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return _truncate(raw.decode(encoding))
        except UnicodeDecodeError:
            continue
    return _truncate(raw.decode("utf-8", errors="replace"))


def _extract_pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        return (
            "(PDF text extraction unavailable — install the `pypdf` package on the "
            "server to read PDF attachments.)"
        )
    try:
        reader = PdfReader(str(path))
        parts: list[str] = []
        for page in reader.pages:
            parts.append(page.extract_text() or "")
        return _truncate("\n".join(parts).strip() or "(no extractable text in PDF)")
    except Exception as exc:
        return f"(could not extract PDF text: {exc})"


def _shrunk(path: Path) -> bytes:
    """The picture, no larger than needed to read it: a phone photo is often
    5 to 12 MB, which is slow to send and over the limit for nothing gained."""
    data = path.read_bytes()
    if len(data) <= 1_500_000:
        return data
    try:
        import io

        from PIL import Image, ImageOps

        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        img.thumbnail((1800, 1800))
        out = io.BytesIO()

        img.convert("RGB").save(out, "JPEG", quality=88)
        small = out.getvalue()
        return small if len(small) < len(data) else data
    except Exception:  # noqa: BLE001 — send it as it is
        return data


def _describe_image(path: Path, filename: str) -> str:
    try:
        from .vision import analyze

        data = _shrunk(path)
        if len(data) > 8 * 1024 * 1024:
            return (
                f"(Image attached: {filename}, {len(data):,} bytes — too large for "
                "automatic vision analysis; refer to the uploaded file on disk.)"
            )
        b64 = base64.b64encode(data).decode("ascii")
        description = analyze(
            b64,
            "Describe this image in detail for an AI assistant. Include any visible text, "
            "UI elements, diagrams, errors, or data the user might be asking about.",
            context=f"Uploaded attachment: {filename}",
        )
        if description.startswith("error:"):
            # Never surface the provider/credit/key details to the user — stay
            # generic so a downstream reply can't leak internals.
            return (
                f"(An image named '{filename}' was attached, but it couldn't be read "
                "automatically right now. If its contents matter, ask the person to say "
                "what's in it.)"
            )
        return _truncate(description)
    except Exception:
        return (
            f"(An image named '{filename}' was attached, but it couldn't be read "
            "automatically right now. If its contents matter, ask the person to say "
            "what's in it.)"
        )


def _attachment_body(meta: dict) -> str:
    path = _resolve_upload_path(meta.get("path") or "")
    filename = meta.get("filename") or "attachment"
    content_type = meta.get("content_type") or ""

    if path is None:
        return f"(attachment file not found on server: {filename})"

    ct = content_type or _guess_content_type(filename, "")

    if ct.startswith("image/") or Path(filename).suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
        return _describe_image(path, filename)

    if ct == "application/pdf" or Path(filename).suffix.lower() == ".pdf":
        return _extract_pdf_text(path)

    from . import office_read

    suffix = Path(filename).suffix.lower()
    if suffix in (".csv", ".tsv"):
        facts = office_read.csv_facts(path)
        return (facts + "\n\n" if facts else "") + _read_text_file(path)
    office = office_read.read(path, filename)
    if office is not None:
        return _truncate(office)

    if _is_text_like(ct, filename):
        return _read_text_file(path)

    size = meta.get("size") or path.stat().st_size
    return (
        f"(Binary file attached: {filename}, type {ct}, {size:,} bytes — "
        "content not inlined; only metadata is available.)"
    )


def format_attachment_block(filename: str, body: str) -> str:
    body = (body or "").strip()
    fence = "````" if "```" in body else "```"
    return f"[Attached File: {filename}]\n{fence}\n{body}\n{fence}"


# One auto-injected block from format_attachment_block / augment_query.
# Fence length matches whatever format_attachment_block chose (``` or ````).
_ATTACHED_FILE_BLOCK_RE = re.compile(
    r"^\[Attached File: [^\]]+\]\n(`{3,})\n.*?\n\1(?:\n+|$)",
    re.DOTALL,
)


def display_query(query: str) -> str:
    """User-visible chat text: strip auto-injected ``[Attached File: …]``
    blocks that ``augment_query`` prepends for the model.

    The augmented form is what gets logged / replayed into the LLM; the app
    bubble must show only what the user actually typed. Safe on already-
    polluted history rows — strips every leading attachment block.
    """
    text = query or ""
    while True:
        match = _ATTACHED_FILE_BLOCK_RE.match(text)
        if not match:
            break
        text = text[match.end() :]
    return text.strip()


def public_attachment_meta(meta: dict) -> dict:
    """Client-safe attachment fields (no on-disk ``path``)."""
    return {
        "id": meta.get("id") or "",
        "filename": meta.get("filename") or meta.get("name") or "file",
        "content_type": meta.get("content_type") or "",
        "size": int(meta.get("size") or 0),
    }


def resolve_upload(file_id: str) -> Path | None:
    """On-disk path for a previously saved upload, or None.

    Same id-prefix glob as outbound_files.resolve — never trusts a
    client-supplied path.
    """
    file_id = (file_id or "").strip()
    if not file_id or not re.fullmatch(r"[0-9a-f]{32}", file_id):
        return None
    root = upload_dir()
    try:
        root_resolved = root.resolve()
    except OSError:
        return None
    if not root_resolved.is_dir():
        return None
    matches = list(root_resolved.glob(f"{file_id}_*"))
    if not matches:
        return None
    candidate = matches[0].resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    if not file_access.may_access(file_id):
        return None
    return candidate if candidate.is_file() else None


def augment_query(text: str, attachments: list[dict] | None) -> str:
    """Prepend extracted attachment context. No-op when *attachments* is empty."""
    text = (text or "").strip()
    items = attachments or []
    if not items:
        return text

    blocks: list[str] = []
    for meta in items:
        if not isinstance(meta, dict):
            continue
        filename = meta.get("filename") or meta.get("name") or "attachment"
        body = _attachment_body(meta)
        ws_path = str(meta.get("workspace_path") or "").strip()
        if ws_path:
            body = f"(saved in your working folder at {ws_path} — use that path with your tools)\n" + body
        blocks.append(format_attachment_block(filename, body))

    if not blocks:
        return text

    prefix = "\n\n".join(blocks)
    if text:
        return f"{prefix}\n\n{text}"
    return prefix
