"""Local, precise on-screen text location via macOS's built-in Vision OCR.

The reason this exists: driving apps that expose nothing useful to the
accessibility tree (Zoom's meeting UI, some games, custom-drawn dialogs) forces
a vision fallback, and asking an LLM "where is the button?" returns APPROXIMATE
coordinates — it lands tens of pixels off. Apple's Vision framework
(VNRecognizeTextRequest) reads every piece of text on screen and returns each
one's EXACT bounding box, entirely on-device, in ~100ms with no model download.
So for a text-labelled control ("Start", "New Meeting", "Audio") we can click
the real box's centre instead of a guess.

macOS-only (needs pyobjc-framework-Vision + Quartz); callers degrade when it's
unavailable. Coordinates are returned already converted to SCREEN POINTS (the
unit CGEvent clicks use), Retina scale handled — a screenshot is captured at
physical pixels (e.g. 2940 wide) while the display is ~1470 points, so every box
is divided by that scale.
"""

from __future__ import annotations

import subprocess
import tempfile

try:
    import Quartz
    import Vision
    from Cocoa import NSURL

    _OCR_AVAILABLE = True
except Exception as _exc:  # pragma: no cover - non-macOS / missing framework
    _OCR_AVAILABLE = False
    _OCR_ERROR = str(_exc)


def available() -> bool:
    return _OCR_AVAILABLE


def _main_point_width() -> float:
    r = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
    return float(r.size.width) or 1.0


def ocr_screen(region: tuple[int, int, int, int] | None = None) -> tuple[list[dict], str | None]:
    """OCR the screen (or a region in SCREEN POINTS: x, y, w, h). Returns
    (boxes, error). Each box: {text, cx, cy, x, y, w, h, conf} in screen points,
    top-left origin, ordered top-to-bottom then left-to-right (reading order).
    A capture/OCR failure returns ([], "error: ...")."""
    if not _OCR_AVAILABLE:
        return [], f"error: on-device OCR unavailable ({_OCR_ERROR}). Needs macOS + pyobjc-framework-Vision."

    with tempfile.NamedTemporaryFile(suffix=".png", delete=True) as tmp:
        path = tmp.name
        cmd = ["screencapture", "-x", "-o"]
        if region is not None:
            x, y, w, h = region
            cmd += ["-R", f"{int(x)},{int(y)},{int(w)},{int(h)}"]
        cmd.append(path)
        try:
            subprocess.run(cmd, check=True, timeout=15, capture_output=True)
        except subprocess.CalledProcessError as exc:
            return [], f"error: screencapture failed ({exc}). Screen Recording permission may be missing."
        except Exception as exc:
            return [], f"error: screen capture failed: {exc}"

        url = NSURL.fileURLWithPath_(path)
        src = Quartz.CGImageSourceCreateWithURL(url, None)
        if src is None:
            return [], "error: could not read the screenshot for OCR."
        cg = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
        if cg is None:
            return [], "error: could not decode the screenshot for OCR."

    img_w = float(Quartz.CGImageGetWidth(cg))
    img_h = float(Quartz.CGImageGetHeight(cg))
    if img_w <= 0 or img_h <= 0:
        return [], "error: empty screenshot."

    # Retina: physical pixels -> screen points. For a region capture the image
    # width maps to the region's point width; for full screen, to the display.
    point_w = float(region[2]) if region is not None else _main_point_width()
    scale = (img_w / point_w) if point_w else 1.0
    off_x = float(region[0]) if region is not None else 0.0
    off_y = float(region[1]) if region is not None else 0.0

    boxes: list[dict] = []

    def _handler(request, error):
        results = request.results() or []
        for obs in results:
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            cand = cands[0]
            text = cand.string()
            if not text:
                continue
            bb = obs.boundingBox()  # normalized 0..1, origin BOTTOM-left
            px = bb.origin.x * img_w
            # convert to top-left pixel origin, then to screen points
            py = (1.0 - bb.origin.y - bb.size.height) * img_h
            pw = bb.size.width * img_w
            ph = bb.size.height * img_h
            x = off_x + px / scale
            y = off_y + py / scale
            w = pw / scale
            h = ph / scale
            boxes.append({
                "text": str(text),
                "x": int(x), "y": int(y), "w": int(w), "h": int(h),
                "cx": int(x + w / 2), "cy": int(y + h / 2),
                "conf": float(cand.confidence()),
            })

    req = Vision.VNRecognizeTextRequest.alloc().initWithCompletionHandler_(_handler)
    try:
        req.setRecognitionLevel_(1)  # 1 = accurate
        req.setUsesLanguageCorrection_(True)
    except Exception:
        pass
    h = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg, None)
    try:
        ok = h.performRequests_error_([req], None)
    except Exception as exc:
        return [], f"error: OCR failed: {exc}"
    if not ok:
        return [], "error: OCR request did not complete."

    # reading order: top-to-bottom, then left-to-right (bucket rows by ~y)
    boxes.sort(key=lambda b: (round(b["y"] / 12), b["x"]))
    return boxes, None
