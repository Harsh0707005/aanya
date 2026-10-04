"""Device-side screen probe for the context card (stage 1).

The desktop collector (``desktop/lib/screen-context.js``) spawns::

    python -m orchestrator.screen_probe

and speaks line-delimited JSON on stdin/stdout: one request line in, one
JSON line out, and the process stays up for the next line. Exit code is
always 0; a failure this module can describe is ``{"error": "..."}`` on
stdout (same contract as ``local_tool_exec``).

A caller that writes exactly one request line and closes stdin still gets
exactly one response, then this process exits (the original one-shot
contract). EOF, a dead parent, an idle gap, or the absolute lifetime cap
also exit, so a reused child cannot outlive the app or sit forever.

Ops:

    {"op":"displays"}
    {"op":"cursor"}
    {"op":"windows"}
    {"op":"ax","pid":N,"depth":D}
    {"op":"ocr","region":{"x","y","w","h"}}
    {"op":"ocr_png","path":"/path/to.png"}
    {"op":"selftest"}
    {"op":"batch","ops":[<op>, <op>, ...]}
    {"op":"trail_begin"}
    {"op":"trail_wake","t0":<ms>}
    {"op":"trail_end"}
    {"op":"trail_status"}
    {"op":"burn","png_b64":"...","bounds":{x,y,w,h},"width_px":N,"height_px":N}

The live contrail rides the existing ``cursor`` op while a trail is armed.
No second per-sample op. Sampling runs from ``trail_begin`` to ``trail_end``,
but the overlay window is created at ``trail_wake`` and torn down at
``trail_end`` — nothing is drawn before the wake, and nothing is left on
screen after listening ends. ``AANYA_SCREEN_TRAIL=0`` makes begin/draw/burn
no-ops.

``batch`` returns ``{"results":[...]}`` in the same order. Each element is
exactly what that op would have returned alone, including its own
``{"error": ...}``. One failing op does not fail the batch.

Coordinates are global screen points, top-left origin, the same space
``screencapture -R`` and ``ocr_screen(region)`` use. ``screencapture -R``
takes POINTS and writes a PNG at the display's backing scale (2 on this
Mac's Retina panel). Full-screen ``ocr_screen(None)`` is NOT used here:
that path divides pixel width by the main display's point width only, so
it is wrong as soon as a second display is attached. Every OCR call from
this probe passes an explicit region.

``focused_at`` on a window is NOT a real focus timestamp. The window
server does not report one. It is a synthetic recency key derived from
front-to-back CGWindowList order (index 0 = ``now``, each step back
1 second), optionally overridden when the AX focused window's centre
lands inside a CG window. The ranker only uses it as an ordering hint.

Nothing in this module writes a context card to disk.
"""

from __future__ import annotations

import base64
import contextlib
import json
import math
import os
import select
import sys
import threading
import time

from orchestrator.screen_trail import (
    TrailModel,
    burn_into_png,
    smooth_polyline,
    stroke_quads,
    stroke_width_pt,
    trail_wanted,
)

# No request for this long, or this much wall time since start, and the
# process exits. A third net behind stdin EOF and the parent-death watch:
# an orphaned probe cannot live forever even if its pipe stays open.
_IDLE_SECONDS = 45.0
_ABSOLUTE_SECONDS = 900.0
_PARENT_POLL_SECONDS = 0.5

try:
    import AppKit

    # NSApplicationActivationPolicyProhibited is the documented AppKit route
    # for a process that uses AppKit and must never appear in the Dock — the
    # same mechanism LSUIElement gives any bundled agent. The python.org
    # framework interpreter is itself a GUI bundle, so the first AppKit call
    # otherwise checks in as a Foreground "Python" Dock tile. Setting the
    # policy as that first call makes Launch Services record BackgroundOnly.
    # Editing the framework interpreter's Info.plist, or wrapping it in a
    # fake bundle, would be the hack; this is the API those mechanisms exist
    # to invoke.
    try:
        AppKit.NSApplication.sharedApplication().setActivationPolicy_(
            AppKit.NSApplicationActivationPolicyProhibited
        )
    except Exception:
        pass

    import ApplicationServices
    import Quartz

    _FRAMEWORKS_AVAILABLE = True
    _FRAMEWORKS_ERROR = None
except Exception as _exc:  # pragma: no cover - non-macOS / missing pyobjc
    AppKit = None  # type: ignore
    ApplicationServices = None  # type: ignore
    Quartz = None  # type: ignore
    _FRAMEWORKS_AVAILABLE = False
    _FRAMEWORKS_ERROR = str(_exc)

# Desktop chrome that is not a document window even if it reports layer 0.
_CHROME_OWNERS = frozenset({"window server", "dock", "systemuiserver"})

# AX walk bounds. A huge app (Chrome, Electron) must not blow the payload.
_AX_MAX_DEPTH = 8
_AX_MAX_NODES = 200
_AX_MAX_CHILDREN = 40
_AX_TEXT_CAP = 500
# Roles worth keeping even with no title, so the map still shows structure.
_AX_KEEP_ROLES = frozenset({
    "AXWindow", "AXButton", "AXTextField", "AXStaticText", "AXImage",
    "AXLink", "AXCheckBox", "AXRadioButton", "AXTextArea", "AXMenuItem",
    "AXPopUpButton", "AXComboBox", "AXSlider", "AXCell",
})

# Synthetic focus step. See the module docstring.
_FOCUS_STEP_MS = 1000


def available() -> bool:
    return _FRAMEWORKS_AVAILABLE


# --------------------------------------------------------------------------
# Pure geometry. No display, no clock. Imported by the tests.
# --------------------------------------------------------------------------


def normalise_bounds(raw) -> dict | None:
    """``{x,y,w,h}`` or a CGWindow dict ``{X,Y,Width,Height}``.

    Returns floats, or None when the rect is missing or has zero area.
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        if "w" in raw or "h" in raw or "x" in raw:
            x = float(raw.get("x", 0) or 0)
            y = float(raw.get("y", 0) or 0)
            w = float(raw.get("w", 0) or 0)
            h = float(raw.get("h", 0) or 0)
        else:
            x = float(raw.get("X", 0) or 0)
            y = float(raw.get("Y", 0) or 0)
            w = float(raw.get("Width", 0) or 0)
            h = float(raw.get("Height", 0) or 0)
    else:
        return None
    if w <= 0 or h <= 0:
        return None
    return {"x": x, "y": y, "w": w, "h": h}


def is_layer0_window(layer, bounds, app: str = "") -> bool:
    """On-screen document windows only.

    Layer > 0 is the menu bar, dock, and other overlay chrome (excluded).
    Zero-area rects are excluded. Named desktop chrome is excluded even
    if it reports layer 0.
    """
    try:
        layer_n = int(layer or 0)
    except (TypeError, ValueError):
        return False
    if layer_n != 0:
        return False
    if str(app or "").strip().lower() in _CHROME_OWNERS:
        return False
    if not bounds or bounds.get("w", 0) <= 0 or bounds.get("h", 0) <= 0:
        return False
    return True


def display_id_for_point(x: float, y: float, displays: list) -> int | None:
    """Display containing ``(x, y)``. Half-open on the right and bottom so a
    point on the shared edge of two displays belongs to the one on the
    right / below. A point outside every display is None. When several
    displays contain the point, the smallest area wins (then lowest id).
    """
    hits = []
    for d in displays or []:
        b = d.get("bounds") or {}
        bx, by = float(b.get("x", 0)), float(b.get("y", 0))
        bw, bh = float(b.get("w", 0)), float(b.get("h", 0))
        if x >= bx and y >= by and x < bx + bw and y < by + bh:
            hits.append(d)
    if not hits:
        return None
    hits.sort(key=lambda d: (
        float(d["bounds"]["w"]) * float(d["bounds"]["h"]),
        int(d.get("id") or 0),
    ))
    return int(hits[0]["id"])


def display_id_for_centre(bounds: dict, displays: list) -> int | None:
    """Assign a window to a display by its centre point, not its origin.
    A window that straddles two displays belongs to the one holding its
    centre. A centre that lands off every display yields None — the window
    is still returned by ``build_window_records`` (no cap, no drop).
    """
    cx = float(bounds["x"]) + float(bounds["w"]) / 2.0
    cy = float(bounds["y"]) + float(bounds["h"]) / 2.0
    return display_id_for_point(cx, cy, displays)


def rect_to_display_local(rect: dict, display: dict) -> dict:
    b = display["bounds"]
    return {
        "x": float(rect["x"]) - float(b["x"]),
        "y": float(rect["y"]) - float(b["y"]),
        "w": float(rect["w"]),
        "h": float(rect["h"]),
    }


def display_pixel_geometry(
    point_w: float,
    point_h: float,
    cg_px_w: float,
    cg_px_h: float,
    backing_scale_factor: float | None,
) -> dict:
    """Scale that ``screencapture -R`` actually writes, plus both raw sources.

    Prefer ``NSScreen.backingScaleFactor``. ``CGDisplayPixelsWide`` divided
    by the point width is NOT that number on a scaled Retina panel: on the
    machine this was measured on, CG reported 1470×956 while a region
    capture of the same 1470×956-point display was a 2940×1912 PNG
    (backing scale 2). Using the CG ratio as ``scale`` puts every pixel
    crop at half the right coordinates.
    """
    w = float(point_w) or 1.0
    h = float(point_h) or 1.0
    cg_scale = (float(cg_px_w) / w) if w else 1.0
    try:
        backing = float(backing_scale_factor) if backing_scale_factor is not None else 0.0
    except (TypeError, ValueError):
        backing = 0.0
    scale = backing if backing > 0 else (cg_scale if cg_scale > 0 else 1.0)
    return {
        "scale": scale,
        "scale_from_cg_pixels": cg_scale,
        "pixels": {"w": int(round(w * scale)), "h": int(round(h * scale))},
        "cg_pixels": {"w": int(cg_px_w), "h": int(cg_px_h)},
    }


def points_to_pixels(rect: dict, display: dict) -> dict:
    """Physical-pixel rect inside a capture of ``display``.

    ``screencapture -R`` takes global POINTS and writes pixels at
    ``display['scale']`` (backingScaleFactor: 2 on this Mac's Retina
    panel, 1 on a non-Retina display). The pixel origin is the display's
    top-left, so a secondary display with a non-zero (or negative) global
    origin still maps its own top-left to pixel (0, 0).
    """
    local = rect_to_display_local(rect, display)
    scale = float(display.get("scale") or 1)
    return {
        "x": int(round(local["x"] * scale)),
        "y": int(round(local["y"] * scale)),
        "w": int(round(local["w"] * scale)),
        "h": int(round(local["h"] * scale)),
        "scale": scale,
    }


def apply_focused_at(windows: list, now_ms: int, focused_bounds: dict | None = None) -> list:
    """Stamp a synthetic ``focused_at``. See the module docstring.

    Front-to-back order is the input order. Index 0 gets ``now_ms``; each
    following window gets ``now_ms - 1000*index``. When ``focused_bounds``
    (the AX focused window) has its centre inside some later window, that
    window takes ``now_ms`` and the previous front window steps back one
    second. Windows we cannot match are left on the list order.
    """
    now = int(now_ms)
    for i, w in enumerate(windows):
        w["focused_at"] = now - i * _FOCUS_STEP_MS
    if not focused_bounds or not windows:
        return windows
    cx = float(focused_bounds["x"]) + float(focused_bounds["w"]) / 2.0
    cy = float(focused_bounds["y"]) + float(focused_bounds["h"]) / 2.0
    match = None
    for w in windows:
        b = w["bounds"]
        if cx >= b["x"] and cy >= b["y"] and cx < b["x"] + b["w"] and cy < b["y"] + b["h"]:
            match = w
            break
    if match is not None and match is not windows[0]:
        top = windows[0]["focused_at"]
        match["focused_at"] = top
        windows[0]["focused_at"] = top - _FOCUS_STEP_MS
    return windows


def build_window_records(
    raw_windows: list,
    displays: list,
    frontmost_pid: int | None,
    now_ms: int,
    focused_bounds: dict | None = None,
) -> list:
    """Filter, assign displays, stamp frontmost + synthetic focus.

    No cap. Every layer-0, non-zero-area, non-chrome window is returned,
    front-to-back. ``frontmost`` is true for exactly one window: the first
    (front-most) window owned by the frontmost app's pid.
    """
    out = []
    for raw in raw_windows or []:
        bounds = raw.get("bounds")
        if isinstance(bounds, dict) and "w" not in bounds and "Width" in bounds:
            bounds = normalise_bounds(bounds)
        elif isinstance(bounds, dict) and "w" in bounds:
            bounds = normalise_bounds(bounds)
        else:
            bounds = normalise_bounds(bounds)
        app = str(raw.get("app") or "")
        if not is_layer0_window(raw.get("layer"), bounds, app):
            continue
        out.append({
            "window_id": int(raw.get("window_id") or 0),
            "pid": int(raw.get("pid") or 0),
            "app": app,
            "title": str(raw.get("title") or ""),
            "bounds": bounds,
            "layer": 0,
            "display_id": display_id_for_centre(bounds, displays or []),
            "frontmost": False,
            "focused_at": 0,
        })
    marked = False
    want = int(frontmost_pid) if frontmost_pid else 0
    for w in out:
        if not marked and want and w["pid"] == want:
            w["frontmost"] = True
            marked = True
    apply_focused_at(out, now_ms, focused_bounds)
    return out


# --------------------------------------------------------------------------
# Impure readers. Tests monkeypatch these; they never touch a display.
# --------------------------------------------------------------------------


def _unavailable() -> dict:
    return {"error": f"screen probe unavailable ({_FRAMEWORKS_ERROR})"}


def read_displays() -> list | dict:
    if not _FRAMEWORKS_AVAILABLE:
        return _unavailable()
    screens = AppKit.NSScreen.screens() or []
    main_id = int(Quartz.CGMainDisplayID())
    out = []
    for s in screens:
        try:
            did = int(s.deviceDescription()["NSScreenNumber"])
        except Exception:
            continue
        b = Quartz.CGDisplayBounds(did)
        pw = int(Quartz.CGDisplayPixelsWide(did))
        ph = int(Quartz.CGDisplayPixelsHigh(did))
        w = float(b.size.width) or 1.0
        h = float(b.size.height) or 1.0
        try:
            backing = float(s.backingScaleFactor())
        except Exception:
            backing = 0.0
        geo = display_pixel_geometry(w, h, pw, ph, backing)
        try:
            name = str(s.localizedName())
        except Exception:
            name = ""
        out.append({
            "id": did,
            "name": name,
            "main": did == main_id,
            "bounds": {"x": float(b.origin.x), "y": float(b.origin.y), "w": w, "h": h},
            "scale": geo["scale"],
            "scale_from_cg_pixels": geo["scale_from_cg_pixels"],
            "pixels": geo["pixels"],
            "cg_pixels": geo["cg_pixels"],
        })
    return out


def read_cursor() -> dict:
    if not _FRAMEWORKS_AVAILABLE:
        return _unavailable()
    loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    x, y = float(loc.x), float(loc.y)
    displays = read_displays()
    if isinstance(displays, dict):
        return {"x": x, "y": y, "display_id": None, "error": displays.get("error")}
    return {"x": x, "y": y, "display_id": display_id_for_point(x, y, displays)}


def read_raw_windows() -> list | dict:
    if not _FRAMEWORKS_AVAILABLE:
        return _unavailable()
    flags = (
        Quartz.kCGWindowListOptionOnScreenOnly
        | Quartz.kCGWindowListExcludeDesktopElements
    )
    raw = Quartz.CGWindowListCopyWindowInfo(flags, Quartz.kCGNullWindowID) or []
    out = []
    for w in raw:
        b = w.get(Quartz.kCGWindowBounds) or {}
        out.append({
            "window_id": int(w.get(Quartz.kCGWindowNumber) or 0),
            "pid": int(w.get(Quartz.kCGWindowOwnerPID) or 0),
            "app": str(w.get(Quartz.kCGWindowOwnerName) or ""),
            "title": str(w.get(Quartz.kCGWindowName) or ""),
            "layer": int(w.get(Quartz.kCGWindowLayer) or 0),
            "bounds": {
                "X": float(b.get("X", 0) or 0),
                "Y": float(b.get("Y", 0) or 0),
                "Width": float(b.get("Width", 0) or 0),
                "Height": float(b.get("Height", 0) or 0),
            },
        })
    return out


def read_frontmost_pid() -> int | None:
    if not _FRAMEWORKS_AVAILABLE:
        return None
    try:
        app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    except Exception:
        return None
    if app is None:
        return None
    try:
        return int(app.processIdentifier())
    except Exception:
        return None


def _ax_attr(el, name, default=None):
    try:
        err, value = ApplicationServices.AXUIElementCopyAttributeValue(el, name, None)
    except Exception:
        return default
    if err != 0 or value is None:
        return default
    return value


def _unpack_ax_value(value):
    """AXValue (CGPoint/CGSize) -> (a, b), following desktop_control._unpack_ax_value."""
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return float(value[0]), float(value[1])
    getter = getattr(ApplicationServices, "AXValueGetValue", None)
    if getter is not None and ApplicationServices is not None:
        for typ_name in ("kAXValueCGPointType", "kAXValueCGSizeType"):
            typ = getattr(ApplicationServices, typ_name, None)
            if typ is None:
                continue
            try:
                ok, unpacked = getter(value, typ, None)
            except Exception:
                continue
            if ok and unpacked is not None:
                if hasattr(unpacked, "x"):
                    return float(unpacked.x), float(unpacked.y)
                if hasattr(unpacked, "width"):
                    return float(unpacked.width), float(unpacked.height)
    for attrs in (("x", "y"), ("width", "height")):
        if all(hasattr(value, a) for a in attrs):
            return float(getattr(value, attrs[0])), float(getattr(value, attrs[1]))
    return None


def _ax_frame(el):
    pos = _unpack_ax_value(_ax_attr(el, "AXPosition"))
    size = _unpack_ax_value(_ax_attr(el, "AXSize"))
    if pos is None or size is None:
        return None
    return {"x": pos[0], "y": pos[1], "w": size[0], "h": size[1]}


def _ax_children(el) -> list:
    kids = _ax_attr(el, "AXChildren")
    if not kids:
        return []
    try:
        return list(kids)[:_AX_MAX_CHILDREN]
    except TypeError:
        return []


def _ax_text(el, name: str) -> str:
    value = _ax_attr(el, name)
    if value is None:
        return ""
    if not isinstance(value, str):
        # Numbers and bools are useful; AXValue blobs are not text.
        if isinstance(value, (int, float, bool)):
            return str(value)[:_AX_TEXT_CAP]
        return ""
    return value[:_AX_TEXT_CAP]


def _ax_trusted() -> bool:
    if not _FRAMEWORKS_AVAILABLE:
        return False
    try:
        return bool(ApplicationServices.AXIsProcessTrusted())
    except Exception:
        return False


def read_focused_bounds(pid: int | None) -> dict | None:
    """AX focused window frame, or None. Best effort: untrusted, or an app
    with no focused window, returns None and the list order stands.
    """
    if not pid or not _ax_trusted() or not _FRAMEWORKS_AVAILABLE:
        return None
    try:
        app = ApplicationServices.AXUIElementCreateApplication(int(pid))
        focused = _ax_attr(app, "AXFocusedWindow")
    except Exception:
        return None
    if focused is None:
        return None
    return _ax_frame(focused)


def read_ax(pid: int, depth: int = 4) -> list | dict:
    """Accessibility element map for ``pid``.

    ``{"trusted": false}`` when Accessibility is not granted — the collector
    degrades to an empty AX list and still returns OCR. Otherwise a list of
    ``{role, title, description, value, bounds}``, depth-capped and
    node-capped. Bounds are global screen points (the AX coordinate space).
    """
    if not _FRAMEWORKS_AVAILABLE:
        return _unavailable()
    if not _ax_trusted():
        return {"trusted": False}
    try:
        pid_n = int(pid)
    except (TypeError, ValueError):
        return {"error": f"pid must be an integer, got {pid!r}"}
    try:
        depth_n = int(depth if depth is not None else 4)
    except (TypeError, ValueError):
        depth_n = 4
    depth_n = max(0, min(depth_n, _AX_MAX_DEPTH))
    try:
        app = ApplicationServices.AXUIElementCreateApplication(pid_n)
    except Exception as exc:
        return {"error": f"AX application element failed: {exc}"}
    # Ask Electron/Chromium to build a content tree. Best effort, no sleep:
    # a blocking settle here would stall every card. Native apps ignore it.
    try:
        ApplicationServices.AXUIElementSetAttributeValue(app, "AXManualAccessibility", True)
    except Exception:
        pass

    out: list[dict] = []

    def rec(el, d: int) -> None:
        if len(out) >= _AX_MAX_NODES or el is None:
            return
        role = _ax_text(el, "AXRole")
        title = _ax_text(el, "AXTitle")
        desc = _ax_text(el, "AXDescription")
        value = _ax_text(el, "AXValue")
        frame = _ax_frame(el)
        if role and (title or desc or value or role in _AX_KEEP_ROLES):
            out.append({
                "role": role,
                "title": title,
                "description": desc,
                "value": value,
                "bounds": frame,
            })
        if d >= depth_n or len(out) >= _AX_MAX_NODES:
            return
        for kid in _ax_children(el):
            if len(out) >= _AX_MAX_NODES:
                return
            rec(kid, d + 1)

    try:
        rec(app, 0)
    except Exception as exc:
        return {"error": f"AX walk failed: {exc}"}
    return out


def ocr_png(path: str) -> dict:
    """OCR one PNG file. Boxes are image pixels, top-left origin.

    The collector maps them to screen points. For a window captured with
    ``screencapture -l``, the scale is ``png_width / bounds.width`` and is
    computed by the caller from this response's ``width_px`` — this
    function does not assume a Retina factor and does not add the window
    origin. A missing file or a decode failure is ``{"error": ...}``.
    """
    if not path or not isinstance(path, str):
        return {"error": "ocr_png requires a PNG path"}
    import os

    if not os.path.isfile(path) or os.path.getsize(path) <= 0:
        return {"error": "ocr_png path is missing or empty"}
    try:
        import Quartz
        import Vision
        from Cocoa import NSURL
    except Exception as exc:  # pragma: no cover - non-macOS
        return {"error": f"on-device OCR unavailable ({exc})"}

    url = NSURL.fileURLWithPath_(path)
    src = Quartz.CGImageSourceCreateWithURL(url, None)
    if src is None:
        return {"error": "could not read the PNG for OCR"}
    cg = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    if cg is None:
        return {"error": "could not decode the PNG for OCR"}
    img_w = float(Quartz.CGImageGetWidth(cg))
    img_h = float(Quartz.CGImageGetHeight(cg))
    if img_w <= 0 or img_h <= 0:
        return {"error": "empty PNG"}

    boxes: list[dict] = []

    def _handler(request, error):
        for obs in (request.results() or []):
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            cand = cands[0]
            text = cand.string()
            if not text:
                continue
            bb = obs.boundingBox()  # normalized 0..1, origin bottom-left
            px = bb.origin.x * img_w
            py = (1.0 - bb.origin.y - bb.size.height) * img_h
            pw = bb.size.width * img_w
            ph = bb.size.height * img_h
            boxes.append({
                "text": str(text),
                "x": px, "y": py, "w": pw, "h": ph,
                "cx": px + pw / 2.0, "cy": py + ph / 2.0,
                "conf": float(cand.confidence()),
            })

    req = Vision.VNRecognizeTextRequest.alloc().initWithCompletionHandler_(_handler)
    try:
        req.setRecognitionLevel_(1)
        req.setUsesLanguageCorrection_(True)
    except Exception:
        pass
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg, None)
    try:
        ok = handler.performRequests_error_([req], None)
    except Exception as exc:
        return {"error": f"OCR failed: {exc}"}
    if not ok:
        return {"error": "OCR request did not complete"}
    boxes.sort(key=lambda b: (round(b["y"] / 12), b["x"]))
    return {"width_px": int(img_w), "height_px": int(img_h), "boxes": boxes}


def ocr_region(region: dict) -> list | dict:
    """OCR one rectangle in global screen points. Never calls ocr_screen(None)."""
    from orchestrator.ocr import ocr_screen

    try:
        rect = (
            int(region["x"]), int(region["y"]),
            int(region["w"]), int(region["h"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        return {"error": f"region must be {{x,y,w,h}} in screen points: {exc}"}
    if rect[2] <= 0 or rect[3] <= 0:
        return {"error": "region has zero area"}
    boxes, err = ocr_screen(rect)
    if err:
        return {"error": err}
    return boxes


def op_selftest() -> dict:
    displays = read_displays()
    if isinstance(displays, dict) and displays.get("error"):
        return displays
    main = next((d for d in displays if d.get("main")), displays[0] if displays else None)
    scale = main["scale"] if main else None
    return {
        "displays": displays,
        "display_count": len(displays),
        "main": main,
        "scale": scale,
        "point_size": (
            {"w": main["bounds"]["w"], "h": main["bounds"]["h"]} if main else None
        ),
        "pixel_size": main.get("pixels") if main else None,
        "screencapture_R": "points in; PNG pixels = points * display.scale",
        "ocr_fullscreen_note": (
            "ocr_screen(None) scales by CGMainDisplayID's point width only, "
            "so a full-screen capture is correct on the main display alone. "
            "This probe always OCRs by region."
        ),
    }


# Live contrail. One borderless window per display, drawn in points.
# Created only while a trail is armed, and only when the flag is on.
_LIVE_FADE_OUT_MS = 220.0
_LIVE_ALPHA = 0.72
_DURING_RGB_F = (232 / 255, 148 / 255, 42 / 255)
_LEVEL_STATUS = 25
_BEHAVIOR_JOIN_SPACES = 1 << 0
_BEHAVIOR_FULLSCREEN_AUX = 1 << 8

TrailWindow = None  # type: ignore
TrailView = None  # type: ignore

if _FRAMEWORKS_AVAILABLE:
    import objc

    class TrailWindow(AppKit.NSWindow):  # type: ignore
        """Never key, never main. The overlay must not take focus."""

        def canBecomeKeyWindow(self):
            return False

        def canBecomeMainWindow(self):
            return False

    class TrailView(AppKit.NSView):  # type: ignore
        def initWithFrame_owner_(self, frame, owner):
            self = objc.super(TrailView, self).initWithFrame_(frame)
            if self is None:
                return None
            self._owner = owner
            self._qbounds = None
            self._display_id = None
            return self

        def isFlipped(self):
            # Top-left origin, same as Quartz / screencapture, so y is not flipped twice.
            return True

        def isOpaque(self):
            return False

        def drawRect_(self, dirty):
            try:
                self._owner.paint_view(self)
            except Exception:
                return


def _quartz_bounds(screen) -> dict:
    frame = screen.frame()
    fallback = {
        "x": float(frame.origin.x),
        "y": float(frame.origin.y),
        "w": float(frame.size.width),
        "h": float(frame.size.height),
    }
    try:
        num = int(screen.deviceDescription()["NSScreenNumber"])
        b = Quartz.CGDisplayBounds(num)
        return {
            "x": float(b.origin.x),
            "y": float(b.origin.y),
            "w": float(b.size.width),
            "h": float(b.size.height),
            "id": num,
        }
    except Exception:
        return fallback


class TrailOverlay:
    """Status-level windows that draw the live contrail. Mouse-transparent."""

    def __init__(self, model: TrailModel) -> None:
        self.model = model
        self._windows: list = []
        self._views: list = []
        self._alpha = 1.0

    def attach(self, model: TrailModel) -> None:
        self.model = model

    def ensure(self) -> bool:
        if self._windows:
            return True
        if not _FRAMEWORKS_AVAILABLE or TrailWindow is None:
            return False
        try:
            self._alpha = 1.0
            app = AppKit.NSApplication.sharedApplication()
            # Prohibited cannot show a window. Accessory matches flash.py and
            # still has no Dock icon. Reverted to Prohibited on teardown.
            app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
            for screen in list(AppKit.NSScreen.screens() or []):
                frame = screen.frame()
                win = TrailWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                    frame, 0, 2, False,
                )
                win.setLevel_(_LEVEL_STATUS)
                win.setOpaque_(False)
                win.setBackgroundColor_(AppKit.NSColor.clearColor())
                win.setIgnoresMouseEvents_(True)
                win.setHasShadow_(False)
                win.setHidesOnDeactivate_(False)
                win.setCollectionBehavior_(_BEHAVIOR_JOIN_SPACES | _BEHAVIOR_FULLSCREEN_AUX)
                local = AppKit.NSMakeRect(0, 0, float(frame.size.width), float(frame.size.height))
                view = TrailView.alloc().initWithFrame_owner_(local, self)
                qb = _quartz_bounds(screen)
                view._qbounds = qb
                view._display_id = qb.get("id")
                win.setContentView_(view)
                win.orderFrontRegardless()
                self._windows.append(win)
                self._views.append(view)
            return bool(self._windows)
        except Exception:
            self.teardown()
            return False

    def redraw(self) -> None:
        """Synchronous. The probe stdin loop is the main thread."""
        try:
            for view in self._views:
                view.setNeedsDisplay_(True)
                view.display()
            if not self._views:
                return
            from Foundation import NSDate, NSRunLoop

            NSRunLoop.currentRunLoop().runUntilDate_(
                NSDate.dateWithTimeIntervalSinceNow_(0.004)
            )
        except Exception:
            return

    def teardown(self) -> None:
        for win in list(self._windows):
            try:
                win.orderOut_(None)
            except Exception:
                pass
            try:
                win.close()
            except Exception:
                pass
        self._windows = []
        self._views = []
        self._alpha = 1.0
        if _FRAMEWORKS_AVAILABLE:
            try:
                AppKit.NSApplication.sharedApplication().setActivationPolicy_(
                    AppKit.NSApplicationActivationPolicyProhibited
                )
            except Exception:
                pass

    @property
    def visible(self) -> bool:
        return bool(self._windows)

    def fade_out(self, ms: float = _LIVE_FADE_OUT_MS, steps: int = 6) -> None:
        """A short fade before the window goes away — never a lingering tail."""
        if not self._windows:
            return
        steps = max(1, int(steps))
        try:
            for i in range(steps, -1, -1):
                self._alpha = i / float(steps)
                self.redraw()
                time.sleep(max(0.0, (ms / 1000.0) / steps))
        except Exception:
            pass
        finally:
            self._alpha = 1.0

    def paint_view(self, view) -> None:
        q = getattr(view, "_qbounds", None) or {}
        if not q or not self.model or len(self.model) == 0:
            return
        origin = self.model.t0
        if origin is None:
            # Before the wake there is nothing to show: the overlay is born
            # with the turn, it never follows an idle cursor around.
            return
        alpha = max(0.0, min(1.0, self._alpha)) * _LIVE_ALPHA
        if alpha < 0.02:
            return
        did = getattr(view, "_display_id", None)
        # One ordered walk, split where a sample is off this display or before
        # the wake. Only the spoken turn is drawn live: the pre-wake lineup
        # stays in the model (and in the burn) but never on screen.
        runs: list[list] = []
        cur: list = []
        for p in self.model.points():
            if p.t_ms < 0 or not _point_on_display(p, q, did):
                if len(cur) >= 1:
                    runs.append(cur)
                cur = []
                continue
            cur.append(p)
        if cur:
            runs.append(cur)

        # Enclosure tint first; the stroke draws over it.
        poly = self.model.detect_enclosure() or []
        mapped = []
        for item in poly:
            px, py = float(item["x"]), float(item["y"])
            if q["x"] <= px < q["x"] + q["w"] and q["y"] <= py < q["y"] + q["h"]:
                mapped.append((px - q["x"], py - q["y"]))
        if len(mapped) >= 3:
            path = AppKit.NSBezierPath.bezierPath()
            path.moveToPoint_(mapped[0])
            for pt in mapped[1:]:
                path.lineToPoint_(pt)
            path.closePath()
            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
                232 / 255, 148 / 255, 42 / 255, 0.12 * (alpha / _LIVE_ALPHA),
            ).set()
            path.fill()

        for run in runs:
            self._stroke_run(run, q, alpha)

    def _stroke_run(self, run, q, alpha) -> None:
        """ONE smoothed stroke through a display-contiguous run.

        Dwell is stroke WEIGHT along the single path — no per-sample circle,
        no halo, no dashes. Filled as one compound path, so no piece of it can
        overlap another into a darker bead.
        """
        if len(run) < 2:
            return
        dens = smooth_polyline(
            [(p.x - q["x"], p.y - q["y"], p.weight, None) for p in run]
        )
        if len(dens) < 2:
            return
        pts = [(d[0], d[1]) for d in dens]
        # Half widths, in points: the same curve the burned frame uses.
        half = [max(0.5, stroke_width_pt(d[2]) / 2.0) for d in dens]
        pieces = stroke_quads(pts, half)
        if not pieces:
            return
        path = AppKit.NSBezierPath.bezierPath()
        for piece in pieces:
            path.moveToPoint_(piece[0])
            for pt in piece[1:]:
                path.lineToPoint_(pt)
            path.closePath()
        path.setWindingRule_(0)  # non-zero: overlapping pieces never hole out
        AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
            _DURING_RGB_F[0], _DURING_RGB_F[1], _DURING_RGB_F[2], alpha,
        ).set()
        path.fill()


def _point_on_display(p, q, did) -> bool:
    try:
        if p.display_id is not None and did is not None and int(p.display_id) != int(did):
            return False
    except (TypeError, ValueError):
        pass
    try:
        return q["x"] <= p.x < q["x"] + q["w"] and q["y"] <= p.y < q["y"] + q["h"]
    except Exception:
        return False


class _TrailSession:
    def __init__(self) -> None:
        self.model = TrailModel()
        self.armed = False
        self.overlay: TrailOverlay | None = None


_session = _TrailSession()


def _new_overlay(model: TrailModel) -> TrailOverlay:
    return TrailOverlay(model)


def reset_trail_session() -> None:
    """Tests call this so a trail armed in one case cannot leak into the next."""
    try:
        if _session.overlay is not None:
            _session.overlay.teardown()
    except Exception:
        pass
    _session.model = TrailModel()
    _session.armed = False
    _session.overlay = None


def _note_cursor(cur: dict) -> None:
    """Append the sample the cursor op just read, and redraw. Never raises."""
    try:
        if not _session.armed or not trail_wanted():
            return
        if not isinstance(cur, dict) or "x" not in cur:
            return
        _session.model.add(
            cur.get("x"), cur.get("y"), time.time() * 1000.0,
            cur.get("display_id"), bool(cur.get("click")),
        )
        if _session.overlay is not None:
            _session.overlay.redraw()
    except Exception:
        return


def _drop_probe_windows(raw):
    """Drop only this process's windows (the overlay). Every other window stays."""
    if not isinstance(raw, list):
        return raw
    me = os.getpid()
    kept = []
    for w in raw:
        try:
            pid = int(w.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid == me:
            continue
        kept.append(w)
    return kept


def _model_for_burn(request: dict) -> TrailModel:
    samples = request.get("samples")
    if isinstance(samples, list) and samples:
        model = TrailModel()
        # The collector already stored these relative to wake.
        model.set_wake(0)
        for s in samples:
            if not isinstance(s, dict):
                continue
            model.add(s.get("x"), s.get("y"), s.get("t_ms"), s.get("display_id"), bool(s.get("click")))
        return model
    return _session.model


def _hide_overlay() -> None:
    """Drop the live overlay window, if any. Never raises."""
    ov = _session.overlay
    if ov is None:
        return
    try:
        ov.teardown()
    except Exception:
        pass
    _session.overlay = None


def _op_trail_begin() -> dict:
    """Start sampling. Deliberately does NOT create the overlay window.

    The pointer path is collected from here on (the ~3s before the wake word
    is how people line the cursor up, and it is real evidence), but nothing is
    drawn until ``trail_wake`` — so the trail can never be visible while aanya
    is not awake.
    """
    if not trail_wanted():
        _session.armed = False
        _hide_overlay()
        return {"armed": False, "disabled": True}
    _hide_overlay()
    _session.model = TrailModel()
    _session.armed = True
    return {"armed": True, "overlay": False, "visible": False}


def _op_trail_wake(request: dict) -> dict:
    """The wake instant. The overlay window appears here and not before."""
    t0 = request.get("t0")
    if t0 is None:
        t0 = time.time() * 1000.0
    _session.model.set_wake(t0)
    # The annotation starts with the speech: pre-wake path is dropped.
    _session.model.start_fresh_at_wake()
    visible = False
    try:
        if _session.armed:
            if _session.overlay is None:
                _session.overlay = _new_overlay(_session.model)
            else:
                _session.overlay.attach(_session.model)
            visible = bool(_session.overlay.ensure())
            if visible:
                _session.overlay.redraw()
    except Exception:
        visible = False
    return {
        "t0": _session.model.t0,
        "armed": _session.armed,
        "overlay": visible,
        "visible": visible,
    }


def _op_trail_end() -> dict:
    """Listening is over: a short fade, then the window is gone for good."""
    _session.armed = False
    ov = _session.overlay
    if ov is not None:
        try:
            fade = getattr(ov, "fade_out", None)
            if callable(fade):
                fade()
            ov.teardown()
        except Exception:
            pass
    _session.overlay = None
    return {"armed": False, "samples": len(_session.model), "overlay": False}


def _op_trail_status() -> dict:
    try:
        box = _session.model.bbox()
        enc = _session.model.detect_enclosure()
    except Exception:
        box, enc = None, None
    return {
        "armed": _session.armed,
        "disabled": not trail_wanted(),
        "samples": len(_session.model),
        "bbox": box,
        "enclosure": enc,
        "overlay_visible": bool(getattr(_session.overlay, "visible", False)),
    }


def _op_burn(request: dict) -> dict:
    try:
        if not trail_wanted():
            return {"unchanged": True}
        raw = b""
        if request.get("png_b64"):
            raw = base64.b64decode(request["png_b64"])
        elif request.get("path"):
            with open(request["path"], "rb") as fh:
                raw = fh.read()
        else:
            return {"error": "burn requires png_b64 or path"}
        model = _model_for_burn(request)
        out = burn_into_png(
            raw,
            model,
            bounds_pt=request.get("bounds") or request.get("bounds_pt"),
            width_px=int(request.get("width_px") or 0),
            height_px=int(request.get("height_px") or 0),
            scale=request.get("scale"),
            display_id=request.get("display_id"),
        )
        if out == raw:
            return {"unchanged": True}
        return {"unchanged": False, "png_b64": base64.b64encode(out).decode("ascii")}
    except Exception as exc:
        return {"error": f"burn failed: {exc}", "unchanged": True}


def _op_frontmost() -> dict:
    """Name and pid of the frontmost app — the cheapest app-name source (one
    NSWorkspace call, no AppleScript)."""
    if not _FRAMEWORKS_AVAILABLE:
        return {"app": None, "pid": None}
    try:
        app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return {"app": None, "pid": None}
        name = app.localizedName()
        return {"app": str(name) if name else None, "pid": int(app.processIdentifier())}
    except Exception:
        return {"app": None, "pid": None}


def _capture_region_png(bounds: dict, timeout: float = 4.0) -> bytes | None:
    """One display's pixels via ``screencapture -x -o -R`` (global points in,
    PNG pixels out at the display's real scale). RAM-adjacent only: the temp
    file is unlinked before returning."""
    import subprocess
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".png", prefix="aanya-snip-")
    os.close(fd)
    try:
        rect = "%d,%d,%d,%d" % (
            round(bounds["x"]), round(bounds["y"]), round(bounds["w"]), round(bounds["h"]),
        )
        subprocess.run(["screencapture", "-x", "-o", "-R", rect, path],
                       capture_output=True, timeout=timeout)
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            return None
        with open(path, "rb") as fh:
            return fh.read()
    except Exception:
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _pick_display(request: dict) -> dict | None:
    """The display the pointer path was on: the last sample's display id,
    else the display under the live cursor, else the main display."""
    displays = read_displays()
    if not isinstance(displays, list) or not displays:
        return None
    want = None
    for s in reversed(request.get("samples") or []):
        if isinstance(s, dict) and s.get("display_id") is not None:
            want = s.get("display_id")
            break
    if want is None:
        cur = read_cursor()
        if isinstance(cur, dict):
            want = cur.get("display_id")
    for d in displays:
        if want is not None and d.get("id") == want:
            return d
    for d in displays:
        if d.get("main"):
            return d
    return displays[0]


def _op_snip(request: dict) -> dict:
    """The whole screen-snip build in one call: capture the display under the
    pointer, annotate, crop, downscale, encode. No OCR, no AX, no windows.

    request: display{bounds{x,y,w,h},id}, samples[], annotation, mode,
    long_edge, format(png|jpeg), quality, crop_pad_pt, png_b64 (tests only —
    skips the real capture). Returns {image_b64, mime, crop_b64?, width,
    height, scale, ms{capture,annotate,encode}} or {error}.
    """
    import io
    import time

    try:
        from PIL import Image
        from orchestrator.screen_trail import annotate_image
    except Exception as exc:
        return {"error": f"snip unavailable: {exc}"}
    try:
        t0 = time.monotonic()
        display = request.get("display") or {}
        if not (display.get("bounds") or {}).get("w"):
            display = _pick_display(request) or {}
        bounds = display.get("bounds") or {}
        if not bounds.get("w") or not bounds.get("h"):
            return {"error": "snip: no display found"}
        raw = base64.b64decode(request["png_b64"]) if request.get("png_b64") else _capture_region_png(bounds)
        if not raw:
            return {"error": "capture produced no image (Screen Recording permission?)"}
        t_cap = time.monotonic()
        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            src = im.convert("RGB")
        width_px, height_px = src.size
        scale = width_px / float(bounds["w"])
        did = display.get("id")
        annotation = request.get("annotation") or "trail"
        mode = request.get("mode") or "crop"
        model = _model_for_burn(request)
        mapping = {"bounds_pt": bounds, "width_px": width_px, "height_px": height_px,
                   "scale": scale, "display_id": did}
        marked = annotate_image(src, model, mapping, annotation=annotation, display_id=did)
        t_ann = time.monotonic()

        long_edge = int(request.get("long_edge") or 1280)
        fmt = (request.get("format") or "jpeg").lower()
        quality = int(request.get("quality") or 80)

        def encode(img: "Image.Image") -> bytes:
            img = img.convert("RGB")
            if max(img.size) > long_edge:
                ratio = long_edge / float(max(img.size))
                img = img.resize((max(1, round(img.width * ratio)), max(1, round(img.height * ratio))),
                                 Image.LANCZOS)
            buf = io.BytesIO()
            if fmt == "png":
                img.save(buf, format="PNG", optimize=False)
            else:
                img.save(buf, format="JPEG", quality=quality)
            out = buf.getvalue()
            return out

        crop_img = None
        if mode in ("crop", "full+crop"):
            from orchestrator.screen_trail import pointer_rect_pt as _rect
            rect = _rect(model, bounds, did, float(request.get("crop_pad_pt") or 120.0))
            if rect:
                # A tight crop loses the surrounding context the question
                # usually needs ("what does this mean" is read against the
                # words around it). Benchmarked: keep at least ~700x450 pt,
                # centred on the marked spot and clamped inside the display.
                min_w = float(request.get("crop_min_w_pt") or 700.0)
                min_h = float(request.get("crop_min_h_pt") or 450.0)
                cx, cy = rect["x"] + rect["w"] / 2.0, rect["y"] + rect["h"] / 2.0
                w = min(max(rect["w"], min_w), bounds["w"])
                h = min(max(rect["h"], min_h), bounds["h"])
                x = min(max(cx - w / 2.0, bounds["x"]), bounds["x"] + bounds["w"] - w)
                y = min(max(cy - h / 2.0, bounds["y"]), bounds["y"] + bounds["h"] - h)
                rect = {"x": x, "y": y, "w": w, "h": h}
                ratio = width_px / float(bounds["w"])
                box = (int(max(0, (rect["x"] - bounds["x"]) * ratio)),
                       int(max(0, (rect["y"] - bounds["y"]) * ratio)),
                       int(min(width_px, (rect["x"] + rect["w"] - bounds["x"]) * ratio)),
                       int(min(height_px, (rect["y"] + rect["h"] - bounds["y"]) * ratio)))
                if box[2] - box[0] > 8 and box[3] - box[1] > 8:
                    crop_img = marked.crop(box)
        result: dict = {"display": {"id": did, "bounds": bounds, "scale": scale}, "mime": "image/png" if fmt == "png" else "image/jpeg",
                        "width": width_px, "height": height_px, "scale": scale, "cropped": False}
        if mode == "crop" and crop_img is not None:
            data = encode(crop_img)
            result["cropped"] = True
        else:
            data = encode(marked)
            if mode == "full+crop" and crop_img is not None:
                result["crop_b64"] = base64.b64encode(encode(crop_img)).decode("ascii")
                result["cropped"] = True
        result["image_b64"] = base64.b64encode(data).decode("ascii")
        t_end = time.monotonic()
        result["ms"] = {"capture": int((t_cap - t0) * 1000), "annotate": int((t_ann - t_cap) * 1000),
                        "encode": int((t_end - t_ann) * 1000)}
        return result
    except Exception as exc:
        return {"error": f"snip failed: {exc}"}


def run_request(request: object) -> list | dict:
    """Dispatch one op. Always returns a JSON value and never raises."""
    try:
        return _run_request(request)
    except Exception as exc:  # noqa: BLE001 — in-band failure is the contract
        return {"error": f"screen probe failed: {exc}"}


def _run_request(request: object) -> list | dict:
    if not isinstance(request, dict):
        return {"error": "request must be a JSON object"}
    op = request.get("op")
    if op == "displays":
        return read_displays()
    if op == "cursor":
        cur = read_cursor()
        _note_cursor(cur if isinstance(cur, dict) else {})
        return cur
    if op == "windows":
        displays = read_displays()
        if isinstance(displays, dict) and displays.get("error"):
            return displays
        raw = read_raw_windows()
        if isinstance(raw, dict) and raw.get("error"):
            return raw
        # The overlay is our own NSWindow. Drop only that pid — never a real window.
        raw = _drop_probe_windows(raw)
        pid = read_frontmost_pid()
        if pid == os.getpid():
            pid = None
            focused = None
        else:
            focused = read_focused_bounds(pid)
        return build_window_records(raw, displays, pid, int(time.time() * 1000), focused)
    if op == "ax":
        try:
            if int(request.get("pid")) == os.getpid():
                return []
        except (TypeError, ValueError):
            pass
        return read_ax(request.get("pid"), request.get("depth", 4))
    if op == "trail_begin":
        return _op_trail_begin()
    if op == "trail_wake":
        return _op_trail_wake(request)
    if op == "trail_end":
        return _op_trail_end()
    if op == "trail_status":
        return _op_trail_status()
    if op == "frontmost":
        return _op_frontmost()
    if op == "snip":
        return _op_snip(request)
    if op == "burn":
        return _op_burn(request)
    if op == "ocr":
        region = request.get("region")
        if not isinstance(region, dict):
            return {"error": "ocr requires region {x,y,w,h} in screen points"}
        return ocr_region(region)
    if op == "ocr_png":
        # Pixel boxes only. The collector applies png_width / bounds.width.
        return ocr_png(request.get("path"))
    if op == "selftest":
        return op_selftest()
    if op == "batch":
        ops = request.get("ops")
        if not isinstance(ops, list):
            return {"error": "batch requires an ops list"}
        # run_request, not _run_request: one op's exception stays inside
        # that element's {"error": ...} and the rest of the batch still runs.
        return {"results": [run_request(item) for item in ops]}
    return {"error": f"unknown op: {op!r}"}


def _parent_gone(parent_pid: int) -> bool:
    """True when the process that spawned us has exited or reparented us."""
    try:
        if os.getppid() != int(parent_pid):
            return True
    except (TypeError, ValueError):
        return True
    try:
        os.kill(int(parent_pid), 0)
    except OSError:
        return True
    return False


def _watch_parent(parent_pid: int, stop: threading.Event) -> None:
    """Exit immediately if the parent dies while we are blocked in an op.

    Stdin EOF covers the normal case (the pipe closes with the parent).
    This covers the gap where we are inside OCR or an AppKit call and not
    blocked on readline, so we would otherwise finish the op and only then
    notice. ``os._exit`` so a daemon thread can actually end the process.
    """
    while not stop.wait(_PARENT_POLL_SECONDS):
        if _parent_gone(parent_pid):
            os._exit(0)


def _emit(response: list | dict) -> None:
    try:
        sys.stdout.write(json.dumps(response))
        sys.stdout.write("\n")
        sys.stdout.flush()
    except BrokenPipeError:
        raise SystemExit(0) from None


def _response_for_text(raw: str) -> list | dict:
    try:
        request = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        return {"error": f"could not read a JSON request from stdin: {exc}"}
    # Framework / OCR chatter must not corrupt the one JSON line.
    with contextlib.redirect_stdout(sys.stderr):
        return run_request(request)


def _serve_buffer(raw: str) -> int:
    """One-shot / non-fd stdin (tests). Still one response per request line."""
    if not raw.strip():
        _emit(run_request({}))
        return 0
    lines = raw.splitlines() or [raw]
    for line in lines:
        if line.strip():
            _emit(_response_for_text(line))
    return 0


def _serve_fd(idle_seconds: float, absolute_seconds: float, watch_parent: bool) -> int:
    parent = os.getppid()
    stop = threading.Event()
    if watch_parent:
        threading.Thread(
            target=_watch_parent,
            args=(parent, stop),
            name="screen-probe-parent",
            daemon=True,
        ).start()
    try:
        deadline = time.monotonic() + max(0.0, absolute_seconds)
        fd = sys.stdin.fileno()
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            if watch_parent and _parent_gone(parent):
                break
            timeout = min(max(0.0, idle_seconds), deadline - now)
            try:
                ready, _, _ = select.select([fd], [], [], timeout)
            except (ValueError, OSError):
                break
            if not ready:
                break
            line = sys.stdin.readline()
            if line == "":
                break
            if not line.strip():
                continue
            _emit(_response_for_text(line))
    finally:
        stop.set()
    return 0


def main(
    idle_seconds: float | None = None,
    absolute_seconds: float | None = None,
    watch_parent: bool | None = None,
) -> int:
    """Read request lines until EOF, idle, absolute cap, or a dead parent.

    ``watch_parent`` defaults to on for a real stdin pipe and off when stdin
    has no fd (the in-process test harness).
    """
    idle = _IDLE_SECONDS if idle_seconds is None else float(idle_seconds)
    absolute = _ABSOLUTE_SECONDS if absolute_seconds is None else float(absolute_seconds)
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        fd = None
    if fd is None:
        try:
            raw = sys.stdin.read()
        except OSError as exc:
            _emit({"error": f"could not read a JSON request from stdin: {exc}"})
            return 0
        return _serve_buffer(raw)
    if watch_parent is None:
        watch_parent = True
    return _serve_fd(idle, absolute, watch_parent)


if __name__ == "__main__":
    raise SystemExit(main())
