"""image_locate — find a SMALL thing in a BIG image, coarse-to-fine, with a
vision model doing the looking at every step.

The GAIA test run showed the failure this replaces: workers reached the right
Street View panorama (8192x4096 px), then burned 60 tool calls cropping it
blind — "keeps re-cropping and re-viewing the same panoramas" was the stuck
verdict on every one of them. A vision model cannot see a 300px sign inside
an 8000px image that has been downscaled to 1568px; it can see it in a cell.

Procedure (3-6 vision calls total, never a loop the model has to drive):
  1. tile the image into a numbered grid (overlapping cells), render a contact
     sheet, ask the vision model which cell(s) contain the target;
  2. crop the chosen cell(s) at FULL resolution; if a crop is still large,
     tile it again once (one more round);
  3. ask the detailed question on the final crop(s) and return the answer,
     the crop file paths and their coordinates in the original.

Sources: an image file, a frame of a video (at_seconds), or a Google Street
View panorama by pano id (tiles fetched and stitched; the browser's network
log / the Maps URL gives the pano id). Everything goes through
vision.analyze() — the ModelProvider path, never a raw SDK call.
"""

from __future__ import annotations

import base64
import io
import os
import re
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .base import Tool


def analyze(image_b64: str, question: str, context: str | None = None) -> str:
    """Vision call with the same provider-fallback chain view_image uses."""
    try:
        from .view_image import _analyze_with_fallback
        return _analyze_with_fallback(image_b64, question, context=context)
    except ImportError:
        from ..vision import analyze as _plain
        return _plain(image_b64, question, context=context)

from .registry import register

_OUT_DIR = Path.home() / ".aanya" / "locate"
_PANO_DIR = Path.home() / ".aanya" / "panos"
_TILE_URL = "https://streetviewpixels-pa.googleapis.com/v1/tile?cb_client=maps_sv.tactile&panoid={pano}&x={x}&y={y}&zoom={z}"
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
_THUMB_EDGE = 420          # each grid cell on the contact sheet
_FINAL_MAX_EDGE = 2048     # a final crop is sent at up to this size
_BIG_EDGE = 1600           # a crop larger than this gets one more round
_MAX_PICKS = 2             # cells followed per round
_OVERLAP = 0.12


def _font(size: int):
    from PIL import ImageFont
    for cand in ("/System/Library/Fonts/Helvetica.ttc", "/System/Library/Fonts/Supplemental/Arial.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(cand, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _b64_jpeg(im, quality=88) -> str:
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _grid_for(w: int, h: int) -> tuple[int, int]:
    aspect = w / max(1, h)
    cols = max(2, min(8, round(3 * aspect)))
    rows = max(2, min(4, round(3 / aspect))) if aspect < 1 else 3
    if max(w, h) < 1200:
        cols, rows = min(cols, 3), min(rows, 2)
    return cols, rows


def _cells(w: int, h: int, cols: int, rows: int):
    cw, ch = w / cols, h / rows
    ox, oy = cw * _OVERLAP, ch * _OVERLAP
    out = []
    for r in range(rows):
        for c in range(cols):
            x0 = max(0, int(c * cw - ox)); y0 = max(0, int(r * ch - oy))
            x1 = min(w, int((c + 1) * cw + ox)); y1 = min(h, int((r + 1) * ch + oy))
            out.append((x0, y0, x1, y1))
    return out


def _contact_sheet(im, cells, cols, rows):
    from PIL import Image, ImageDraw
    thumbs = []
    for (x0, y0, x1, y1) in cells:
        t = im.crop((x0, y0, x1, y1))
        f = _THUMB_EDGE / max(t.size)
        t = t.resize((max(1, int(t.width * f)), max(1, int(t.height * f))), Image.LANCZOS)
        thumbs.append(t)
    tw = max(t.width for t in thumbs); th = max(t.height for t in thumbs)
    pad = 8
    sheet = Image.new("RGB", (cols * (tw + pad) + pad, rows * (th + pad) + pad), (30, 30, 30))
    draw = ImageDraw.Draw(sheet)
    font = _font(max(28, tw // 8))
    for i, t in enumerate(thumbs):
        r, c = divmod(i, cols)
        x = pad + c * (tw + pad); y = pad + r * (th + pad)
        sheet.paste(t, (x, y))
        label = str(i + 1)
        bbox = draw.textbbox((0, 0), label, font=font)
        bw, bh = bbox[2] - bbox[0] + 14, bbox[3] - bbox[1] + 10
        draw.rectangle((x, y, x + bw, y + bh), fill=(200, 20, 20))
        draw.text((x + 7, y + 3), label, fill=(255, 255, 255), font=font)
    return sheet


def _pick_cells(answer: str, n_cells: int) -> list[int]:
    if re.search(r"\bnone\b", answer or "", re.I) and not re.search(r"\d", answer or ""):
        return []
    nums = []
    for m in re.finditer(r"\b(\d{1,2})\b", answer or ""):
        k = int(m.group(1))
        if 1 <= k <= n_cells and k not in nums:
            nums.append(k)
    return nums[:_MAX_PICKS]


def _fetch_pano(pano_id: str, zoom: int) -> Path:
    """Stitch a Street View panorama from its tiles (cached on disk)."""
    from PIL import Image
    pano_id = re.sub(r"[^A-Za-z0-9_\-]", "", pano_id or "")
    if not pano_id:
        raise ValueError("pano_id is required")
    zoom = max(1, min(int(zoom), 5))
    _PANO_DIR.mkdir(parents=True, exist_ok=True)
    out = _PANO_DIR / f"{pano_id}_z{zoom}.jpg"
    if out.exists() and out.stat().st_size > 0:
        return out
    cols, rows = 2 ** zoom, 2 ** (zoom - 1)

    def get(xy):
        x, y = xy
        req = urllib.request.Request(_TILE_URL.format(pano=pano_id, x=x, y=y, z=zoom), headers={"User-Agent": _UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            return xy, Image.open(io.BytesIO(data)).convert("RGB")
        except Exception:
            return xy, None

    with ThreadPoolExecutor(max_workers=16) as pool:
        tiles = dict(pool.map(get, [(x, y) for y in range(rows) for x in range(cols)]))
    good = [t for t in tiles.values() if t is not None]
    if not good:
        raise RuntimeError(f"no tiles for pano {pano_id} at zoom {zoom} (wrong id, or the pano is not public)")
    ts = good[0].width
    pano = Image.new("RGB", (cols * ts, rows * ts), (0, 0, 0))
    for (x, y), t in tiles.items():
        if t is not None:
            pano.paste(t, (x * ts, y * ts))
    pano.save(out, quality=92)
    return out


def locate_file(target: str, src: Path, origin: str | None = None,
                question: str | None = None, max_rounds: int = 2) -> str:
    """The coarse-to-fine locate core, run on an image file that is ALREADY on
    this machine. Shared by the local handler (``_image_locate``) and the
    device executor (``device_exec.execute_image_locate``), which writes the
    pixels the Mac shipped up to a temp file and calls this — so the analysis
    (and the crops it saves under ~/.aanya/locate) happens where the brain is.
    """
    from PIL import Image
    if not (target or "").strip():
        return "error: target is required (what to look for, e.g. 'a white van with a Union Jack on the bonnet')"
    origin = origin or f"file {Path(src).name}"
    try:
        im = Image.open(src); im.load(); im = im.convert("RGB")
    except Exception as e:
        return f"error: could not load the image: {str(e)[:200]}"
    return _locate_in_image(im, origin, target, question, max_rounds)


def _image_locate(target: str, path: str | None = None, pano_id: str | None = None, zoom: int = 4,
                  at_seconds=None, question: str | None = None, max_rounds: int = 2) -> str:
    if not (target or "").strip():
        return "error: target is required (what to look for, e.g. 'a white van with a Union Jack on the bonnet')"
    if not path and not pano_id:
        return "error: give either path (image/video file) or pano_id (Street View panorama)"
    # ---- source image
    try:
        if pano_id:
            src = _fetch_pano(pano_id, zoom)
            origin = f"Street View pano {pano_id} at zoom {zoom}"
        else:
            src = Path(os.path.expanduser(path)).resolve()
            if not src.is_file():
                return f"error: no such file: {src}"
            if at_seconds is not None or src.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}:
                from .view_image import _frame_b64
                t = float(at_seconds[0] if isinstance(at_seconds, (list, tuple)) else (at_seconds or 0))
                tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False); tmp.close()
                Path(tmp.name).write_bytes(base64.b64decode(_frame_b64(src, t)))
                src = Path(tmp.name)
                origin = f"frame at {t:.2f}s of {path}"
            else:
                origin = f"file {src.name}"
    except Exception as e:
        return f"error: could not load the image: {str(e)[:200]}"
    return locate_file(target, src, origin=origin, question=question, max_rounds=max_rounds)


def _locate_in_image(im, origin: str, target: str, question: str | None, max_rounds: int) -> str:
    _OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    W, H = im.size
    report = [f"image_locate: looking for {target!r} in {origin} ({W}x{H}px)"]
    calls = 0
    # ---- coarse-to-fine
    frontier = [((0, 0, W, H), 0)]   # (box in original coords, round)
    finals = []
    while frontier:
        box, rnd = frontier.pop(0)
        x0, y0, x1, y1 = box
        crop = im.crop(box)
        if rnd >= max_rounds or max(crop.size) <= _BIG_EDGE:
            finals.append(box)
            continue
        cols, rows = _grid_for(*crop.size)
        cells = _cells(crop.width, crop.height, cols, rows)
        sheet = _contact_sheet(crop, cells, cols, rows)
        sheet_path = _OUT_DIR / f"{stamp}_r{rnd + 1}_sheet.jpg"
        sheet.save(sheet_path, quality=85)
        q = (f"This is a numbered grid of {len(cells)} overlapping tiles cut from one larger image "
             f"({crop.width}x{crop.height}px; tiles numbered 1-{len(cells)} left-to-right, top-to-bottom, red labels). "
             f"Which tile numbers contain {target}? Reply with the tile numbers only, most likely first, "
             f"comma-separated. If it is in none of them, reply NONE.")
        ans = analyze(_b64_jpeg(sheet), q, context="A contact sheet of numbered image tiles."); calls += 1
        picks = _pick_cells(ans, len(cells))
        report.append(f"round {rnd + 1}: {cols}x{rows} grid over {crop.width}x{crop.height} -> vision picked {picks or 'NONE'} ({ans.strip()[:80]!r}); sheet: {sheet_path}")
        if not picks:
            continue
        for k in picks:
            cx0, cy0, cx1, cy1 = cells[k - 1]
            frontier.append(((x0 + cx0, y0 + cy0, x0 + cx1, y0 + cy1), rnd + 1))
    if not finals:
        return "\n".join(report) + "\nRESULT: the target was not found in any tile. Try a different description, another capture date/pano, or zoom=5 for a pano."
    detail_q = question or (f"Look for {target}. If present, describe it precisely: every piece of text verbatim "
                            f"(exact spelling and casing), colours, shapes, counts, and anything written on it. "
                            f"If it is not actually visible here, say NOT VISIBLE.")
    for i, box in enumerate(finals[:_MAX_PICKS * 2], 1):
        crop = im.crop(box)
        if max(crop.size) > _FINAL_MAX_EDGE:
            f = _FINAL_MAX_EDGE / max(crop.size)
            crop = crop.resize((int(crop.width * f), int(crop.height * f)), Image.LANCZOS)
        cp = _OUT_DIR / f"{stamp}_final{i}.png"
        crop.save(cp)
        ans = analyze(_b64_jpeg(crop, 92), detail_q, context=f"A full-resolution crop {box} of {origin}."); calls += 1
        report.append(f"final crop {i} at {box} (saved {cp}):\n{ans.strip()}")
    report.append(f"({calls} vision calls; crops saved under {_OUT_DIR} — use view_image with region= on the "
                  f"original for a different framing)")
    return "\n".join(report)


register(Tool(
    name="image_locate",
    description=(
        "FIND a small thing inside a big image and read it — coarse-to-fine with a vision model: the image is "
        "tiled into a numbered grid, the model picks the tile(s) holding the target, those are cropped at full "
        "resolution (tiled once more if still large), and the detailed question is answered on the final crop. "
        "Use this instead of cropping by guesswork for: a sign, a vehicle, a label or price on a Street View "
        "panorama; small text on a poster, manual page, map or 3D-model texture; one object in a large photo or "
        "video frame. Sources: path (image, or video with at_seconds) OR pano_id (a Google Street View panorama "
        "id from the Maps URL / network log; tiles are fetched and stitched — zoom 4 = 8192px wide, zoom 5 = 16384). "
        "Returns the vision answer plus the saved crop paths and their pixel boxes in the original."
    ),
    parameters={
        "type": "object",
        "properties": {
            "target": {"type": "string", "description": "What to find, described concretely (e.g. 'a white van with a Union Jack painted on the bonnet', 'the painted BBQ wall sign')."},
            "path": {"type": "string", "description": "Image or video file to search."},
            "pano_id": {"type": "string", "description": "Google Street View panorama id (instead of path)."},
            "zoom": {"type": "integer", "description": "Street View tile zoom for pano_id: 3 (4096px), 4 (8192px, default), 5 (16384px, for tiny text)."},
            "at_seconds": {"type": "number", "description": "For a video path: the frame time to search."},
            "question": {"type": "string", "description": "What to determine once the target is found (default: describe it and read all its text verbatim)."},
            "max_rounds": {"type": "integer", "description": "Grid rounds before the detailed look (default 2)."},
        },
        "required": ["target"],
    },
    handler=_image_locate,
    parallel_safe=True,
    # Its main input is a file on the USER'S machine. With a remote brain the
    # Mac ships the full-resolution pixels up and the coarse-to-fine analysis
    # runs here — see device_exec.execute_image_locate. (A pano_id needs no
    # Mac at all; the executor handles that case server-side.)
    runs_on="device",
    bridgeable=False,
))
