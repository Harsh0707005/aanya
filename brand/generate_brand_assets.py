"""Regenerate EVERY aanya brand asset from the one master logo image.

The master is `brand/aanya-logo-master.png` — the ChatGPT-generated lockup Harsh
picked (a dark-brown rounded square with cream line-art roots and an orange
dot, with an "aanya" lowercase serif wordmark underneath, all on a flat cream
field). Everything else — the macOS app icon, the website favicons/OG card, the
PWA icons and the legacy client icons — is derived from it, so a future logo
change is: drop a new master in here, run this script, commit.

Why the background is removed by FLOOD FILL and not by colour keying: the
line-art inside the mark is near-white (rgb 252,247,242) and the surrounding
cream is rgb(252,247,240) — a colour key would eat the artwork along with the
background. So we flood-fill inward from the image border, which can only ever
reach the background *outside* the rounded square, and leave every enclosed
pixel (including the white strokes) opaque.

The mark is only 465px wide, so a 1024 icon is a ~2.2x upscale and would look
soft as a raster. It is flat art, so it is VECTORISED with vtracer and rendered
crisp from the vector at every size (see `generated/mark.svg`).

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
MASTER = BRAND / "aanya-logo-master.png"
GEN = BRAND / "generated"

# ---------------------------------------------------------------- source facts
# Measured off the master (1254x1254). Do not re-eyeball these.
CREAM = np.array([252.0, 247.0, 240.0])
MARK_REGION = (378, 266, 878, 766)      # crop window around the icon mark
WORDMARK_REGION = (290, 827, 980, 1031)  # crop window around the wordmark
BG_TOLERANCE = 45  # summed |rgb - cream| still counted as background
# The master has faint grain (~3/255) in the cream field; anything within this
# of cream is treated as fully transparent so the wordmark's alpha is clean.
GRAIN_FLOOR = 12

# Brand colours sampled from the master (median of each region).
BROWN = "#342218"   # the rounded-square tile and the wordmark
ORANGE = "#e69055"  # the dot
CREAM_HEX = "#fcf7f0"
BROWN_RGB = (0x34, 0x22, 0x18)
ORANGE_RGB = (0xE6, 0x90, 0x55)
CREAM_RGB = (0xFC, 0xF7, 0xF0)

# The 16px icon is deliberately a SEPARATE render, not a straight downscale.
# Verified: the mark's strokes are ~11px thick on the 465px canvas, so at 16px
# each one lands at ~0.4px and the icon becomes an unreadable grey smear. So
# the smallest raster is rebuilt from the mark's own strokes — dilated to a
# weight that survives the downscale, then each 16px cell is lit only if the
# dilated stroke genuinely covers it. Every size >= 32 keeps the faithful
# vector render. Nothing is dropped from the icon set; only 16 is simplified.
SMALL_SIZE = 16
SMALL_DILATE = 6          # MaxFilter radius applied to the stroke mask
SMALL_COVERAGE = 0.30     # fraction of a 16px cell that must be stroke to light

# Apple's macOS icon grid: on a 1024 canvas the rounded-square artwork is
# 824x824 (with its own ~22.4% corner radius). Full bleed looks oversized in
# the Dock, so the mark is inset to this fraction.
APPLE_ARTWORK_FRACTION = 824 / 1024

# The mark's own corner radius is ~22.6% of its edge, i.e. already essentially
# Apple's radius, so the traced artwork needs no corner reprofiling.
MARK_CORNER_RATIO = 105 / 465


# ------------------------------------------------------------------ the cutout
def flood_from_border(rgb: np.ndarray, tolerance: int = BG_TOLERANCE) -> np.ndarray:
    """Boolean mask of pixels reachable from the image border through cream.

    Enclosed regions (the inside of the rounded square, the letter counters,
    the white line-art) are NOT reachable and so are never marked background.
    """
    h, w, _ = rgb.shape
    passable = np.abs(rgb - CREAM).sum(axis=2) < tolerance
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


def _dilate(mask: np.ndarray, radius: int) -> np.ndarray:
    out = mask.copy()
    for _ in range(radius):
        nxt = out.copy()
        nxt[1:, :] |= out[:-1, :]
        nxt[:-1, :] |= out[1:, :]
        nxt[:, 1:] |= out[:, :-1]
        nxt[:, :-1] |= out[:, 1:]
        out = nxt
    return out


def _tight_crop(img: Image.Image, alpha: np.ndarray) -> Image.Image:
    ys, xs = np.where(alpha > 0)
    return img.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))


def cutout_mark() -> Image.Image:
    """The icon mark with a transparent background, corners included.

    Flood fill decides what is background; a 2px ring around that boundary gets
    a fractional alpha derived from how far each pixel sits from cream, which
    keeps the antialiased outer edge of the rounded square soft instead of
    stair-stepped.
    """
    src = Image.open(MASTER).convert("RGB")
    crop = np.asarray(src.crop(MARK_REGION)).astype(float)
    background = flood_from_border(crop)
    keep = ~background
    ring = keep & _dilate(background, 2)

    distance = np.abs(crop - CREAM).max(axis=2)
    peak = distance[keep & ~ring].max()
    alpha = np.where(keep & ~ring, 255.0, np.clip(distance / peak, 0.0, 1.0) * 255.0)
    alpha = np.where(keep, alpha, 0.0)

    mark = Image.fromarray(crop.astype(np.uint8), "RGB").convert("RGBA")
    mark.putalpha(Image.fromarray(alpha.astype(np.uint8), "L"))
    return _tight_crop(mark, alpha)


def cutout_wordmark() -> Image.Image:
    """The "aanya" wordmark with a transparent background.

    The wordmark is dark strokes on cream, so here a colour key is the right
    tool — it is the only way to punch out the letter counters (the bowls of the
    two a's), which a border flood fill cannot reach. The mark uses the flood
    fill route above because its line-art is cream-coloured.
    """
    src = Image.open(MASTER).convert("RGB")
    crop = np.asarray(src.crop(WORDMARK_REGION)).astype(float)
    distance = np.abs(crop - CREAM).max(axis=2)
    peak = distance.max()
    alpha = np.clip((distance - GRAIN_FLOOR) / (peak - GRAIN_FLOOR), 0.0, 1.0) * 255.0
    word = Image.fromarray(crop.astype(np.uint8), "RGB").convert("RGBA")
    word.putalpha(Image.fromarray(alpha.astype(np.uint8), "L"))
    return _tight_crop(word, alpha)


def trace(mark: Image.Image, path: Path, *, precision: int = 3) -> str:
    """Vectorise the mark and write a tight-viewBox SVG. Returns the markup."""
    png = GEN / "_mark_for_trace.png"
    mark.save(png)
    vtracer.convert_image_to_svg_py(
        str(png),
        str(path),
        colormode="color",
        hierarchical="stacked",
        mode="spline",
        filter_speckle=3,
        color_precision=6,
        layer_difference=24,
        corner_threshold=60,
        length_threshold=3.0,
        max_iterations=10,
        splice_threshold=45,
        path_precision=precision,
    )
    png.unlink()

    svg = path.read_text()
    w, h = mark.size
    # vtracer writes a w x h root with no viewBox. We want a SQUARE viewBox, so
    # the traced art drops into any square icon canvas without the 465x466
    # aspect leaking out as an off-by-one pixel (which would make a "512" icon
    # 511x512 and mismatch the sizes the manifests declare).
    side = max(w, h)
    dx, dy = (side - w) / 2, (side - h) / 2
    # NB: the file opens with an XML declaration, so split on the <svg> tag
    # itself rather than on the first ">".
    _, _, after_root = svg.partition("<svg")
    _, _, body = after_root.partition(">")
    body = body[: body.rindex("</svg>")].strip()
    root = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {side} {side}" width="{side}" height="{side}">'
    )
    shift = f'<g transform="translate({dx:g} {dy:g})">' if (dx or dy) else ""
    close = "</g>" if shift else ""
    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!-- aanya brand mark, traced from brand/aanya-logo-master.png with VTracer.\n"
        "     Regenerate with: python3 brand/generate_brand_assets.py -->\n"
        f"{root}{shift}{body}{close}</svg>\n"
    )
    path.write_text(svg)
    return svg


# ------------------------------------------------------------------- rendering
def render(svg: str, width: int, height: int) -> Image.Image:
    data = resvg_py.svg_to_bytes(svg_string=svg, width=width, height=height)
    return Image.open(io.BytesIO(data)).convert("RGBA")


def render_mark(svg: str, size: int, *, full_bleed: bool = False) -> Image.Image:
    """Rasterise the mark into an exactly `size` x `size` canvas.

    A square canvas matters: the mark is 465x466, so rendering to a rectangle
    would emit e.g. a 512x514 "512" icon and break the sizes declared in the
    manifests. resvg letterboxes the 1-px-taller viewBox inside the square and
    centres it, which is invisible at any size.

    Full bleed fills the whole square with the tile colour first (so the
    rounded corners of the artwork are covered) and draws the artwork on top at
    1:1 — that is what maskable / apple-touch icons want, because the OS applies
    its own mask and shows black behind any transparency.
    """
    art = render(svg, size, size)
    if not full_bleed:
        return art
    tile = Image.new("RGBA", (size, size), BROWN)
    tile.alpha_composite(art)
    return tile


def apple_grid_icon(svg: str, size: int = 1024) -> Image.Image:
    """The macOS app icon: the mark on Apple's icon grid, not full bleed.

    The artwork occupies 824/1024 with the rest as transparent padding, so the
    Dock (and Finder, and Spotlight) show it at the same optical size as every
    other app instead of an oversized full-bleed square.
    """
    art_w = round(size * APPLE_ARTWORK_FRACTION)
    art = render(svg, art_w, art_w)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.alpha_composite(art, ((size - art_w) // 2, (size - art_w) // 2))
    return canvas


def bold_small_mark(mark: Image.Image, size: int = SMALL_SIZE) -> Image.Image:
    """A bolder, simplified raster of the mark for the smallest icon sizes.

    The tile and orange dot underneath are the mark's own pixels with the cream
    line-art flattened to the tile colour, so the squircle edge and the dot stay
    exactly where the real logo puts them. The strokes are then re-drawn at
    dilated weight, thresholded per cell — crisp at 16px instead of grey mush.
    """
    a = np.asarray(mark.convert("RGBA"))
    rgb = a[..., :3].astype(int)
    inside = a[..., 3] > 200
    art = (rgb.min(axis=2) > 185) & inside          # the cream strokes only

    flat = a.copy()
    flat[art] = [*BROWN_RGB, 255]
    base = Image.fromarray(flat, "RGBA").resize((size, size), Image.LANCZOS)

    stroke = Image.fromarray((art * 255).astype(np.uint8), "L")
    if SMALL_DILATE:
        stroke = stroke.filter(ImageFilter.MaxFilter(2 * SMALL_DILATE + 1))
    cover = np.asarray(stroke.resize((size, size), Image.BOX)).astype(float) / 255.0
    out = np.asarray(base).copy()
    out[cover > SMALL_COVERAGE] = [*CREAM_RGB, 255]
    return Image.fromarray(out, "RGBA")


def inline_mark_svg(mark: Image.Image) -> str:
    """The flat, compact mark SVG inlined into the desktop UI (Icons.mark).

    The full traced mark.svg is ~22KB of VTracer shading layers — wrong for an
    icon string that gets injected into the DOM. This re-traces ONLY the cream
    strokes as a single-colour mask, then re-composes the flat mark from three
    simple shapes: the rounded tile, those stroke paths, and the orange dot.
    Same geometry, ~4KB, no shading noise.
    """
    a = np.asarray(mark.convert("RGBA"))
    rgb = a[..., :3].astype(int)
    inside = a[..., 3] > 200
    art = (rgb.min(axis=2) > 185) & inside
    orange = (rgb[..., 0] > 150) & ((rgb[..., 0] - rgb[..., 1]) > 25) & inside

    mask = GEN / "_strokes_for_trace.png"
    Image.fromarray(np.where(art, 0, 255).astype(np.uint8), "L").save(mask)
    traced = GEN / "_strokes.svg"
    vtracer.convert_image_to_svg_py(
        str(mask), str(traced), colormode="binary", mode="spline",
        filter_speckle=4, corner_threshold=60, length_threshold=3.0,
        path_precision=2,
    )
    mask.unlink()
    raw = traced.read_text()
    traced.unlink()
    body = raw[raw.index(">", raw.index("<svg")) + 1: raw.rindex("</svg>")].strip()
    body = body.replace('fill="#000000"', "")      # group fill comes from the <g>

    w, h = mark.size
    ys, xs = np.where(orange)
    dot = (xs.mean(), ys.mean(), max(xs.max() - xs.min(), ys.max() - ys.min()) / 2)
    radius = MARK_CORNER_RATIO * w
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}">'
        f'<rect x="0" y="0" width="{w}" height="{h}" rx="{radius:.0f}" fill="{BROWN}"/>'
        f'<g fill="{CREAM_HEX}">{body}</g>'
        f'<circle cx="{dot[0]:.0f}" cy="{dot[1]:.0f}" r="{dot[2]:.0f}" fill="{ORANGE}"/>'
        "</svg>"
    )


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


def make_og(mark: Image.Image, wordmark: Image.Image, svg: str) -> Image.Image:
    """The 1200x630 social card, rebuilt around the new lockup.

    The old card was near-black with an amber compass mark; the new mark is dark
    brown, so on near-black it would disappear. Cream is the master's own field
    (and the site's light default), so the card is cream.
    """
    W, H = 1200, 630
    card = Image.new("RGB", (W, H), CREAM_HEX)
    draw = ImageDraw.Draw(card)
    M = 76

    # lockup: mark + wordmark, original proportion between the two preserved
    mark_w = 72
    wm_h = 34
    wm_w = round(wordmark.size[0] * wm_h / wordmark.size[1])
    art = render(svg, mark_w, mark_w)
    card.paste(art, (M, 66), art)
    wm = wordmark.resize((wm_w, wm_h), Image.LANCZOS)
    card.paste(wm, (M + mark_w + 24, 66 + (art.size[1] - wm_h) // 2 + 2), wm)

    head = _font(SERIF, 66)
    for i, line in enumerate(_wrap(draw, "The assistant that actually runs things.", head, W - 2 * M)):
        draw.text((M, 232 + i * 78), line, font=head, fill=BROWN)

    sub = _font(SANS, 26)
    draw.text(
        (M, 430),
        "Inbox, calendar, computer, socials, servers. Done, and remembered.",
        font=sub,
        fill="#7a6a5c",
    )

    foot = _font(SANS, 25)
    draw.text((M, H - 84), "x.com/sheisaanya", font=foot, fill=ORANGE)
    draw.text((W - M - draw.textlength("doitaanya.com", font=foot), H - 84),
              "doitaanya.com", font=foot, fill="#9a8a7a")
    return card


# ---------------------------------------------------------------------- ICO
def save_ico(images: list[Image.Image], path: Path) -> int:
    """Write a multi-size ICO, one PNG-compressed frame per supplied image.

    Hand-rolled because Pillow's ICO writer cannot take a separately rendered
    image per size: its `append_images` path breaks out of the size loop on the
    first match but then falls back to `provided_im` — the LAST appended image —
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


def save_png(img: Image.Image, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG", optimize=True)
    return path.stat().st_size


# ---------------------------------------------------------------------- main
def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=["desktop", "website", "web", "client"],
                        help="regenerate just one surface")
    args = parser.parse_args()

    GEN.mkdir(parents=True, exist_ok=True)
    mark = cutout_mark()
    mark.save(GEN / "mark.png")
    wordmark = cutout_wordmark()
    wordmark.save(GEN / "wordmark.png")
    print(f"mark {mark.size}  wordmark {wordmark.size}")
    svg = trace(mark, GEN / "mark.svg")
    small = bold_small_mark(mark)
    small.save(GEN / "mark-16-bold.png")
    (GEN / "mark-inline.svg").write_text(inline_mark_svg(mark))
    card = make_og(mark, wordmark, svg)
    card.save(GEN / "og-card.png")

    written: list[tuple[str, int]] = []

    def png(img: Image.Image, rel: str) -> None:
        written.append((rel, save_png(img, ROOT / rel)))

    want = lambda surface: args.only in (None, surface)  # noqa: E731

    if want("desktop"):
        # desktop/assets/icon-1024.png is BOTH electron-builder's build icon
        # (desktop/package.json) and main.js's ICON_PATH / app.dock.setIcon.
        png(apple_grid_icon(svg), "desktop/assets/icon-1024.png")

    if want("website"):
        # doitaanya.com — favicons stay transparent (they sit on browser chrome),
        # apple-touch-icon is full bleed because iOS composites transparency onto
        # black, and favicon.svg is the traced vector.
        png(render_mark(svg, 32), "website/public/favicon-32.png")
        png(render_mark(svg, 180, full_bleed=True), "website/public/apple-touch-icon.png")
        save_ico([small, render_mark(svg, 32), render_mark(svg, 48)],
                 ROOT / "website/public/favicon.ico")
        written.append(("website/public/favicon.ico", (ROOT / "website/public/favicon.ico").stat().st_size))
        (ROOT / "website/public/favicon.svg").write_text(svg)
        written.append(("website/public/favicon.svg", (ROOT / "website/public/favicon.svg").stat().st_size))
        png(card, "website/public/og.png")

    if want("web"):
        for size in (32, 180, 192, 512):
            png(render_mark(svg, size), f"web/public/icons/icon-{size}.png")
        png(small, "web/public/icons/icon-16.png")
        png(render_mark(svg, 512, full_bleed=True), "web/public/icons/maskable-512.png")
        save_ico([small, render_mark(svg, 32), render_mark(svg, 48)],
                 ROOT / "web/src/app/favicon.ico")
        written.append(("web/src/app/favicon.ico", (ROOT / "web/src/app/favicon.ico").stat().st_size))

    if want("client"):
        for size in (32, 180, 192, 512):
            png(render_mark(svg, size), f"client/icons/icon-{size}.png")
        png(small, "client/icons/icon-16.png")
        png(render_mark(svg, 512, full_bleed=True), "client/icons/maskable-512.png")

    width = max(len(r) for r, _ in written)
    print(f"master: {MASTER.relative_to(ROOT)} ({Image.open(MASTER).size[0]}px) -> traced mark.svg {len(svg)}B")
    for rel, size in sorted(written):
        print(f"  {rel:<{width}}  {size:>8,} B")


if __name__ == "__main__":
    main()
