"""image_locate: coarse-to-fine search over a big image with a faked vision model."""

from __future__ import annotations

import io
import re

import pytest
from PIL import Image, ImageDraw

from orchestrator.tools import image_locate as il
from orchestrator.tools import registry


def _big_image(path, w=4000, h=2000, mark=(3300, 1500)):
    """Grey image with one small red square at `mark` (bottom-right region)."""
    im = Image.new("RGB", (w, h), (120, 120, 120))
    d = ImageDraw.Draw(im)
    x, y = mark
    d.rectangle((x, y, x + 40, y + 40), fill=(255, 0, 0))
    im.save(path)
    return im


def _fake_vision(monkeypatch, decide):
    """decide(question, image) -> answer; the image is decoded so a fake can inspect it."""
    calls = []

    def analyze(b64, question, context=None):
        import base64
        im = Image.open(io.BytesIO(base64.b64decode(b64)))
        calls.append({"q": question, "size": im.size})
        return decide(question, im)
    monkeypatch.setattr(il, "analyze", analyze)
    return calls


def _red_pos(im):
    """(x, y) of the first pure-red pixel (the mark is (255,0,0); grid labels are (200,20,20))."""
    small = im.convert("RGB")
    px = small.load()
    for y in range(0, small.height, 2):
        for x in range(0, small.width, 2):
            r, g, b = px[x, y]
            if r > 235 and g < 40 and b < 40:
                return x, y
    return None


def test_finds_the_marked_cell_and_reads_the_final_crop(tmp_path, monkeypatch):
    p = tmp_path / "pano.jpg"; _big_image(p)

    def decide(q, im):
        if "numbered grid" in q:
            dims = re.search(r"\((\d+)x(\d+)px", q)
            cols, rows = il._grid_for(int(dims.group(1)), int(dims.group(2)))
            pos = _red_pos(im)
            if pos is None:
                return "NONE"
            pad = 8
            tw = (im.width - pad) // cols - pad
            th = (im.height - pad) // rows - pad
            c = min(cols - 1, (pos[0] - pad) // (tw + pad)); r = min(rows - 1, (pos[1] - pad) // (th + pad))
            return str(r * cols + c + 1)
        return "RED SQUARE FOUND" if _red_pos(im) else "NOT VISIBLE"
    calls = _fake_vision(monkeypatch, decide)
    out = il._image_locate("a small red square", path=str(p))
    assert "RED SQUARE FOUND" in out, out
    assert "vision picked [" in out
    assert 2 <= len(calls) <= 6
    m = re.search(r"final crop 1 at \((\d+), (\d+), (\d+), (\d+)\)", out)
    x0, y0, x1, y1 = map(int, m.groups())
    assert x0 <= 3300 <= x1 and y0 <= 1500 <= y1   # the crop really contains the mark


def test_none_from_vision_is_reported_honestly(tmp_path, monkeypatch):
    p = tmp_path / "pano.jpg"; _big_image(p)
    calls = _fake_vision(monkeypatch, lambda q, im: "NONE")
    out = il._image_locate("a purple elephant", path=str(p))
    assert "not found in any tile" in out and len(calls) == 1


def test_small_image_skips_the_grid(tmp_path, monkeypatch):
    p = tmp_path / "small.png"; _big_image(p, w=800, h=600, mark=(600, 400))
    calls = _fake_vision(monkeypatch, lambda q, im: "seen")
    out = il._image_locate("red square", path=str(p))
    assert "final crop 1" in out and len(calls) == 1   # straight to the detailed look


def test_pick_parsing():
    assert il._pick_cells("Tiles 7, 3 and 12", 18) == [7, 3]
    assert il._pick_cells("NONE", 18) == []
    assert il._pick_cells("99", 18) == []
    assert il._pick_cells("The target is in tile 5.", 18) == [5]


def test_pano_tiles_are_fetched_and_stitched(tmp_path, monkeypatch):
    monkeypatch.setattr(il, "_PANO_DIR", tmp_path)
    tile = Image.new("RGB", (64, 64), (0, 0, 200)); buf = io.BytesIO(); tile.save(buf, "JPEG")
    seen = []

    class _Resp:
        def __init__(self): self._d = buf.getvalue()
        def read(self): return self._d
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def urlopen(req, timeout=30):
        seen.append(req.full_url); return _Resp()
    monkeypatch.setattr(il.urllib.request, "urlopen", urlopen)
    out = il._fetch_pano("abcDEF123", zoom=2)
    im = Image.open(out)
    assert im.size == (4 * 64, 2 * 64) and len(seen) == 8
    assert all("panoid=abcDEF123" in u and "zoom=2" in u for u in seen)
    # cached: second call fetches nothing
    il._fetch_pano("abcDEF123", zoom=2); assert len(seen) == 8


def test_errors_and_registration():
    assert il._image_locate("").startswith("error: target")
    assert il._image_locate("x").startswith("error: give either path")
    assert il._image_locate("x", path="/nope.png").startswith("error: no such file")
    assert "image_locate" in registry.registered_names()
    schema = [s for s in registry.all_schemas() if s["name"] == "image_locate"][0]
    assert schema["parameters"]["required"] == ["target"]
