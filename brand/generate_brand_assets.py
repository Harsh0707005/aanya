"""Regenerate EVERY aanya brand asset from the brand masters.

Masters (all in `brand/`):

  aanya-logo-dark.png   1254x1254 — THE canonical app icon. A near-black
                        squircle plate (rgb 8,8,6) carrying a solid orange disc
                        anchored on the LEFT with four cream organic strokes
                        flowing out to the right. No wordmark.
  aanya-logo-light.png  1254x1254 — the light-mode counterpart of the same
                        mark: identical geometry on a pure-white plate with
                        dark-brown (rgb 40,28,21) strokes. No wordmark.
  aanya-wordmark.png    the serif "aanya" wordmark. The new art carries no
                        wordmark, so it was alpha-cut ONCE from the previous
                        lockup master and recoloured to this mark's own dark
                        ink (rgb 40,28,21) so the lockup reads as one thing on
                        light backgrounds. It is a source asset now; nothing
                        downstream needs the old lockup image.

Everything else — the macOS app icon, the website favicons/OG card, the PWA
icons and the legacy client icons, the in-app inline SVG — is derived from
those masters, so a future logo change is: drop a new master pair in here, run
this script, commit.

How the mark is cut out, and why:
  * The plate silhouette comes from a FLOOD FILL inward from the image border
    through the flat near-white field (rgb 254,254,254). The field and the
    artwork's cream strokes are both near-white, so a colour key would eat the
    artwork; a flood fill can only ever reach the field OUTSIDE the squircle and
    leaves every enclosed pixel alone. A 2px ring inside that boundary gets a
    fractional alpha from the pixel's distance to the field, which keeps the
    squircle's antialiased edge soft.
  * The plate's own corner is Apple-squircle-like, NOT a circular arc, so its
    silhouette is never re-derived from a radius — the traced outline of the
    source plate is used verbatim (see PLATE_* facts below).
  * The artwork (disc + strokes) is separated by 50%-coverage thresholds: the
    midpoint between each element's colour and the plate it sits on. Those
    masks are then VECTORISED with vtracer and rendered from the curves at every
    size, so nothing is resampled from a bitmap.

Measured off the masters (do not re-eyeball these):

    field                 rgb(254,254,254) flat, grain ±2
    plate (dark master)   rgb(8,8,6)       #080806, std < 2
    orange disc           rgb(237,145,86)  #ed9156, std < 1.5
    strokes on dark       rgb(252,241,230) #fcf1e6  ("cream")
    strokes on light      rgb(40,28,21)    #281c15  ("ink")
    plate silhouette      x 118..1136, y 123..1119  (1019 x 997)
    disc (dark master)    centre (351.3, 623.8), r 66
    artwork bbox          x 286..1010, y 334..920  (725 x 587)
    artwork insets        L 168  R 126  T 211  B 199
    stroke weight         ~12px median on the 1019px plate

The mark is LEFT-ANCHORED: the disc sits at 23% of the plate width and is what
gives the composition its weight, so any centring maths uses the artwork's own
left inset (168px) rather than assuming a symmetric bbox. The artwork's bbox
centre is ~4% right of the plate centre; centring the bbox is therefore wrong
and is not done anywhere below.

Not imported at runtime — run manually from the repo root:

    python3 brand/generate_brand_assets.py

Requires: Pillow, numpy, vtracer, resvg-py
    pip3 install Pillow numpy vtracer resvg-py

(`vtracer` does the tracing, `resvg-py` rasterises the traced SVG with a real
vector renderer, so every PNG comes straight off the curve rather than being
resampled from a big bitmap.)
"""

from __future__ import annotations

import argparse
import io
import re
import struct
import sys
from collections import deque
from pathlib import Path

try:
    import numpy as np
    import resvg_py
    import vtracer
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except ImportError as exc:  # pragma: no cover - dev-time helper
    sys.exit(
        f"missing dependency: {exc.name}\n"
        "run: pip3 install Pillow numpy vtracer resvg-py"
    )

ROOT = Path(__file__).resolve().parent.parent
BRAND = ROOT / "brand"
MASTER_DARK = BRAND / "aanya-logo-dark.png"
MASTER_LIGHT = BRAND / "aanya-logo-light.png"
WORDMARK_SRC = BRAND / "aanya-wordmark.png"
GEN = BRAND / "generated"

# ---------------------------------------------------------------- brand facts
FIELD = 254.0            # the flat backdrop both masters were rendered on
FIELD_TOL = 8            # summed |rgb - field| still counted as backdrop

PLATE_RGB = (8, 8, 6)         # #080806 - the dark plate
ORANGE_RGB = (237, 145, 86)   # #ed9156 - the disc
INK_DARK_RGB = (252, 241, 230)  # #fcf1e6 - "cream": strokes on the dark plate
INK_LIGHT_RGB = (40, 28, 21)    # #281c15 - "ink":  strokes on the light plate

PLATE_HEX = "#080806"
ORANGE_HEX = "#ed9156"
CREAM_HEX = "#fcf1e6"
INK_HEX = "#281c15"

# The mark's own bbox inside the plate, used wherever the artwork is laid out
# on its own (the OG lockup). Left inset is NOT equal to the right one: the disc
# anchors the left edge, so the artwork is optically - not geometrically -
# centred. ART_LEFT_INSET is the one that matters for optical alignment.
ART_LEFT_INSET = 168 / 1019

# All geometry lives in one normalised SQUARE space, so the 1019x997 source
# plate (2.2% wider than tall) can be scaled into a square icon canvas without
# the mark drifting off-centre. The vertical squash this applies is 2.2% and
# invisible; it keeps the Apple grid maths exact.
CANVAS = 1024

# Apple's macOS icon grid: on a 1024 canvas the rounded-square artwork is
# 824x824, with transparent corners around it. The source plate already carries
# its own squircle, so the silhouette is scaled to this and never re-rounded.
APPLE_ARTWORK_FRACTION = 824 / 1024

# The 16px raster is a deliberately SEPARATE render, not a straight downscale.
# Measured: the strokes are ~12px thick on the 1019px plate, so at 16px each one
# lands at 12 * 16/1019 = 0.19px and the icon becomes an unreadable grey smear.
# So the smallest raster is rebuilt from the mark's own strokes - dilated to a
# weight that survives the downscale, then each 16px cell is lit only if the
# dilated stroke genuinely covers it. Every size >= 32 keeps the faithful vector
# render.
SMALL_SIZE = 16
SMALL_DILATE = 10         # MaxFilter radius applied to the stroke mask
SMALL_COVERAGE = 0.34     # fraction of a lit cell that must be stroke to light
MID_COVERAGE = 0.30       # same idea at 32, which needs a gentler push
# 32px gets the same treatment for the same reason: the new mark's stroke is
# 12/1019 = 0.0118 of the plate, HALF the previous mark's 11/465 = 0.0237, so
# 0.38px at 32 here is the same sub-pixel regime the previous pipeline improved
# at 16 (0.79px there). Measured on the faithful 32 render: mean stroke pixel
# (141,126,114) against a (8,8,6) plate - structured, but read as a grey smear
# at 1:1. 48px (0.57px stroke) is the first size that stays faithful.


# ------------------------------------------------------------------- morphology
def _shift_or(mask: np.ndarray, radius: int) -> np.ndarray:
    out = mask.copy()
    for _ in range(radius):
        nxt = out.copy()
        nxt[1:, :] |= out[:-1, :]
        nxt[:-1, :] |= out[1:, :]
        nxt[:, 1:] |= out[:, :-1]
        nxt[:, :-1] |= out[:, 1:]
        out = nxt
    return out


def _shift_and(mask: np.ndarray, radius: int) -> np.ndarray:
    out = mask.copy()
    for _ in range(radius):
        nxt = out.copy()
        nxt[1:, :] &= out[:-1, :]
        nxt[:-1, :] &= out[1:, :]
        nxt[:, 1:] &= out[:, :-1]
        nxt[:, :-1] &= out[:, 1:]
        out = nxt
    return out


_dilate = _shift_or
_erode = _shift_and


def flood_from_border(rgb: np.ndarray, tol: int = FIELD_TOL) -> np.ndarray:
    """Boolean mask of pixels reachable from the border through the flat field.

    Enclosed regions (the whole squircle, and the artwork inside it) are not
    reachable and so are never marked as background.
    """
    h, w, _ = rgb.shape
    passable = np.abs(rgb - FIELD).max(axis=2) <= tol
    visited = np.zeros((h, w), bool)
    queue: deque[tuple[int, int]] = deque()

    def seed(y: int, x: int) -> None:
        if passable[y, x] and not visited[y, x]:
            visited[y, x] = True
            queue.append((y, x))

    for x in range(w):
        seed(0, x)
        seed(h - 1, x)
    for y in range(h):
        seed(y, 0)
        seed(y, w - 1)

    while queue:
        y, x = queue.popleft()
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            ny, nx = y + dy, x + dx
            if 0 <= ny < h and 0 <= nx < w and passable[ny, nx] and not visited[ny, nx]:
                visited[ny, nx] = True
                queue.append((ny, nx))
    return visited


def _tight(arr: np.ndarray, alpha: np.ndarray) -> tuple[int, int, int, int]:
    ys, xs = np.where(alpha > 0)
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _resize_mask(mask: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """Resize a boolean mask into CANVAS space, keeping its edges smooth.

    Nearest-neighbour would stair-step the vectorised outline, so the mask goes
    through a float LANCZOS pass (it is a 2.2% squash plus a small upscale) and
    is only re-thresholded at 50% coverage afterwards.
    """
    im = Image.fromarray((mask * 255).astype(np.uint8), "L")
    return np.asarray(im.resize(size, Image.LANCZOS)).astype(float) / 255.0


# ------------------------------------------------------------------ the cutout
def load_masters() -> dict:
    """Plate silhouette + artwork, all normalised into CANVAS x CANVAS space."""
    src = Image.open(MASTER_DARK).convert("RGB")
    rgb = np.asarray(src).astype(float)
    outside = flood_from_border(rgb)
    inside = ~outside

    # Plate alpha: fully opaque inside, 0 outside, with a 2px antialiased band
    # at the boundary whose alpha tracks how far the pixel sits from the field.
    gap = np.abs(rgb - FIELD).max(axis=2)
    span = FIELD - min(PLATE_RGB)
    ring = inside & _dilate(outside, 2)
    alpha = np.where(
        inside & ~ring, 255.0,
        np.where(ring, np.clip(gap / span, 0.0, 1.0) * 255.0, 0.0),
    )

    x0, y0, x1, y1 = _tight(rgb, alpha)
    plate = Image.fromarray(rgb[y0:y1, x0:x1].astype(np.uint8), "RGB").convert("RGBA")
    plate.putalpha(Image.fromarray(alpha[y0:y1, x0:x1].astype(np.uint8), "L"))

    # Artwork: 50%-coverage thresholds = the midpoint between each element's
    # colour and the plate behind it. The rim of the plate is excluded (erode)
    # so the plate's own antialiased edge can never be mistaken for a stroke.
    core = _erode(inside, 3)
    disc = (
        ((rgb[..., 0] - rgb[..., 1]) > (ORANGE_RGB[0] - ORANGE_RGB[1]) / 2)
        & ((rgb[..., 0] - rgb[..., 2]) > (ORANGE_RGB[0] - ORANGE_RGB[2]) / 2)
        & core
    )
    stroke = (rgb.min(axis=2) > (INK_DARK_RGB[2] + PLATE_RGB[2]) / 2) & core & ~disc

    sil = (alpha / 255.0)[y0:y1, x0:x1]
    disc_c = disc[y0:y1, x0:x1].astype(np.uint8)
    stroke_c = stroke[y0:y1, x0:x1].astype(np.uint8)

    plate = plate.resize((CANVAS, CANVAS), Image.LANCZOS)
    sil_m = _resize_mask(sil > 0.5, (CANVAS, CANVAS)) > 0.5
    disc_m = _resize_mask(disc_c > 0, (CANVAS, CANVAS)) > 0.5
    stroke_m = _resize_mask(stroke_c > 0, (CANVAS, CANVAS)) > 0.5

    # A perfect disc: radius from area, centre from centroid. Tracing it would
    # only add nodes for a shape that is exactly a circle.
    ys, xs = np.where(disc_m)
    area = float(disc_m.sum())
    disc_geom = (float(xs.mean()), float(ys.mean()), float(np.sqrt(area / np.pi)))

    return {
        "plate": plate,
        "sil": sil_m,
        "disc": disc_m,
        "stroke": stroke_m,
        "disc_geom": disc_geom,
    }


# -------------------------------------------------------------------- tracing
def trace_mask(mask: np.ndarray, path: Path, *, speckle: int = 4,
               precision: int = 2, length: float = 2.0) -> str:
    """Vectorise a boolean mask; returns the <path> markup (no <svg> wrapper)."""
    tmp = GEN / "_trace_in.png"
    Image.fromarray(np.where(mask, 0, 255).astype(np.uint8), "L").save(tmp)
    vtracer.convert_image_to_svg_py(
        str(tmp), str(path), colormode="binary", mode="spline",
        filter_speckle=speckle, corner_threshold=60, length_threshold=length,
        path_precision=precision,
    )
    tmp.unlink()
    raw = path.read_text()
    body = raw[raw.index(">", raw.index("<svg")) + 1: raw.rindex("</svg>")].strip()
    path.unlink()
    return body.replace('fill="#000000"', "").replace('fill="#000"', "").strip()


def compose_svg(ms: dict, *, tile: bool, ink_hex: str, tight: bool = False,
                header: str = "", compact: bool = False) -> str:
    """The mark as an SVG: optional squircle silhouette + strokes + disc.

    `tile=False` drops the plate so the artwork can sit on any surface; the
    caller chooses the stroke ink (cream for dark UI, dark for light UI).
    `tight=True` crops the viewBox to the artwork's own bbox, which is the right
    box when the plate is not there to define it.
    """
    # `compact` is the same split the previous pipeline used between mark.svg
    # and mark-inline.svg: the inline string is injected into the DOM up to
    # three times, so it is traced with fewer nodes (13.5KB instead of 20.2KB,
    # and the simplification is invisible at the 28-60px sizes it is drawn at),
    # while every raster and standalone SVG keeps the full-fidelity trace.
    sp, pr, lt = (6, 1, 4.0) if compact else (4, 2, 2.0)
    stroke_body = trace_mask(ms["stroke"], GEN / "_strokes.svg", speckle=sp,
                             precision=pr, length=lt)
    sil_body = trace_mask(ms["sil"], GEN / "_sil.svg",
                          speckle=(60 if compact else 40), precision=pr,
                          length=(4.0 if compact else 3.0)) if tile else ""
    cx, cy, r = ms["disc_geom"]
    parts = []
    if tile:
        parts.append(f'<g fill="{PLATE_HEX}">{sil_body}</g>')
    parts.append(f'<g fill="{ink_hex}">{stroke_body}</g>')
    parts.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{ORANGE_HEX}"/>'
    )
    body = "".join(parts)

    if tight:
        m = _dilate(ms["stroke"], 0).copy()
        m |= _dilate(ms["disc"], 3)
        x0, y0, x1, y1 = _tight(ms["stroke"].astype(float), m.astype(float))
        vx, vy, vw, vh = x0, y0, x1 - x0, y1 - y0
        # The body is moved to the origin here, so the viewBox starts at 0 0.
        # (It used to keep vx vy too, which shifted the art twice and cut off
        # the dot and the start of the branches.)
        body = f'<g transform="translate({-vx} {-vy})">{body}</g>'
        vx, vy = 0, 0
    else:
        vx, vy, vw, vh = 0, 0, CANVAS, CANVAS

    root = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vx} {vy} {vw} {vh}" '
        f'width="{vw}" height="{vh}">'
    )
    return f"{header}{root}{body}</svg>\n"


SVG_HEADER = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<!-- aanya brand mark, traced from brand/aanya-logo-dark.png with VTracer.\n"
    "     Regenerate with: python3 brand/generate_brand_assets.py -->\n"
)


# ------------------------------------------------------------------- rendering
def render(svg: str, width: int, height: int) -> Image.Image:
    data = resvg_py.svg_to_bytes(svg_string=svg, width=width, height=height)
    return Image.open(io.BytesIO(data)).convert("RGBA")


def render_mark(svg: str, size: int, *, full_bleed: bool = False) -> Image.Image:
    """Rasterise the mark into an exactly `size` x `size` canvas.

    Full bleed fills the square with the plate colour first, so the squircle's
    transparent corners disappear. That is what maskable and apple-touch icons
    want, because the OS applies its own mask and composites any transparency
    onto black anyway.
    """
    art = render(svg, size, size)
    if not full_bleed:
        return art
    tile = Image.new("RGBA", (size, size), (*PLATE_RGB, 255))
    tile.alpha_composite(art)
    return tile


def apple_grid_icon(svg: str, size: int = 1024) -> Image.Image:
    """The macOS app icon: the mark on Apple's icon grid, not full bleed.

    The artwork occupies 824/1024 with the rest transparent padding, so the Dock
    (and Finder, and Spotlight) show this mark at the same optical size as every
    other app instead of an oversized full-bleed square.
    """
    art_w = round(size * APPLE_ARTWORK_FRACTION)
    art = render(svg, art_w, art_w)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.alpha_composite(art, ((size - art_w) // 2, (size - art_w) // 2))
    return canvas


def bold_small_mark(ms: dict, size: int = SMALL_SIZE, *,
                    dilate: int | None = None, coverage: float | None = None) -> Image.Image:
    """A bolder, simplified raster of the mark for the smallest icon size.

    Nothing is resampled from the artwork's own sub-pixel render - that is what
    turns to grey haze. The tile is the plate's own silhouette (so the squircle
    and its alpha edge are exact) painted flat in the plate colour, the orange
    disc is drawn from its circle geometry, and the strokes are re-drawn at
    dilated weight, thresholded per cell so every lit pixel is FULL cream.
    """
    flat = Image.new("RGBA", (size, size), (*PLATE_RGB, 255))
    flat.putalpha(ms["plate"].resize((size, size), Image.LANCZOS).getchannel("A"))
    cx, cy, r = ms["disc_geom"]
    disc_svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {CANVAS} {CANVAS}">'
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{ORANGE_HEX}"/></svg>'
    )
    flat.alpha_composite(render(disc_svg, size, size))

    d = SMALL_DILATE if dilate is None else dilate
    c = SMALL_COVERAGE if coverage is None else coverage
    strokes = Image.fromarray((ms["stroke"] * 255).astype(np.uint8), "L")
    if d:
        strokes = strokes.filter(ImageFilter.MaxFilter(2 * d + 1))
    cover = np.asarray(strokes.resize((size, size), Image.BOX)).astype(float) / 255.0

    out = np.asarray(flat).copy()
    out[cover > c] = [*INK_DARK_RGB, 255]
    return Image.fromarray(out, "RGBA")


def art_png(ms: dict, ink_rgb: tuple[int, int, int], *, scale: float = 1.0) -> Image.Image:
    """The plate-free artwork (disc + strokes) as a flat RGBA raster.

    Shipped as a generated asset so the transparent mark exists outside the
    SVG-only path (README/social/anywhere an <img> is easier than inline SVG).
    """
    h, w = ms["stroke"].shape
    out = np.zeros((h, w, 4), np.uint8)
    stroke_svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}">'
        f'<g fill="rgb{ink_rgb}">{trace_mask(ms["stroke"], GEN / "_art.svg", speckle=4)}</g>'
        f'<circle cx="{ms["disc_geom"][0]:.1f}" cy="{ms["disc_geom"][1]:.1f}" '
        f'r="{ms["disc_geom"][2]:.1f}" fill="{ORANGE_HEX}"/></svg>'
    )
    m = ms["stroke"] | _dilate(ms["disc"], 2)
    x0, y0, x1, y1 = _tight(ms["stroke"].astype(float), m.astype(float))
    art = render(stroke_svg, w, h).crop((x0, y0, x1, y1))
    out = np.asarray(art)
    im = Image.fromarray(out, "RGBA")
    if scale != 1.0:
        im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))),
                       Image.LANCZOS)
    return im


# ------------------------------------------------------------- icon file output
def save_png(img: Image.Image, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG", optimize=True)
    return path.stat().st_size


def save_ico(images: list[Image.Image], path: Path) -> int:
    """Write a multi-size ICO, one PNG-compressed frame per supplied image.

    Hand-rolled because Pillow's ICO writer cannot take a separately rendered
    image per size: its `append_images` path breaks out of the size loop on the
    first match but then falls back to `provided_im` - the LAST appended image -
    for every remaining size, so the 32/48 entries silently became rescaled
    copies of the 16. (Caught by checking the written frames, not the call.)
    We need exactly one image per size: the bold 16px render plus the faithful
    32/48 vector renders.
    """
    blobs: list[tuple[int, int, bytes]] = []
    for im in images:
        buf = io.BytesIO()
        im.convert("RGBA").save(buf, format="PNG", optimize=True)
        blobs.append((im.width, im.height, buf.getvalue()))

    header = struct.pack("<HHH", 0, 1, len(blobs))
    offset = len(header) + 16 * len(blobs)
    directory, data = b"", b""
    for w, h, blob in blobs:
        directory += struct.pack("<BBBBHHII", w % 256, h % 256, 0, 0, 1, 32,
                                 len(blob), offset)
        data += blob
        offset += len(blob)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + directory + data)
    return path.stat().st_size


# ------------------------------------------------------------------ wordmark
def load_wordmark() -> Image.Image:
    """The standalone serif wordmark, already alpha-cut and recoloured.

    It is no longer derived from a lockup (the new art has no wordmark), so this
    only re-asserts the ink - keeping the asset honest if someone edits it.
    """
    wm = Image.open(WORDMARK_SRC).convert("RGBA")
    a = np.asarray(wm).copy()
    a[..., 0], a[..., 1], a[..., 2] = INK_LIGHT_RGB
    return Image.fromarray(a, "RGBA")


# ---------------------------------------------------------------- OG share card
def _font(paths: list[str], size: int) -> ImageFont.FreeTypeFont:
    for p in paths:
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    return ImageFont.load_default(size)


SERIF = [
    "/System/Library/Fonts/Supplemental/Iowan Old Style.ttc",  # website --font-display
    "/System/Library/Fonts/Supplemental/Georgia.ttf",
    "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
]
SANS = [
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    words, lines, line = text.split(), [], ""
    for word in words:
        trial = f"{line} {word}".strip()
        if draw.textlength(trial, font=font) <= max_w or not line:
            line = trial
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def make_og(plate_svg: str, wordmark: Image.Image) -> Image.Image:
    """The 1200x630 social card, rebuilt around the new mark.

    The field stays the brand cream (the site's own light surface, --bg
    #f5f2ea, is the same family) so the near-black squircle reads at share-card
    scale; a white card would leave the white plate of the light art invisible
    and a dark card would swallow the dark one. The wordmark is laid out to the
    RIGHT of the mark rather than centred on the card.
    """
    W, H = 1200, 630
    card = Image.new("RGB", (W, H), CREAM_HEX)
    draw = ImageDraw.Draw(card)
    M = 76

    mark_w = 84
    wm_h = 36
    wm_w = round(wordmark.size[0] * wm_h / wordmark.size[1])
    art = render(plate_svg, mark_w, mark_w)
    card.paste(art, (M, 60), art)
    wm = wordmark.resize((wm_w, wm_h), Image.LANCZOS)
    card.paste(wm, (M + mark_w + 24, 60 + (mark_w - wm_h) // 2 + 3), wm)

    head = _font(SERIF, 66)
    for i, line in enumerate(_wrap(draw, "The assistant that actually runs things.", head, W - 2 * M)):
        draw.text((M, 232 + i * 78), line, font=head, fill=INK_HEX)

    sub = _font(SANS, 26)
    draw.text(
        (M, 430),
        "Inbox, calendar, computer, socials, servers. Done, and remembered.",
        font=sub,
        fill="#7a6a5c",
    )

    foot = _font(SANS, 25)
    draw.text((M, H - 84), "x.com/sheisaanya", font=foot, fill=ORANGE_HEX)
    draw.text((W - M - draw.textlength("doitaanya.com", font=foot), H - 84),
              "doitaanya.com", font=foot, fill="#9a8a7a")
    return card


# --------------------------------------------------------- desktop inline mark
ICONS_JS = ROOT / "desktop" / "renderer" / "icons.js"

MARK_DOC = """    /**
     * The brand mark: the app-icon tile (near-black squircle, cream organic
     * strokes flowing out of an orange disc anchored on the LEFT), drawn inline
     * from the same geometry as assets/icon-1024.png. Generated by
     * brand/generate_brand_assets.py - the geometry below is
     * brand/generated/mark-inline.svg, so after a logo change re-run that script
     * and paste the new markup back here.
     * `tile:false` drops the squircle and draws the artwork in currentColor for
     * use on an already-coloured surface: pass a dark colour for light UI and a
     * cream for dark UI (brand/generated/mark-on-light.svg and
     * mark-on-dark.svg are the two raster/vector polarities).
     */"""


def _js_svg(svg: str) -> str:
    """Turn a generated SVG file into a JS template literal body."""
    body = re.sub(r"^<\?xml[^>]*\?>\s*", "", svg.strip())
    body = re.sub(r"<!--.*?-->\s*", "", body, flags=re.S)
    if f'width="{CANVAS}" height="{CANVAS}"' in body:
        body = body.replace(f'width="{CANVAS}" height="{CANVAS}"',
                            'width="${size}" height="${size}"')
    return body.replace("<svg ", "<svg aria-hidden=\"true\" ")


def patch_icons_js(tile_svg: str, art_current_svg: str) -> None:
    """Rewrite Icons.mark's two template literals in place.

    Anchored on the entry's doc comment and on the `,` that closes it, so the
    rest of the file (every other icon) is untouched. Asserts it matched once.
    """
    txt = ICONS_JS.read_text()
    idx = txt.index("     * The brand mark:")
    start = txt.rindex("\n    /**", 0, idx) + 1
    end = txt.index("`,\n  };", idx) + 2
    new = (
        MARK_DOC
        + "\n    mark: (size = 28, tile = true) => tile\n      ? `"
        + _js_svg(tile_svg)
        + "`\n      : `"
        + _js_svg(art_current_svg)
        + "`,"
    )
    out = txt[:start] + new + txt[end:]
    assert out.count("     * The brand mark:") == 1
    ICONS_JS.write_text(out)


# ------------------------------------------------------------- verify sheet
LIGHT_BG = (245, 242, 234)
DARK_BG = (14, 13, 11)


def _pastemid(canvas: Image.Image, im: Image.Image, box: tuple[int, int, int, int]) -> None:
    x, y, w, h = box
    canvas.alpha_composite(im, (x + (w - im.width) // 2, y + (h - im.height) // 2))


def verify_sheet(plate_svg: str, art_dark_svg: str, art_light_svg: str,
                 small: Image.Image, mid: Image.Image) -> Image.Image:
    """A contact sheet: every icon size on BOTH backgrounds, 1:1 and magnified.

    This is the artefact the small-size decision is made from - the mark's
    strokes are sub-pixel at 16 AND 32, so they have to be looked at, not
    assumed. The magnified cells are nearest-neighbour so what is on screen is
    literally the shipped pixel grid, not a smoothed guess.
    """
    W, H = 1240, 1000
    sheet = Image.new("RGB", (W, H), LIGHT_BG)
    d = ImageDraw.Draw(sheet)
    lab = _font(SANS, 17)
    small_lab = _font(SANS, 13)

    natural = (512, 192, 180, 128, 48)

    for row, (bg, top, name) in enumerate(
            ((LIGHT_BG, 24, "on light"), (DARK_BG, 344, "on dark"))):
        d.rectangle([24, top, W - 24, top + 296], fill=bg)
        ink = (92, 86, 72) if row == 0 else (198, 192, 178)
        d.text((40, top + 10), f"{name} - 1:1 sizes, then 32px x8 and 16px x12",
               font=lab, fill=ink)
        x = 44
        for s in natural:
            im = render_mark(plate_svg, s)
            y = top + 60 + max(0, (140 - im.height) // 2)
            sheet.paste(im, (x, y), im)
            d.text((x, top + 216), f"{s}px", font=small_lab, fill=ink)
            x += max(im.width, 46) + 20
        for im, z, s in ((mid, 8, 32), (small, 12, 16)):
            up = im.resize((im.width * z, im.height * z), Image.NEAREST)
            sheet.paste(up, (x, top + 60), up)
            d.text((x, top + 216), f"{s}px x{z}", font=small_lab, fill=ink)
            x += up.width + 30

    # plate-free artwork, one polarity per background, and the app icon
    y = 664
    d.rectangle([24, y, W - 24, y + 300], fill=(232, 228, 218))
    d.text((40, y + 10), "plate-free artwork after a logo change (dark UI / light UI)",
           font=lab, fill=(92, 86, 72))
    a1 = render(art_dark_svg, 340, round(340 * _art_h(art_dark_svg) / _art_w(art_dark_svg)))
    a2 = render(art_light_svg, 340, round(340 * _art_h(art_light_svg) / _art_w(art_light_svg)))
    dp = Image.new("RGBA", (a1.width + 36, a1.height + 36), DARK_BG + (255,))
    dp.alpha_composite(a1, (18, 18))
    lp = Image.new("RGBA", (a2.width + 36, a2.height + 36), (255, 255, 255, 255))
    lp.alpha_composite(a2, (18, 18))
    sheet.paste(dp, (44, y + 46), dp)
    sheet.paste(lp, (44 + dp.width + 40, y + 46), lp)

    big = apple_grid_icon(plate_svg)
    sheet.paste(big.resize((200, 200), Image.LANCZOS), (860, y + 46),
                big.resize((200, 200), Image.LANCZOS))
    corner = big.crop((0, 0, 260, 260)).resize((130, 130), Image.NEAREST)
    sheet.paste(corner, (1080, y + 46))
    d.text((860, y + 252), "1024 app icon (Apple 824 grid)", font=small_lab, fill=(92, 86, 72))
    d.text((1080, y + 186), "its corner, x2", font=small_lab, fill=(92, 86, 72))
    return sheet


def _art_w(svg: str) -> int:
    return int(re.search(r'width="(\d+)"', svg).group(1))


def _art_h(svg: str) -> int:
    return int(re.search(r'height="(\d+)"', svg).group(1))


# ---------------------------------------------------------------------- main
def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=["desktop", "website", "web", "client"],
                        help="regenerate just one surface")
    args = parser.parse_args()
    want = (lambda surface: args.only in (None, surface))

    GEN.mkdir(parents=True, exist_ok=True)
    (GEN / "verify").mkdir(parents=True, exist_ok=True)

    ms = load_masters()
    cx, cy, r = ms["disc_geom"]
    print(f"plate {ms['plate'].size}   disc centre ({cx:.1f},{cy:.1f}) r {r:.1f}")

    plate_svg = compose_svg(ms, tile=True, ink_hex=CREAM_HEX, header=SVG_HEADER)
    art_dark_svg = compose_svg(ms, tile=False, ink_hex=CREAM_HEX, tight=True, header=SVG_HEADER)
    art_light_svg = compose_svg(ms, tile=False, ink_hex=INK_HEX, tight=True, header=SVG_HEADER)
    plate_inline = compose_svg(ms, tile=True, ink_hex=CREAM_HEX, header=SVG_HEADER, compact=True)
    art_inline = compose_svg(ms, tile=False, ink_hex="currentColor", tight=True, compact=True)

    ms["plate"].save(GEN / "mark.png")
    (GEN / "mark.svg").write_text(plate_svg)
    (GEN / "mark-inline.svg").write_text(plate_inline)
    (GEN / "mark-inline-art.svg").write_text(art_inline)
    (GEN / "mark-on-dark.svg").write_text(art_dark_svg)
    (GEN / "mark-on-light.svg").write_text(art_light_svg)
    art_png(ms, INK_DARK_RGB).save(GEN / "mark-on-dark.png")
    art_png(ms, INK_LIGHT_RGB).save(GEN / "mark-on-light.png")

    small = bold_small_mark(ms)
    small.save(GEN / "mark-16-bold.png")
    mid = bold_small_mark(ms, 32, dilate=6, coverage=MID_COVERAGE)
    mid.save(GEN / "mark-32-bold.png")
    wordmark = load_wordmark()
    wordmark.save(GEN / "wordmark.png")
    card = make_og(plate_svg, wordmark)
    card.save(GEN / "og-card.png")

    written: list[tuple[str, int]] = []

    def png(img: Image.Image, rel: str) -> None:
        written.append((rel, save_png(img, ROOT / rel)))

    def write_ico(rel: str) -> None:
        path = ROOT / rel
        save_ico([small, mid, render_mark(plate_svg, 48)], path)
        written.append((rel, path.stat().st_size))

    if want("desktop"):
        # desktop/assets/icon-1024.png is BOTH electron-builder's build icon
        # (desktop/package.json) and main.js's ICON_PATH / app.dock.setIcon.
        png(apple_grid_icon(plate_svg), "desktop/assets/icon-1024.png")

    if want("website"):
        # doitaanya.com - favicons stay transparent (they sit on browser
        # chrome, and the dark plate reads on light AND dark chrome),
        # apple-touch-icon is full bleed because iOS composites transparency
        # onto black, and favicon.svg is the traced plate vector.
        png(mid, "website/public/favicon-32.png")
        png(render_mark(plate_svg, 180, full_bleed=True), "website/public/apple-touch-icon.png")
        write_ico("website/public/favicon.ico")
        (ROOT / "website/public/favicon.svg").write_text(plate_svg)
        written.append(("website/public/favicon.svg",
                        (ROOT / "website/public/favicon.svg").stat().st_size))
        png(card, "website/public/og.png")

    if want("web"):
        for size in (180, 192, 512):
            png(render_mark(plate_svg, size), f"web/public/icons/icon-{size}.png")
        png(small, "web/public/icons/icon-16.png")
        png(mid, "web/public/icons/icon-32.png")
        png(render_mark(plate_svg, 512, full_bleed=True), "web/public/icons/maskable-512.png")
        write_ico("web/src/app/favicon.ico")

    if want("client"):
        for size in (180, 192, 512):
            png(render_mark(plate_svg, size), f"client/icons/icon-{size}.png")
        png(small, "client/icons/icon-16.png")
        png(mid, "client/icons/icon-32.png")
        png(render_mark(plate_svg, 512, full_bleed=True), "client/icons/maskable-512.png")

    sheet = verify_sheet(plate_svg, art_dark_svg, art_light_svg, small, mid)
    sheet.save(GEN / "verify" / "sheet.png")

    if args.only is None:
        patch_icons_js(plate_inline, art_inline)
        written.append(("desktop/renderer/icons.js", ICONS_JS.stat().st_size))

    width = max(len(r) for r, _ in written)
    print(f"masters: {MASTER_DARK.name} + {MASTER_LIGHT.name}, plate {ms['plate'].size}")
    for rel, size in sorted(written):
        print(f"  {rel:<{width}}  {size:>8,} B")
    print("generated/: " + ", ".join(sorted(p.name for p in GEN.iterdir() if p.is_file())))


if __name__ == "__main__":
    main()
