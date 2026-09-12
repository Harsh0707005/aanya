"""Identify image bytes: magic sniff, sha256, Pillow dimensions, dHash.

sha256 over the raw bytes (post-decompression, pre-transformation) is the
ONLY identity used for dedupe. dHash is always computed and stored for
Phase 3 near-dup *linking*, but Phase 1 deliberately never merges or
dedupes on it — see compute_dhash docstring.
"""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass
from typing import Optional

# Sniffed mime → preferred S3/file extension. Never take the extension from
# the URL — CDNs lie, and content-addressed keys must match the bytes.
_MIME_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/x-icon": "ico",
    "image/vnd.microsoft.icon": "ico",
    "image/svg+xml": "svg",
    "image/avif": "avif",
}


@dataclass(frozen=True)
class ImageIdentity:
    sha256: str
    mime: str
    bytes_len: int
    width: Optional[int]
    height: Optional[int]
    dhash: Optional[int]  # NULL for SVG / undecodable — never used for Phase-1 dedupe
    ext: str


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sniff_mime(data: bytes) -> str:
    """Return a mime type from magic bytes, never from a filename/URL."""
    if not data:
        return "application/octet-stream"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    if data[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    # AVIF / HEIF brand in an ISO BMFF box
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (
        b"avif",
        b"avis",
        b"mif1",
    ):
        return "image/avif"
    head = data[:1024]
    # SVG: bare <svg or <?xml … <svg within the first KB
    try:
        text = head.decode("utf-8", errors="ignore")
    except Exception:
        text = ""
    lowered = text.lstrip().lower()
    if lowered.startswith("<svg") or (
        lowered.startswith("<?xml") and "<svg" in lowered
    ):
        return "image/svg+xml"
    if re.search(r"<svg[\s>]", text, re.IGNORECASE):
        return "image/svg+xml"
    return "application/octet-stream"


def ext_for_mime(mime: str) -> str:
    return _MIME_EXT.get(mime, "bin")


def _svg_dimensions(data: bytes) -> tuple[Optional[int], Optional[int]]:
    try:
        text = data[:8192].decode("utf-8", errors="ignore")
    except Exception:
        return None, None
    # Prefer explicit width/height attrs; fall back to viewBox.
    wm = re.search(r'\bwidth\s*=\s*["\']?\s*([0-9.]+)', text, re.I)
    hm = re.search(r'\bheight\s*=\s*["\']?\s*([0-9.]+)', text, re.I)
    if wm and hm:
        try:
            return int(float(wm.group(1))), int(float(hm.group(1)))
        except ValueError:
            pass
    vb = re.search(
        r'\bviewBox\s*=\s*["\']?\s*([0-9.\-]+)\s+([0-9.\-]+)\s+([0-9.\-]+)\s+([0-9.\-]+)',
        text,
        re.I,
    )
    if vb:
        try:
            return int(float(vb.group(3))), int(float(vb.group(4)))
        except ValueError:
            return None, None
    return None, None


def pixel_dimensions(data: bytes, mime: str | None = None) -> tuple[Optional[int], Optional[int]]:
    mime = mime or sniff_mime(data)
    if mime == "image/svg+xml":
        return _svg_dimensions(data)
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            return int(img.width), int(img.height)
    except Exception:
        return None, None


def compute_dhash(data: bytes, mime: str | None = None) -> Optional[int]:
    """64-bit difference hash (grayscale 9×8, left-to-right per row).

    Stored on every raster image for Phase 3 near-dup *linking*. Phase 1
    deliberately does NOT merge, link, or dedupe on dHash — sha256 is the
    only identity. SVG / corrupt / undecodable ⇒ None.
    """
    mime = mime or sniff_mime(data)
    if mime == "image/svg+xml":
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            # Convert first so palette / RGBA / CMYK all collapse cleanly.
            gray = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            # Pillow 14 deprecates getdata; prefer get_flattened_data when present.
            if hasattr(gray, "get_flattened_data"):
                pixels = list(gray.get_flattened_data())
            else:
                pixels = list(gray.getdata())
    except Exception:
        return None
    bits = 0
    bit = 0
    for row in range(8):
        for col in range(8):
            left = pixels[row * 9 + col]
            right = pixels[row * 9 + col + 1]
            if left > right:
                bits |= 1 << bit
            bit += 1
    return bits


def identify(data: bytes) -> ImageIdentity:
    """Full identity tuple for a blob of image bytes."""
    mime = sniff_mime(data)
    w, h = pixel_dimensions(data, mime)
    return ImageIdentity(
        sha256=sha256_hex(data),
        mime=mime,
        bytes_len=len(data),
        width=w,
        height=h,
        dhash=compute_dhash(data, mime),  # stored; never used for Phase-1 dedupe
        ext=ext_for_mime(mime),
    )


def is_plausible_image(data: bytes, content_type: str | None = None) -> bool:
    """Accept image/* (and a few CDN-ish octet-stream / SVG text cases)."""
    mime = sniff_mime(data)
    if mime.startswith("image/"):
        return True
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("image/"):
        return True
    if ct in ("application/octet-stream", "binary/octet-stream") and len(data) >= 8:
        # Magic disagreed, but the server claimed binary — still reject unless
        # we sniffed something; already handled above.
        return False
    if ct in ("text/xml", "application/xml", "text/plain") and mime == "image/svg+xml":
        return True
    return False
