"""view_image — look at an image file, or a frame of a video file, with a
vision model and answer a question about it.

Why this exists: the GAIA validation run lost questions that hinged on
READING a picture (a frame of a YouTube video, sheet music, a labelled
diagram) because the only image path aanya had was pixel maths / OCR on the
raw file. `screen_capture` looks at the screen and `browser_vision` at the
automation browser; nothing looked at a file on disk. This does, through the
same `vision.analyze()` (ModelProvider, never a raw SDK call).

    view_image(path="frame.png", question="What text is on the red banner?")
    view_image(path="clip.mp4", at_seconds=30, question="...")
    view_image(path="clip.mp4", at_seconds=[28, 30, 32], question="...")

Video frames are extracted with ffmpeg (already on this Mac). Images are
downscaled to the same 1568px edge the screen path uses.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..vision import analyze
from .base import Tool
from .registry import register

_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic"}
_VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v", ".mpg", ".mpeg", ".gifv"}
_MAX_EDGE_PX = 1568
_MAX_FRAMES = 8

# Keys we may pull from the repo `.env` when the live process never loaded them.
# Long-running aanya processes often start without sourcing `.env`; this module
# is hot-reloaded on mtime change, so the fix must live HERE (not config/vision).
_VISION_ENV_KEYS = (
    "VISION_PROVIDER",
    "VISION_MODEL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
)


def _parse_dotenv(path: Path) -> dict[str, str]:
    """Tiny KEY=VALUE parser — no new dependency. Never logs values."""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].lstrip()
        if "=" not in s:
            continue
        key, _, val = s.partition("=")
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[key] = val
    return out


def _ensure_vision_env() -> None:
    """If VISION_PROVIDER is missing in the process env, setdefault vision keys
    from the project's `.env`. Never overwrites an already-set value."""
    if os.environ.get("VISION_PROVIDER"):
        return
    # view_image.py → tools/ → orchestrator/ → repo root
    dotenv = Path(__file__).resolve().parents[2] / ".env"
    parsed = _parse_dotenv(dotenv)
    for key in _VISION_ENV_KEYS:
        if key in parsed:
            os.environ.setdefault(key, parsed[key])


def _analyze_with_fallback(image_b64: str, question: str, context: str | None = None) -> str:
    """Call vision.analyze with a short provider fallback chain.

    analyze() returns an 'error:' string (does not raise) when a provider is
    out of credits / unavailable. Try the configured provider, then claude,
    then openai — restoring VISION_PROVIDER after each attempt.
    """
    _ensure_vision_env()
    candidates: list[str] = []
    for name in (os.environ.get("VISION_PROVIDER") or "", "claude", "openai"):
        n = name.strip().lower()
        if n and n not in candidates:
            candidates.append(n)

    previous = os.environ.get("VISION_PROVIDER")
    last_error = "error: no vision provider candidates"
    try:
        for candidate in candidates:
            os.environ["VISION_PROVIDER"] = candidate
            text = analyze(image_b64, question, context=context)
            if not (text or "").startswith("error:"):
                return text
            last_error = text
        return last_error
    finally:
        if previous is None:
            os.environ.pop("VISION_PROVIDER", None)
        else:
            os.environ["VISION_PROVIDER"] = previous


def _resolve(path: str) -> Path:
    """The file on THIS machine. For a person confined to a server workspace
    that means inside their workspace, nowhere else."""
    from .. import user_workspace

    if user_workspace.confined():
        p, err = user_workspace.confine(path)
        if p is None:
            raise FileNotFoundError((err or "").removeprefix("error: ") or f"no such file: {path}")
        if not p.is_file():
            raise FileNotFoundError(
                f"no such file in the server workspace: {path}. A picture on the person's own "
                "computer is given by its full path there")
        return p
    p = Path(os.path.expanduser(os.path.expandvars(path or ""))).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"no such file: {p}")
    return p


def _is_here(arguments: dict) -> bool:
    """True when the path names an existing file on the brain that the caller
    may read: with a remote brain the call then runs here, not on the
    person's computer (a render or screenshot made in the server workspace)."""
    try:
        return _resolve(str(arguments.get("path") or "")).is_file()
    except (FileNotFoundError, OSError, ValueError):
        return False


_CROP_MAX_EDGE_PX = 2048   # a deliberate crop keeps more detail than a whole image


def _parse_region(region, width: int, height: int):
    """[x0, y0, x1, y1] in pixels, or fractions 0-1 of the image size."""
    if region is None:
        return None
    try:
        vals = [float(v) for v in region]
    except (TypeError, ValueError):
        raise ValueError("region must be [x0, y0, x1, y1]")
    if len(vals) != 4:
        raise ValueError("region must have exactly four numbers [x0, y0, x1, y1]")
    if all(0.0 <= v <= 1.0 for v in vals):
        vals = [vals[0] * width, vals[1] * height, vals[2] * width, vals[3] * height]
    x0, y0, x1, y1 = (int(round(v)) for v in vals)
    x0, x1 = max(0, min(x0, x1)), min(width, max(x0, x1))
    y0, y1 = max(0, min(y0, y1)), min(height, max(y0, y1))
    if x1 - x0 < 4 or y1 - y0 < 4:
        raise ValueError(f"region {region} is empty or outside the image ({width}x{height})")
    return (x0, y0, x1, y1)


def _crop_b64(src: Path, region) -> tuple[str, str]:
    """Crop with Pillow; keep full resolution up to _CROP_MAX_EDGE_PX."""
    import io

    from PIL import Image

    with Image.open(src) as im:
        im.load()
        box = _parse_region(region, im.width, im.height)
        crop = im.convert("RGB").crop(box)
        long_edge = max(crop.size)
        if long_edge > _CROP_MAX_EDGE_PX:
            f = _CROP_MAX_EDGE_PX / long_edge
            crop = crop.resize((max(1, int(crop.width * f)), max(1, int(crop.height * f))), Image.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        note = f"crop {box} of a {im.width}x{im.height} image, sent at {crop.width}x{crop.height}"
    return base64.b64encode(buf.getvalue()).decode("ascii"), note


def _to_png_b64(src: Path) -> str:
    """Convert/downscale any supported still image to a base64 PNG."""
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp.close()
    try:
        if src.suffix.lower() == ".gif":
            # first frame; sips does not handle animated gifs reliably
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-frames:v", "1", tmp.name],
                           check=True, capture_output=True, timeout=60)
        elif shutil.which("sips"):
            subprocess.run(["sips", "-s", "format", "png", "-Z", str(_MAX_EDGE_PX), str(src), "--out", tmp.name],
                           check=True, capture_output=True, timeout=60)
        else:
            # No sips off macOS (the Linux server): Pillow does the same job.
            from PIL import Image

            with Image.open(src) as im:
                im.load()
                im = im.convert("RGB")
                im.thumbnail((_MAX_EDGE_PX, _MAX_EDGE_PX), Image.LANCZOS)
                im.save(tmp.name, format="PNG")
        with open(tmp.name, "rb") as f:
            return base64.b64encode(f.read()).decode("ascii")
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


def _duration(video: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(video)],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        return float(out) if out else None
    except Exception:
        return None


def _frame_b64(video: Path, at: float) -> str:
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp.close()
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{at:.3f}", "-i", str(video),
             "-frames:v", "1", "-vf", f"scale='min({_MAX_EDGE_PX},iw)':-2", tmp.name],
            check=True, capture_output=True, timeout=120,
        )
        with open(tmp.name, "rb") as f:
            data = f.read()
        if not data:
            raise RuntimeError(f"ffmpeg produced no frame at {at}s")
        return base64.b64encode(data).decode("ascii")
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


DEFAULT_QUESTION = (
    "Describe everything visible precisely: all text verbatim (keep spelling, casing and "
    "punctuation), numbers, labels, objects, colours, layout, and anything unusual."
)


# ---- prompt/answer assembly shared by the local handler and the device
# executor (device_exec.execute_view_image). The Mac reads/crops/extracts the
# pixels; everything the vision model is TOLD lives here so the two paths can
# never word it differently.

def resolve_question(question: str = "") -> str:
    return (question or "").strip() or DEFAULT_QUESTION


def still_context(name: str, size: int) -> str:
    return f"An image file on disk: {name} ({size} bytes)."


def crop_context(note: str, name: str) -> str:
    return f"A {note} from the file {name}."


def crop_prefix(note: str) -> str:
    return f"[{note}] "


def frame_context(t: float, name: str, duration: float | None = None) -> str:
    return f"A single frame extracted at {t:.2f}s from the video file {name}" + (
        f" (duration {duration:.1f}s)." if duration else "."
    )


def frame_prefix(t: float) -> str:
    return f"[frame at {t:.2f}s] "


def frame_error(t: float, detail: str) -> str:
    return f"{frame_prefix(t)}error: {detail}"


def join_answers(parts: list[str]) -> str:
    return "\n\n".join(parts)


def _view_image(path: str, question: str = "", at_seconds=None, region=None) -> str:
    try:
        src = _resolve(path)
    except FileNotFoundError as e:
        return f"error: {e}"
    question = resolve_question(question)
    ext = src.suffix.lower()
    is_video = ext in _VIDEO_EXT or at_seconds is not None

    if not is_video:
        if ext not in _IMAGE_EXT:
            return f"error: unsupported file type {ext!r} (images: {sorted(_IMAGE_EXT)}; videos need at_seconds)"
        if region is not None:
            try:
                b64, note = _crop_b64(src, region)
            except ValueError as e:
                return f"error: {e}"
            except Exception as e:
                return f"error: could not crop image: {str(e)[:200]}"
            ctx = crop_context(note, src.name)
            return crop_prefix(note) + _analyze_with_fallback(b64, question, context=ctx)
        try:
            b64 = _to_png_b64(src)
        except subprocess.CalledProcessError as e:
            return f"error: could not read image: {(e.stderr or b'').decode(errors='replace')[:300]}"
        except Exception as e:  # noqa: BLE001 - an unreadable or damaged picture
            return f"error: could not read image: {str(e)[:300]}"
        ctx = still_context(src.name, src.stat().st_size)
        return _analyze_with_fallback(b64, question, context=ctx)

    if not shutil.which("ffmpeg"):
        return "error: ffmpeg is not installed, cannot extract video frames"
    if at_seconds is None:
        at_seconds = [0.0]
    if not isinstance(at_seconds, (list, tuple)):
        at_seconds = [at_seconds]
    try:
        times = [float(t) for t in at_seconds]
    except (TypeError, ValueError):
        return f"error: at_seconds must be a number or a list of numbers, got {at_seconds!r}"
    if len(times) > _MAX_FRAMES:
        return f"error: at most {_MAX_FRAMES} frames per call (got {len(times)})"
    dur = _duration(src)
    if dur is not None:
        bad = [t for t in times if t < 0 or t > dur + 0.5]
        if bad:
            return f"error: timestamps {bad} are outside the video's duration ({dur:.1f}s)"
    out = []
    for t in times:
        try:
            b64 = _frame_b64(src, t)
        except Exception as e:
            out.append(frame_error(t, str(e)[:200]))
            continue
        ctx = frame_context(t, src.name, dur)
        out.append(frame_prefix(t) + _analyze_with_fallback(b64, question, context=ctx))
    return join_answers(out)


register(Tool(
    name="view_image",
    aliases={'file_path': 'path', 'image_path': 'path', 'image': 'path'},
    description=(
        "Look at an IMAGE FILE on disk, or a FRAME of a VIDEO FILE, with a vision model and "
        "answer a question about it — reading text verbatim, counting things, reading a "
        "diagram, sheet music, a chart, a photo. Use this whenever a question depends on "
        "what a picture or a video frame shows; do NOT try to decode pictures with pixel "
        "maths or OCR alone. For a video pass at_seconds (one number or a short list, "
        "e.g. [29, 30, 31] to be safe around a timestamp); frames are extracted with ffmpeg. "
        "Attachments, downloaded videos (yt-dlp) and screenshots all work. To read a SMALL detail inside a "
        "LARGE image (a sign in a panorama, a label on a poster) pass `region`; to FIND where that detail is, "
        "use image_locate first."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute or ~ path to the image or video file."},
            "question": {"type": "string", "description": "What to determine from the picture. Ask for exact text/counts when that is what you need."},
            "at_seconds": {
                "description": "For a video: the timestamp(s) in seconds to look at. A number, or a list of up to 8 numbers.",
                "anyOf": [{"type": "number"}, {"type": "array", "items": {"type": "number"}}],
            },
            "region": {
                "type": "array",
                "items": {"type": "number"},
                "description": (
                    "Optional crop [x0, y0, x1, y1] — pixels, or fractions 0-1 of the image. A crop is sent at up to "
                    "2048px (a whole image is downscaled to 1568px), so use it to read small text/objects in a big image. "
                    "If you do not know WHERE the thing is, call image_locate instead of guessing crops."
                ),
            },
        },
        "required": ["path"],
    },
    handler=_view_image,
    parallel_safe=True,
    # Reads a file on the USER'S machine (attachments, downloads, screenshots).
    # With a remote brain the Mac reads/crops/extracts and ships the pixels up;
    # the vision analysis happens here — see device_exec.execute_view_image.
    runs_on="device",
    bridgeable=False,
    # ...unless the file is in the caller's own space on the brain.
    local_when=_is_here,
))
