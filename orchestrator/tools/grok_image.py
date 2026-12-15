"""Generate images with Grok Imagine and save them to disk.

Endpoint and parameters are the Images REST API
(POST https://api.x.ai/v1/images/generations): model grok-imagine-image-2.0,
n in 1..10, aspect_ratio, resolution (1k/1.5k/2k), quality (low/medium/auto,
only on grok-imagine-image-2.0), response_format url|b64_json. Returned URLs
are temporary, so the request asks for b64_json and only downloads a URL if
the API rejects that format or returns a URL anyway.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from .base import Tool
from .registry import register

_API_URL = "https://api.x.ai/v1/images/generations"
_DEFAULT_MODEL = "grok-imagine-image-2.0"
_QUALITY_MODEL = "grok-imagine-image-2.0"
_ENV_DIR = "GROK_MEDIA_DIR"
_DEFAULT_DIR = "~/Documents/aanya/media"
_N_MIN = 1
_N_MAX = 10
_GEN_TIMEOUT = 180
_DOWNLOAD_TIMEOUT = 25

_ASPECT_RATIOS = (
    "1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2",
    "9:19.5", "19.5:9", "9:20", "20:9", "1:2", "2:1",
    "21:9", "5:2", "auto",
)
_RESOLUTIONS = ("1k", "1.5k", "2k")
_QUALITIES = ("low", "medium", "auto")

_UA = "aanya-grok-image"


def _api_key() -> str:
    return os.environ.get("GROK_API_KEY", "").strip()


def _media_dir(output_dir: str | None) -> Path:
    if output_dir and str(output_dir).strip():
        return Path(str(output_dir)).expanduser()
    override = os.environ.get(_ENV_DIR, "").strip()
    if override:
        return Path(override).expanduser()
    return Path(_DEFAULT_DIR).expanduser()


def _slug(text: str, limit: int = 40) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].strip("-")
    return cleaned or "image"


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def _unique_path(directory: Path, label: str, index: int, ext: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    base = f"{_stamp()}_{_slug(label)}_{index}"
    path = directory / f"{base}{ext}"
    n = 2
    while path.exists():
        path = directory / f"{base}_{n}{ext}"
        n += 1
    return path


def _clip(text: str, limit: int = 800) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _error_text(status: int, body: str) -> str:
    raw = (body or "").strip()
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return f"HTTP {status}: {_clip(raw)}"
    if not isinstance(data, dict):
        return f"HTTP {status}: {_clip(raw)}"
    err = data.get("error")
    if isinstance(err, dict):
        message = err.get("message") or err.get("code") or json.dumps(err)
        code = err.get("code")
        if code and code not in str(message):
            message = f"{message} [{code}]"
        return f"HTTP {status}: {_clip(str(message))}"
    if isinstance(err, str) and err.strip():
        return f"HTTP {status}: {_clip(err)}"
    if data.get("message"):
        return f"HTTP {status}: {_clip(str(data.get('message')))}"
    return f"HTTP {status}: {_clip(raw or '(empty body)')}"


def _rejected_b64(status: int, body: str) -> bool:
    if status != 400:
        return False
    low = (body or "").lower()
    return "b64" in low or "response_format" in low or "response format" in low


def _post_json(body: dict, key: str) -> tuple[int, str]:
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        _API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_GEN_TIMEOUT) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        return exc.code, detail


def _download(url: str) -> bytes:
    last: Exception | None = None
    for _attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _UA})
            with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 — one retry, then the caller reports it
            last = exc
    assert last is not None
    raise last


def _ext_for(data: bytes, mime: str | None) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    kind = (mime or "").split(";", 1)[0].strip().lower()
    return {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }.get(kind, "")


def _decode_b64(value: str) -> bytes:
    text = value.strip()
    if text.startswith("data:"):
        text = text.split(",", 1)[-1]
    return base64.b64decode(text, validate=False)


def _as_int(value, default: int | None = None) -> int | None:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _grok_image(
    prompt: str,
    n: int | None = None,
    aspect_ratio: str | None = None,
    resolution: str | None = None,
    quality: str | None = None,
    output_dir: str | None = None,
    label: str | None = None,
    model: str | None = None,
) -> str:
    text = str(prompt).strip() if prompt is not None else ""
    if not text:
        return "error: prompt is required and cannot be empty"

    key = _api_key()
    if not key:
        return "error: GROK_API_KEY is not set"

    chosen = str(model).strip() if model else ""
    if not chosen:
        chosen = _DEFAULT_MODEL

    clamped = ""
    if n is None or n == "":
        count = 1
    else:
        parsed = _as_int(n)
        if parsed is None:
            return f"error: n must be an integer from {_N_MIN} to {_N_MAX}, got {n!r}"
        count = parsed
        if count < _N_MIN:
            clamped = f" (n clamped from {parsed} to {_N_MIN})"
            count = _N_MIN
        elif count > _N_MAX:
            clamped = f" (n clamped from {parsed} to {_N_MAX})"
            count = _N_MAX

    ratio = str(aspect_ratio).strip() if aspect_ratio else ""
    if ratio.lower() == "auto":
        ratio = "auto"
    if ratio and ratio not in _ASPECT_RATIOS:
        allowed = ", ".join(_ASPECT_RATIOS)
        return f"error: aspect_ratio must be one of {allowed}, got {aspect_ratio!r}"

    res = str(resolution).strip().lower() if resolution else ""
    if res and res not in _RESOLUTIONS:
        return f"error: resolution must be one of {', '.join(_RESOLUTIONS)}, got {resolution!r}"

    qual = str(quality).strip().lower() if quality else ""
    if qual and qual not in _QUALITIES:
        return f"error: quality must be one of {', '.join(_QUALITIES)}, got {quality!r}"
    if qual and chosen != _QUALITY_MODEL:
        return (
            "error: quality is only supported on grok-imagine-image-2.0 "
            f"(requested model {chosen})"
        )

    body: dict = {
        "model": chosen,
        "prompt": text,
        "n": count,
        "response_format": "b64_json",
    }
    if ratio:
        body["aspect_ratio"] = ratio
    if res:
        body["resolution"] = res
    if qual:
        body["quality"] = qual

    try:
        status, raw = _post_json(body, key)
    except urllib.error.URLError as exc:
        return f"error: Grok image API request failed: {exc.reason}"
    except Exception as exc:  # noqa: BLE001 — surface the failure, never raise
        return f"error: Grok image API request failed: {exc}"

    via_url = False
    if _rejected_b64(status, raw):
        body["response_format"] = "url"
        via_url = True
        try:
            status, raw = _post_json(body, key)
        except urllib.error.URLError as exc:
            return f"error: Grok image API request failed: {exc.reason}"
        except Exception as exc:  # noqa: BLE001
            return f"error: Grok image API request failed: {exc}"

    if status < 200 or status >= 300:
        return f"error: Grok image API {_error_text(status, raw)}"
    try:
        from .. import metering

        metering.record_units("grok", str(body.get("model") or "image"), "image", float(body.get("n") or 1), what="pictures")
    except Exception:
        pass

    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return f"error: Grok image API returned invalid JSON: {_clip(raw)}"
    if not isinstance(data, dict):
        return f"error: Grok image API returned unexpected JSON: {_clip(raw)}"
    if data.get("error"):
        return f"error: Grok image API {_error_text(status, raw)}"

    items = data.get("data")
    if not isinstance(items, list) or not items:
        return f"error: Grok image API returned no images: {_clip(raw)}"

    model_used = data.get("model") if isinstance(data.get("model"), str) and data.get("model") else chosen
    directory = _media_dir(output_dir)
    name = str(label).strip() if label else text
    saved: list[str] = []
    problems: list[str] = []

    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            problems.append(f"image {index}: response item was not an object")
            continue
        if item.get("respect_moderation") is False:
            problems.append(f"image {index}: filtered by moderation")
            continue
        blob: bytes | None = None
        mime = item.get("mime_type") if isinstance(item.get("mime_type"), str) else None
        b64_value = item.get("b64_json")
        url = item.get("url") if isinstance(item.get("url"), str) else ""
        if isinstance(b64_value, str) and b64_value.strip():
            try:
                blob = _decode_b64(b64_value)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"image {index}: invalid b64_json ({exc})")
                continue
        elif url:
            try:
                blob = _download(url)
                via_url = True
            except Exception as exc:  # noqa: BLE001
                problems.append(f"image {index}: failed to download temporary URL: {exc}")
                continue
        else:
            problems.append(
                f"image {index}: no b64_json or url in the response"
                + (" (filtered by moderation)" if item.get("respect_moderation") is False else "")
            )
            continue
        if not blob:
            problems.append(f"image {index}: empty image bytes")
            continue
        ext = _ext_for(blob, mime)
        if not ext:
            problems.append(
                f"image {index}: unrecognized image bytes "
                f"(mime={mime!r}, magic={blob[:16].hex()})"
            )
            continue
        path = _unique_path(directory, name, index, ext)
        path.write_bytes(blob)
        saved.append(f"{path.resolve()} ({path.stat().st_size} bytes)")

    if not saved:
        detail = "; ".join(problems) or _clip(raw)
        return f"error: Grok image API produced no saved image: {detail}"

    how = " via temporary URL" if via_url else ""
    lines = [f"Generated {len(saved)} image(s) with {model_used}{clamped}{how}:"]
    lines.extend(saved)
    if problems:
        lines.append("Not saved: " + "; ".join(problems))
    return "\n".join(lines)


register(
    Tool(
        name="grok_image",
        description=(
            "Generate images with Grok Imagine (xAI) and save them to disk. "
            "Uses grok-imagine-image-2.0 via POST /v1/images/generations. "
            "Returns the absolute path, byte size, and model id of each saved file "
            f"(default directory ~/Documents/aanya/media/, override with output_dir or {_ENV_DIR}). "
            "This generates new pictures; it does not analyse an existing image."
        ),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Text description of the image to generate.",
                },
                "n": {
                    "type": "integer",
                    "description": (
                        "How many images to generate in this request. "
                        f"Clamped to {_N_MIN}–{_N_MAX}. Default 1."
                    ),
                },
                "aspect_ratio": {
                    "type": "string",
                    "description": (
                        "Output aspect ratio. One of "
                        + ", ".join(_ASPECT_RATIOS)
                        + ". Default auto (the model picks)."
                    ),
                },
                "resolution": {
                    "type": "string",
                    "description": "Output resolution: 1k (default), 1.5k, or 2k.",
                },
                "quality": {
                    "type": "string",
                    "description": (
                        "Generation quality: low, medium, or auto (default). "
                        "Only supported on grok-imagine-image-2.0."
                    ),
                },
                "output_dir": {
                    "type": "string",
                    "description": (
                        "Directory to write the files into. "
                        f"Default ~/Documents/aanya/media/ or {_ENV_DIR}."
                    ),
                },
                "label": {
                    "type": "string",
                    "description": (
                        "Short filename label. When omitted, a slug of the prompt is used."
                    ),
                },
                "model": {
                    "type": "string",
                    "description": f"Image model id. Default {_DEFAULT_MODEL}.",
                },
            },
            "required": ["prompt"],
        },
        handler=_grok_image,
        media_output=True,
    )
)
