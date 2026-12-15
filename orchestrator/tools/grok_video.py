"""Generate a video with Grok Imagine and save it to disk.

Video generation is asynchronous. POST https://api.x.ai/v1/videos/generations
returns a request_id; GET https://api.x.ai/v1/videos/{request_id} is polled
until status is done, failed, or expired. The completed video is a temporary
URL, downloaded immediately. Model id grok-imagine-video-1.5. Duration 1–15
seconds, aspect_ratio, resolution 480p/720p/1080p, and an optional image
(image-to-video) are the documented request fields this tool exposes.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from .base import Tool
from .registry import register

_START_URL = "https://api.x.ai/v1/videos/generations"
_POLL_URL = "https://api.x.ai/v1/videos/{request_id}"
_DEFAULT_MODEL = "grok-imagine-video-1.5"
_ENV_DIR = "GROK_MEDIA_DIR"
_DEFAULT_DIR = "~/Documents/aanya/media"
_START_TIMEOUT = 60
_DOWNLOAD_TIMEOUT = 120
_DEFAULT_POLL_TIMEOUT = 480  # 8 minutes, inside the 5–10 minute default range
_MIN_POLL_TIMEOUT = 30
_MAX_POLL_TIMEOUT = 900
_DEFAULT_POLL_INTERVAL = 5
_MIN_POLL_INTERVAL = 1
_MAX_POLL_INTERVAL = 30
_DURATION_MIN = 1
_DURATION_MAX = 15

_ASPECT_RATIOS = ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3")
_RESOLUTIONS = ("480p", "720p", "1080p")

_UA = "aanya-grok-video"


def _api_key() -> str:
    return os.environ.get("GROK_API_KEY", "").strip()


def _videos_dir(output_dir: str | None) -> Path:
    if output_dir and str(output_dir).strip():
        return Path(str(output_dir)).expanduser()
    override = os.environ.get(_ENV_DIR, "").strip()
    root = Path(override).expanduser() if override else Path(_DEFAULT_DIR).expanduser()
    return root / "videos"


def _slug(text: str, limit: int = 40) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].strip("-")
    return cleaned or "video"


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def _unique_path(directory: Path, label: str, ext: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    base = f"{_stamp()}_{_slug(label)}_1"
    path = directory / f"{base}{ext}"
    n = 2
    while path.exists():
        path = directory / f"{base}_{n}{ext}"
        n += 1
    return path


def _disabled_line(body: str) -> str | None:
    """When the API says video generation is unavailable, quote it verbatim."""
    low = body.lower()
    if "not enabled" in low or "permission_denied" in low:
        return f"not enabled: {_clip(body)}"
    return None


def _clip(text: str, limit: int = 800) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _as_int(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


def _request(method: str, url: str, key: str, body: dict | None, timeout: float) -> tuple[int, str]:
    data = None
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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


def _video_ext(data: bytes) -> str | None:
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return ".mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return ".avi"
    return None


def _ffprobe_bin() -> str | None:
    found = shutil.which("ffprobe")
    if found:
        return found
    brew = Path("/opt/homebrew/bin/ffprobe")
    if brew.is_file():
        return str(brew)
    return None


def _ffprobe_format(path: Path) -> tuple[str, str] | None:
    """(format_name, stderr). None when ffprobe is not installed.

    format_name is empty when ffprobe ran and did not accept the file.
    """
    binary = _ffprobe_bin()
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [
                binary, "-v", "error",
                "-show_entries", "format=format_name",
                "-of", "default=nw=1:nk=1",
                str(path),
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "", str(exc)
    err = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return "", err or f"ffprobe exit {proc.returncode}"
    return proc.stdout.decode("utf-8", errors="replace").strip(), err


def _image_input(image: str) -> dict | str:
    raw = str(image).strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://", "data:")):
        return {"url": raw}
    path = Path(raw).expanduser()
    if not path.is_file():
        return f"error: image not found: {path}"
    blob = path.read_bytes()
    if blob.startswith(b"\x89PNG"):
        mime = "image/png"
    elif blob.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif len(blob) >= 12 and blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        return "error: image must be JPEG, PNG, or WebP (got unrecognized bytes)"
    encoded = base64.b64encode(blob).decode("ascii")
    return {"url": f"data:{mime};base64,{encoded}"}


def _cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _heartbeat(message: str) -> None:
    try:
        from .. import ui

        ui.write_line(ui.sub_status_line(ui.current_label(), message))
    except Exception:
        pass


def _sleep(seconds: float, cancel_event: threading.Event | None) -> bool:
    """Sleep up to `seconds`. Return False if cancelled."""
    deadline = time.monotonic() + seconds
    while True:
        if _cancelled(cancel_event):
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        time.sleep(min(0.25, remaining))


def _grok_video(
    prompt: str,
    aspect_ratio: str | None = None,
    duration: int | None = None,
    resolution: str | None = None,
    image: str | None = None,
    generate_audio: bool | None = None,
    timeout_seconds: int | None = None,
    poll_interval_seconds: int | None = None,
    output_dir: str | None = None,
    label: str | None = None,
    model: str | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    text = str(prompt).strip() if prompt is not None else ""
    if not text:
        return "error: prompt is required and cannot be empty"
    if _cancelled(cancel_event):
        return "(cancelled)"

    key = _api_key()
    if not key:
        return "error: GROK_API_KEY is not set"

    chosen = str(model).strip() if model else ""
    if not chosen:
        chosen = _DEFAULT_MODEL

    ratio = str(aspect_ratio).strip() if aspect_ratio else ""
    if ratio and ratio not in _ASPECT_RATIOS:
        return (
            "error: aspect_ratio must be one of "
            f"{', '.join(_ASPECT_RATIOS)}, got {aspect_ratio!r}"
        )

    res = str(resolution).strip().lower() if resolution else ""
    if res and res not in _RESOLUTIONS:
        return f"error: resolution must be one of {', '.join(_RESOLUTIONS)}, got {resolution!r}"

    seconds = None
    if duration is not None and duration != "":
        seconds = _as_int(duration)
        if seconds is None or seconds < _DURATION_MIN or seconds > _DURATION_MAX:
            return (
                f"error: duration must be an integer from {_DURATION_MIN} to "
                f"{_DURATION_MAX} seconds, got {duration!r}"
            )

    timeout = _DEFAULT_POLL_TIMEOUT if timeout_seconds in (None, "") else _as_int(timeout_seconds)
    if timeout is None:
        return f"error: timeout_seconds must be an integer, got {timeout_seconds!r}"
    timeout_note = ""
    if timeout < _MIN_POLL_TIMEOUT or timeout > _MAX_POLL_TIMEOUT:
        bounded = _clamp(timeout, _MIN_POLL_TIMEOUT, _MAX_POLL_TIMEOUT)
        timeout_note = f" (timeout_seconds clamped from {timeout} to {bounded})"
        timeout = bounded

    interval = _DEFAULT_POLL_INTERVAL if poll_interval_seconds in (None, "") else _as_int(poll_interval_seconds)
    if interval is None:
        return f"error: poll_interval_seconds must be an integer, got {poll_interval_seconds!r}"
    interval = _clamp(interval, _MIN_POLL_INTERVAL, _MAX_POLL_INTERVAL)

    body: dict = {"model": chosen, "prompt": text}
    if ratio:
        body["aspect_ratio"] = ratio
    if res:
        body["resolution"] = res
    if seconds is not None:
        body["duration"] = seconds
    if generate_audio is not None:
        body["generate_audio"] = bool(generate_audio)
    if image:
        image_field = _image_input(image)
        if isinstance(image_field, str) and image_field.startswith("error:"):
            return image_field
        if isinstance(image_field, dict):
            body["image"] = image_field

    try:
        status, raw = _request("POST", _START_URL, key, body, _START_TIMEOUT)
    except urllib.error.URLError as exc:
        return f"error: Grok video API request failed: {exc.reason}"
    except Exception as exc:  # noqa: BLE001
        return f"error: Grok video API request failed: {exc}"

    if status < 200 or status >= 300:
        disabled = _disabled_line(raw)
        if disabled:
            return f"error: {disabled}"
        return f"error: Grok video API HTTP {status}: {_clip(raw)}"

    try:
        started = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return f"error: Grok video API returned invalid JSON: {_clip(raw)}"
    if not isinstance(started, dict):
        return f"error: Grok video API returned unexpected JSON: {_clip(raw)}"
    request_id = started.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip():
        return f"error: Grok video API returned no request_id: {_clip(raw)}"
    request_id = request_id.strip()

    poll_url = _POLL_URL.format(request_id=urllib.parse.quote(request_id, safe=""))
    deadline = time.monotonic() + timeout
    attempts = 0
    max_attempts = int(timeout / interval) + 2
    last_body = raw
    while True:
        if _cancelled(cancel_event):
            return "(cancelled)"
        attempts += 1
        try:
            pstatus, plast = _request("GET", poll_url, key, None, _START_TIMEOUT)
        except urllib.error.URLError as exc:
            return f"error: Grok video poll failed: {exc.reason}"
        except Exception as exc:  # noqa: BLE001
            return f"error: Grok video poll failed: {exc}"
        last_body = plast
        if pstatus < 200 or pstatus >= 300:
            disabled = _disabled_line(plast)
            if disabled:
                return f"error: {disabled}"
            return f"error: Grok video API HTTP {pstatus}: {_clip(plast)}"
        try:
            data = json.loads(plast) if plast.strip() else {}
        except json.JSONDecodeError:
            return f"error: Grok video poll returned invalid JSON: {_clip(plast)}"
        if not isinstance(data, dict):
            return f"error: Grok video poll returned unexpected JSON: {_clip(plast)}"
        state = str(data.get("status") or "")
        _heartbeat(f"grok video {request_id} status={state or 'unknown'} (poll {attempts})")
        if state == "done":
            break
        if state in ("failed", "expired"):
            disabled = _disabled_line(plast)
            if disabled:
                return f"error: {disabled}"
            return f"error: Grok video generation {state}: {_clip(plast)}"
        if attempts >= max_attempts or time.monotonic() >= deadline:
            return (
                f"error: Grok video generation timed out after {timeout}s "
                f"({attempts} polls, last status={state or 'unknown'}): {_clip(plast)}"
            )
        if not _sleep(interval, cancel_event):
            return "(cancelled)"

    video = data.get("video") if isinstance(data.get("video"), dict) else {}
    if video.get("respect_moderation") is False:
        return f"error: Grok video filtered by moderation: {_clip(last_body)}"
    url = video.get("url") if isinstance(video.get("url"), str) else ""
    if not url.strip():
        return f"error: Grok video generation done but returned no url: {_clip(last_body)}"

    try:
        blob = _download(url.strip())
    except Exception as exc:  # noqa: BLE001
        return f"error: failed to download Grok video: {exc}"

    ext = _video_ext(blob)
    if ext is None:
        return (
            "error: downloaded file is not a video "
            f"(magic={blob[:16].hex() or 'empty'}, {len(blob)} bytes)"
        )

    name = str(label).strip() if label else text
    path = _unique_path(_videos_dir(output_dir), name, ext)
    path.write_bytes(blob)
    probe = _ffprobe_format(path)
    if probe is not None and not probe[0]:
        detail = probe[1] or "ffprobe rejected the file"
        try:
            path.unlink()
        except OSError:
            pass
        return f"error: ffprobe rejected the downloaded video: {_clip(detail)}"

    model_used = data.get("model") if isinstance(data.get("model"), str) and data.get("model") else chosen
    size = path.stat().st_size
    reported = video.get("duration")
    try:
        from .. import metering

        metering.record_units("grok", str(model_used), "video_second", float(reported or body.get("duration") or 6), what="video")
    except Exception:
        pass
    extra = f", duration {reported}s" if reported is not None else ""
    if probe and probe[0]:
        extra += f", ffprobe {probe[0]}"
    elif probe is None:
        extra += ", ffprobe not installed"
    note = timeout_note
    return (
        f"Saved video with {model_used}{note}:\n"
        f"{path.resolve()} ({size} bytes{extra})"
    )


register(
    Tool(
        name="grok_video",
        description=(
            "Generate a video with Grok Imagine (xAI) and save the file to disk. "
            "Submits POST /v1/videos/generations (model grok-imagine-video-1.5) and polls "
            "GET /v1/videos/{request_id} until the video is done, then downloads it. "
            "Returns the absolute path and byte size. "
            f"Default directory ~/Documents/aanya/media/videos/ (override with output_dir or {_ENV_DIR}). "
            "If video generation is not enabled on the account, the tool returns the API's "
            "literal error and does not substitute an image. "
            "Pass image (local path or URL) to animate a still (image-to-video)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "What the video should show.",
                },
                "aspect_ratio": {
                    "type": "string",
                    "description": (
                        "One of " + ", ".join(_ASPECT_RATIOS) + ". Default 16:9."
                    ),
                },
                "duration": {
                    "type": "integer",
                    "description": (
                        f"Length in seconds, {_DURATION_MIN}–{_DURATION_MAX}. "
                        "API default is 8 when omitted."
                    ),
                },
                "resolution": {
                    "type": "string",
                    "description": "480p (API default), 720p, or 1080p.",
                },
                "image": {
                    "type": "string",
                    "description": (
                        "Optional still to animate (image-to-video): a local file path, "
                        "an http(s) URL, or a data URL. JPEG, PNG, or WebP."
                    ),
                },
                "generate_audio": {
                    "type": "boolean",
                    "description": (
                        "Whether the clip includes an audio track. "
                        "Omit to keep the API default (audio on). Pass false for a silent video."
                    ),
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": (
                        f"How long to poll before giving up. Default {_DEFAULT_POLL_TIMEOUT} "
                        f"(clamped to {_MIN_POLL_TIMEOUT}–{_MAX_POLL_TIMEOUT})."
                    ),
                },
                "poll_interval_seconds": {
                    "type": "integer",
                    "description": (
                        f"Seconds between status polls. Default {_DEFAULT_POLL_INTERVAL}."
                    ),
                },
                "output_dir": {
                    "type": "string",
                    "description": "Directory to write the video into.",
                },
                "label": {
                    "type": "string",
                    "description": "Short filename label. Defaults to a slug of the prompt.",
                },
                "model": {
                    "type": "string",
                    "description": f"Video model id. Default {_DEFAULT_MODEL}.",
                },
            },
            "required": ["prompt"],
        },
        handler=_grok_video,
        media_output=True,
        parallel_safe=False,  # one long generation; don't fan out several at once
    )
)
