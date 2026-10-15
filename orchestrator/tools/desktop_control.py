"""Drive the Mac desktop: read the Accessibility tree, click, type, press keys,
scroll, launch/activate apps, and fall back to screen + vision when the AX
tree can't see something.

Accessibility-first hybrid. The primary path is the macOS AX tree of the
frontmost (or a named) app — it is exact, fast and needs no model call. The
screen+vision path (`look_at_screen`, `look_at_region`, `click_where_vision_says`)
REUSES orchestrator/vision.py (capture_screen / analyze / on_screen_context)
rather than duplicating the capture pipeline.

Coordinates: CGEvent locations and AX positions/sizes are BOTH global logical
points with the origin at the top-left of the main display, so an AX element's
center can be clicked directly. Only the vision path has to convert — it asks
the model for NORMALIZED (0..1) coordinates and multiplies by the main
display's bounds in points, which is scale-agnostic (Retina or not).

Every platform call goes through a thin module-level seam (`_is_trusted`,
`_post_mouse`, `_ax_attr`, ...) so tests can monkeypatch them and stay
hermetic — no real input is ever posted from the test suite.

macOS-only, like the rest of aanya's screen/voice code. Where the PyObjC
frameworks are missing (Linux server), the module still imports and registers;
every action then returns a clear "unavailable" error.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import subprocess
import tempfile
import time

from .. import ocr as _ocr
from ..vision import _MAX_EDGE_PX, analyze, capture_screen, on_screen_context
from .base import Tool
from .registry import register
from .screen_capture import _SELECT_INTENT

# --------------------------------------------------------------------------
# Framework imports. Every name below is defined either from the framework or
# as None, so the pure helpers can reference them regardless.
# --------------------------------------------------------------------------

_AX_NAMES = [
    "AXIsProcessTrusted", "AXIsProcessTrustedWithOptions",
    "AXUIElementCreateApplication", "AXUIElementCopyAttributeValue",
    "AXUIElementCopyAttributeNames", "AXUIElementPerformAction",
    "AXUIElementSetAttributeValue", "kAXTrustedCheckOptionPrompt",
    "kAXRoleAttribute", "kAXRoleDescriptionAttribute", "kAXTitleAttribute",
    "kAXValueAttribute", "kAXDescriptionAttribute", "kAXChildrenAttribute",
    "kAXPositionAttribute", "kAXSizeAttribute", "kAXEnabledAttribute",
    "kAXWindowAttribute", "kAXFocusedWindowAttribute", "kAXWindowsAttribute",
    "kAXMenuBarAttribute", "kAXParentAttribute", "kAXSubroleAttribute",
    "kAXPressAction", "kAXRaiseAction", "kAXErrorSuccess", "kAXErrorAPIDisabled",
    "kAXErrorCannotComplete", "kAXErrorFailure", "kAXErrorIllegalArgument",
    "kAXErrorAttributeUnsupported", "kAXErrorActionUnsupported",
    "kAXFocusedAttribute", "kAXIdentifierAttribute", "kAXSelectedAttribute",
    "kAXMainWindowAttribute", "kAXCloseButtonAttribute",
    "kAXMinimizeButtonAttribute", "kAXZoomButtonAttribute", "kAXConfirmAction",
    "kAXShowMenuAction", "kAXIncrementAction", "kAXDecrementAction",
]
_QUARTZ_NAMES = [
    "CGEventCreateMouseEvent", "CGEventPost", "CGEventCreateKeyboardEvent",
    "CGEventKeyboardSetUnicodeString", "CGEventCreateScrollWheelEvent",
    "CGEventSetFlags", "CGEventGetFlags", "CGEventSetLocation", "CGEventGetLocation",
    "CGEventCreate", "kCGHIDEventTap", "kCGEventMouseMoved", "kCGEventLeftMouseDown",
    "kCGEventLeftMouseUp", "kCGEventRightMouseDown", "kCGEventRightMouseUp",
    "kCGEventScrollWheel", "kCGMouseButtonLeft", "kCGMouseButtonRight",
    "kCGScrollWheelEventDeltaAxis1", "kCGEventSourceStateHIDSystemState",
    "kCGEventFlagMaskCommand", "kCGEventFlagMaskShift", "kCGEventFlagMaskAlternate",
    "kCGEventFlagMaskControl", "kCGEventFlagMaskNonCoalesced", "CGDisplayBounds",
    "CGMainDisplayID", "CGPreflightScreenCaptureAccess", "CGWindowListCopyWindowInfo",
    "kCGWindowListOptionOnScreenOnly", "kCGWindowListExcludeDesktopElements",
    "kCGWindowOwnerName", "kCGWindowName", "kCGWindowBounds", "kCGWindowLayer",
    "CGEventPostToPid", "kCGWindowNumber", "kCGWindowOwnerPID",
]
_APPKIT_NAMES = [
    "NSWorkspace", "NSRunningApplication", "NSApplicationActivationPolicyRegular",
    "NSApplicationActivateIgnoringOtherApps",
]
# Bound in this PyObjC version but not guaranteed everywhere — each is imported
# individually and left None when absent, with a working fallback below.
_OPTIONAL_NAMES = [
    ("ApplicationServices", "kAXScrollToVisibleAction"),
    ("ApplicationServices", "AXUIElementCopyActionNames"),
    ("ApplicationServices", "AXValueGetValue"),
    ("ApplicationServices", "kAXValueCGPointType"),
    ("ApplicationServices", "kAXValueCGSizeType"),
    ("Quartz", "CGEventSourceCreate"),
    ("Quartz", "CGSessionCopyCurrentDictionary"),
    ("Quartz", "kCGNullWindowID"),
    ("Quartz", "kCGScrollEventUnitLine"),
    ("Quartz", "CGEventSetIntegerValueField"),
    ("Quartz", "kCGMouseEventClickState"),
]

try:
    import ApplicationServices as _AS
    import Quartz as _QZ
    import AppKit as _AK

    for _n in _AX_NAMES:
        globals()[_n] = getattr(_AS, _n)
    for _n in _QUARTZ_NAMES:
        globals()[_n] = getattr(_QZ, _n)
    for _n in _APPKIT_NAMES:
        globals()[_n] = getattr(_AK, _n)
    for _mod, _n in _OPTIONAL_NAMES:
        globals()[_n] = getattr({"ApplicationServices": _AS, "Quartz": _QZ}[_mod], _n, None)
    _FRAMEWORKS_AVAILABLE = True
    _FRAMEWORKS_ERROR = None
except Exception as _exc:  # pragma: no cover - non-macOS or missing pyobjc frameworks
    for _n in _AX_NAMES + _QUARTZ_NAMES + _APPKIT_NAMES:
        globals()[_n] = None
    for _mod, _n in _OPTIONAL_NAMES:
        globals()[_n] = None
    _FRAMEWORKS_AVAILABLE = False
    _FRAMEWORKS_ERROR = str(_exc)

# Public, stable values used when the framework constant is unbound (or the
# frameworks are missing entirely, so the pure key-parsing still works).
if globals().get("kAXScrollToVisibleAction") is None:
    kAXScrollToVisibleAction = "AXScrollToVisible"
if globals().get("kCGNullWindowID") is None:
    kCGNullWindowID = 0
if globals().get("kCGScrollEventUnitLine") is None:
    kCGScrollEventUnitLine = 1
_FLAG_COMMAND = kCGEventFlagMaskCommand if kCGEventFlagMaskCommand is not None else 0x100000
_FLAG_SHIFT = kCGEventFlagMaskShift if kCGEventFlagMaskShift is not None else 0x20000
_FLAG_ALTERNATE = kCGEventFlagMaskAlternate if kCGEventFlagMaskAlternate is not None else 0x80000
_FLAG_CONTROL = kCGEventFlagMaskControl if kCGEventFlagMaskControl is not None else 0x40000

_UNAVAILABLE = (
    "error: desktop_control unavailable on this machine: {err} (requires macOS with "
    "pyobjc-framework-Quartz and pyobjc-framework-ApplicationServices installed — "
    "`pip install -e .[desktop]`)"
)
_PERMISSION_GUIDANCE = (
    "aanya needs Accessibility permission: open System Settings > Privacy & Security > "
    "Accessibility and enable the app that runs aanya (e.g. Terminal / the Python host — "
    "likely 'Python' or your terminal app), then try again. Changes apply immediately."
)
_SECURE_INPUT_ERROR = (
    "error: secure input is active (the human is typing a password or sudo prompt) — "
    "aanya must not type here; ask the user to type it themselves."
)
_LOCKED_ERROR = "error: the screen is locked — can't operate the Mac until it's unlocked."
_SECURE_FIELD_ERROR = (
    "error: that element is a password field (AXSecureTextField) — aanya never types into "
    "password fields; ask the user to enter it themselves."
)

# --------------------------------------------------------------------------
# Keycodes — the standard HIToolbox virtual keycodes (kVK_*). Stable public
# constants; the kVK_ names aren't importable from Quartz in this PyObjC.
# --------------------------------------------------------------------------

VIRTUAL_KEYCODES: dict[str, int] = {
    "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05, "z": 0x06,
    "x": 0x07, "c": 0x08, "v": 0x09, "b": 0x0B, "q": 0x0C, "w": 0x0D, "e": 0x0E,
    "r": 0x0F, "y": 0x10, "t": 0x11, "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15,
    "6": 0x16, "5": 0x17, "=": 0x18, "9": 0x19, "7": 0x1A, "-": 0x1B, "8": 0x1C,
    "0": 0x1D, "]": 0x1E, "o": 0x1F, "u": 0x20, "[": 0x21, "i": 0x22, "p": 0x23,
    "return": 0x24, "l": 0x25, "j": 0x26, "'": 0x27, "k": 0x28, ";": 0x29,
    "\\": 0x2A, ",": 0x2B, "/": 0x2C, "n": 0x2D, "m": 0x2E, ".": 0x2F, "tab": 0x30,
    "space": 0x31, "`": 0x32, "delete": 0x33, "escape": 0x35, "command": 0x37,
    "shift": 0x38, "capslock": 0x39, "option": 0x3A, "control": 0x3B,
    "rightshift": 0x3C, "rightoption": 0x3D, "rightcontrol": 0x3E, "f17": 0x40,
    "volumeup": 0x48, "volumedown": 0x49, "mute": 0x4A, "f18": 0x4F, "f19": 0x50,
    "f20": 0x5A, "f5": 0x60, "f6": 0x61, "f7": 0x62, "f3": 0x63, "f8": 0x64,
    "f9": 0x65, "f11": 0x67, "f13": 0x69, "f16": 0x6A, "f14": 0x6B, "f10": 0x6D,
    "f12": 0x6F, "f15": 0x71, "help": 0x72, "home": 0x73, "pageup": 0x74,
    "forwarddelete": 0x75, "f4": 0x76, "end": 0x77, "f2": 0x78, "pagedown": 0x79,
    "f1": 0x7A, "left": 0x7B, "right": 0x7C, "down": 0x7D, "up": 0x7E,
}

# Spoken/typed aliases -> canonical VIRTUAL_KEYCODES name.
_KEY_ALIASES: dict[str, str] = {
    "enter": "return", "ret": "return", "spacebar": "space", "esc": "escape",
    "backspace": "delete", "del": "forwarddelete", "forward-delete": "forwarddelete",
    "forward_delete": "forwarddelete", "fwddelete": "forwarddelete",
    "page-up": "pageup", "page_up": "pageup", "pgup": "pageup",
    "page-down": "pagedown", "page_down": "pagedown", "pgdn": "pagedown",
    "arrowup": "up", "uparrow": "up", "arrow-up": "up", "arrowdown": "down",
    "downarrow": "down", "arrow-down": "down", "arrowleft": "left", "leftarrow": "left",
    "arrow-left": "left", "arrowright": "right", "rightarrow": "right",
    "arrow-right": "right", "caps-lock": "capslock", "caps_lock": "capslock",
    "cmd": "command", "meta": "command", "super": "command", "opt": "option",
    "alt": "option", "ctrl": "control", "minus": "-", "equals": "=",
    "equal": "=", "comma": ",", "period": ".", "dot": ".", "slash": "/",
    "backslash": "\\", "semicolon": ";", "quote": "'", "apostrophe": "'",
    "backtick": "`", "grave": "`", "lbracket": "[", "rbracket": "]",
    "volume-up": "volumeup", "volume_up": "volumeup", "volume-down": "volumedown",
    "volume_down": "volumedown", "power": "power",
}

# Modifier words -> event flag.
_MODIFIERS: dict[str, int] = {
    "cmd": _FLAG_COMMAND, "command": _FLAG_COMMAND, "meta": _FLAG_COMMAND,
    "super": _FLAG_COMMAND, "win": _FLAG_COMMAND,
    "shift": _FLAG_SHIFT,
    "opt": _FLAG_ALTERNATE, "option": _FLAG_ALTERNATE, "alt": _FLAG_ALTERNATE,
    "ctrl": _FLAG_CONTROL, "control": _FLAG_CONTROL,
}
_MODIFIER_CANON: dict[int, str] = {
    _FLAG_COMMAND: "cmd", _FLAG_SHIFT: "shift", _FLAG_ALTERNATE: "opt", _FLAG_CONTROL: "ctrl",
}

# Combos that quit/force-quit/lock/power the machine. Refused without confirm=true.
_DANGEROUS_COMBOS: dict[tuple[frozenset[str], str], str] = {
    (frozenset({"cmd", "opt"}), "escape"): "force-quit dialog (cmd+opt+esc)",
    (frozenset({"cmd", "shift", "opt"}), "q"): "immediate log out (cmd+shift+opt+q)",
    (frozenset({"cmd", "ctrl"}), "q"): "lock screen (ctrl+cmd+q)",
}

_ROLE_TRUNCATE = 100
# Electron/Chromium apps (Slack, VS Code/Cursor, Zoom, Discord, Teams) nest
# their window content DEEP — measured: Slack shows 3 buttons at depth 8 but 11
# at depth 16, because the real UI sits below depth 8. Native apps are shallow
# and unaffected, so a deeper default only helps. find_element only returns the
# ONE match (not the whole tree), so its depth can be generous cheaply; read_ui_
# tree returns everything, so its item cap is what bounds output size.
_TREE_DEPTH_DEFAULT = 16
_TREE_ITEMS_DEFAULT = 400
_FIND_DEPTH = 20
_FIND_ITEMS = 4000
_CLICK_SETTLE_S = 0.02
_LAUNCH_WAIT_S = 6.0

_VISION_CLICK_PROMPT = (
    "You are locating a UI target on a screenshot of the user's Mac screen so it can be "
    "clicked. Target: {description}\n\n"
    "Reply with ONLY a JSON object, nothing else. If you can clearly see the target, reply "
    '{{"x": <fraction>, "y": <fraction>, "note": "<what the click will land on>"}} where x and '
    "y are the CENTER of the target as NORMALIZED fractions between 0 and 1 of the image's "
    "width and height (0,0 is the TOP-LEFT corner, 1,1 the bottom-right). Do NOT reply in "
    "pixels. If the target is not visible or ambiguous, reply "
    '{{"error": "<why you cannot locate it>"}}.'
)


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def _json_dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _truncate(value, limit: int = _ROLE_TRUNCATE):
    if value is None:
        return None
    s = value if isinstance(value, str) else str(value)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _normalize_key_name(name: str) -> str:
    n = (name or "").strip().lower()
    n = _KEY_ALIASES.get(n, n)
    # "F1".."F20" and plain single characters are already canonical.
    return n


def _parse_keys(combo: str):
    """Parse 'cmd+shift+p' -> (keycode, flags, canonical_combo, modifiers:set, key:str).

    Returns an 'error: ...' string when a key/modifier is unknown. The key
    part is looked up in VIRTUAL_KEYCODES (case-insensitive) after alias
    normalization; a modifier given alone ('cmd') is pressed as a key itself.
    """
    raw = (combo or "").strip()
    if not raw:
        return "error: keys is required (e.g. 'cmd+s', 'cmd+shift+p', 'return')."
    # 'cmd++' means cmd + the plus key; keep the literal '+' as a key token.
    raw = raw.replace("++", "+plus").replace(" ", "")
    parts = [p for p in raw.split("+") if p != ""]
    if not parts:
        parts = ["plus"] if "+" in combo else []
    if not parts:
        return f"error: could not parse keys {combo!r}."
    flags = 0
    mods: set[str] = set()
    key_name: str | None = None
    for i, part in enumerate(parts):
        low = part.lower()
        is_last = i == len(parts) - 1
        if low in _MODIFIERS and not (is_last and key_name is None and len(parts) == 1):
            flags |= _MODIFIERS[low]
            mods.add(_MODIFIER_CANON[_MODIFIERS[low]])
            continue
        if key_name is not None:
            return f"error: keys {combo!r} names more than one non-modifier key ({key_name!r} and {part!r})."
        if low in ("plus", "+"):
            # '+' is shift + the '=' key.
            key_name = "="
            flags |= _FLAG_SHIFT
            mods.add("shift")
            continue
        key_name = _normalize_key_name(part)
    if key_name is None:
        # e.g. "cmd+shift" — press the LAST modifier as the key, keep others as flags.
        last = parts[-1].lower()
        canon = _normalize_key_name(last)
        flags &= ~_MODIFIERS[last]
        mods.discard(_MODIFIER_CANON[_MODIFIERS[last]])
        key_name = canon
    if key_name == "power":
        return "error: the power key cannot be posted as a keyboard event."
    if key_name not in VIRTUAL_KEYCODES:
        if len(key_name) == 1 and key_name.isprintable():
            return (
                f"error: no virtual keycode for {key_name!r}; use type_text for arbitrary "
                "characters, or a shortcut built from a-z, 0-9 and punctuation."
            )
        return (
            f"error: unknown key {key_name!r} in {combo!r}. Known: modifiers cmd/shift/opt/ctrl, "
            "return, tab, space, escape, delete, forward-delete, home, end, page-up, page-down, "
            "up/down/left/right, f1-f20, and single characters a-z 0-9 . , / ; ' [ ] \\ - = `."
        )
    canonical = "+".join(sorted(mods, key=["cmd", "ctrl", "opt", "shift"].index) + [key_name])
    return VIRTUAL_KEYCODES[key_name], flags, canonical, mods, key_name


def _is_dangerous_combo(mods: set[str], key: str) -> str | None:
    if key == "power" or "power" in mods:
        return "power key"
    return _DANGEROUS_COMBOS.get((frozenset(mods), key))


def _key_produces_character(mods: set[str], key: str) -> bool:
    """A modifier-less printable key would type a character (into a password field
    if secure input is on); shortcuts like cmd+c do not."""
    if mods - {"shift"}:
        return False
    return len(key) == 1 or key in ("space", "return", "tab")


def _extract_json(text: str) -> dict | None:
    """First {...} block in `text` that parses as a JSON object, else None."""
    raw = (text or "").strip()
    if not raw:
        return None
    candidates = []
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if m:
        candidates.append(m.group(0))
        # Also try the tightest first-object match, for prose containing 2 braces.
        m2 = re.search(r"\{[^{}]*\}", raw, re.DOTALL)
        if m2:
            candidates.append(m2.group(0))
    candidates.append(raw)
    for cand in candidates:
        try:
            data = json.loads(cand)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _fraction_to_points(fx: float, fy: float, bounds: tuple[float, float, float, float]) -> tuple[float, float]:
    """Map normalized (0..1) screenshot fractions to global points on the main
    display (bounds = x, y, width, height in points). Scale-agnostic."""
    bx, by, bw, bh = bounds
    fx = min(max(float(fx), 0.0), 1.0)
    fy = min(max(float(fy), 0.0), 1.0)
    return round(bx + fx * bw, 1), round(by + fy * bh, 1)


def _parse_element_id(element_id: str) -> list[int] | str:
    s = (element_id or "").strip()
    if not s:
        return "error: element_id is required."
    try:
        parts = [int(p) for p in s.split(".")]
    except ValueError:
        return f"error: invalid element_id {element_id!r} — expected a dotted index path like '0.3.1' from read_ui_tree/find_element."
    if not parts or parts[0] != 0 or any(p < 0 for p in parts):
        return f"error: invalid element_id {element_id!r} — ids start at the window root '0' (e.g. '0.3.1')."
    return parts


def _norm_role(role) -> str:
    r = (role or "").strip().lower()
    return r[2:] if r.startswith("ax") else r


def _unpack_ax_value(value):
    """AXValue (CGPoint/CGSize) -> (a, b) floats, or None."""
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return float(value[0]), float(value[1])
    if AXValueGetValue is not None:
        for typ in (kAXValueCGPointType, kAXValueCGSizeType):
            if typ is None:
                continue
            try:
                ok, unpacked = AXValueGetValue(value, typ, None)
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
    m = re.search(r"(?:x|w)[:=]\s*(-?[\d.]+)\s+(?:y|h)[:=]\s*(-?[\d.]+)", repr(value))
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


# --------------------------------------------------------------------------
# Platform seams (monkeypatched in tests)
# --------------------------------------------------------------------------


def _is_trusted() -> bool:
    try:
        return bool(AXIsProcessTrusted())
    except Exception:
        return False


_SECURE_INPUT_LIBS = (
    "/System/Library/Frameworks/Carbon.framework/Frameworks/HIToolbox.framework/HIToolbox",
    "/System/Library/Frameworks/Carbon.framework/Carbon",
    "/System/Library/Frameworks/ApplicationServices.framework/Frameworks/HIServices.framework/HIServices",
)


def _secure_input_active() -> bool:
    """IsSecureEventInputEnabled() isn't exposed by PyObjC — load it via ctypes.
    On this macOS the symbol lives in HIToolbox (Carbon); the other paths are
    fallbacks. Any failure means 'unknown', reported as False."""
    for path in _SECURE_INPUT_LIBS:
        try:
            lib = ctypes.cdll.LoadLibrary(path)
            fn = lib.IsSecureEventInputEnabled
            fn.restype = ctypes.c_bool
            return bool(fn())
        except Exception:
            continue
    return False


def _session_locked() -> bool:
    try:
        if CGSessionCopyCurrentDictionary is None:
            return False
        info = CGSessionCopyCurrentDictionary()
        if not info:
            return False
        return bool(info.get("CGSSessionScreenIsLocked", False))
    except Exception:
        return False


def _screen_recording_ok() -> bool:
    try:
        return bool(CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def _app_info(app) -> dict:
    return {
        "name": app.localizedName(),
        "pid": int(app.processIdentifier()),
        "bundle_id": app.bundleIdentifier(),
    }


def _frontmost_app() -> dict | None:
    try:
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return _app_info(app) if app is not None else None
    except Exception:
        return None


def _running_apps() -> list[dict]:
    try:
        apps = NSWorkspace.sharedWorkspace().runningApplications()
    except Exception:
        return []
    out = []
    for a in apps:
        try:
            if a.activationPolicy() != NSApplicationActivationPolicyRegular:
                continue
            out.append(_app_info(a))
        except Exception:
            continue
    return sorted(out, key=lambda d: (d["name"] or "").lower())


def _activate_pid(pid: int) -> bool:
    try:
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
        if app is None:
            return False
        return bool(app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps))
    except Exception:
        return False


def _activate_via_applescript(name: str | None, bundle_id: str | None = None) -> bool:
    """`tell application ... to activate` — the fallback when NSRunningApplication
    won't activate an app. Tries the display name, then the bundle id."""
    targets = []
    if name:
        targets.append(f'tell application "{name}" to activate')
    if bundle_id:
        targets.append(f'tell application id "{bundle_id}" to activate')
    for script in targets:
        try:
            r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=8)
            if r.returncode == 0:
                return True
        except Exception:
            continue
    return False


def _launch_app(name: str) -> bool:
    """Start an app WITHOUT bringing it to the front (`open -g`): aanya works in
    the background and must not pull the user out of what they are doing.
    Reading it (AX) needs no focus; activate_app is the explicit step when a
    keystroke or click really needs the app frontmost."""
    try:
        proc = subprocess.run(["open", "-g", "-a", name], capture_output=True, text=True, timeout=20)
        if proc.returncode == 0:
            return True
    except Exception:
        pass
    from .. import macos_focus

    try:
        with macos_focus.user_keeps_focus(culprit=lambda pid: macos_focus.pid_name(pid).lower() == name.lower()):
            return bool(NSWorkspace.sharedWorkspace().launchApplication_(name))
    except Exception:
        return False


def _app_element(pid: int):
    return AXUIElementCreateApplication(int(pid))


# Apps whose accessibility tree we've already asked to build this process.
_ax_enabled_pids: set[int] = set()


def _ensure_ax_enabled(pid: int, app_el) -> None:
    """Turn on an app's accessibility tree if it hasn't been already.

    Electron/Chromium apps (Slack, VS Code / Cursor, Zoom, Discord, Teams,
    Notion) build NO accessibility tree for their window CONTENT until an
    assistive technology asks for it — until then only the menu bar is exposed
    and the window looks empty to AX, so every interaction wrongly falls back to
    vision. The documented trigger is setting AXManualAccessibility=true on the
    application element (this is exactly what VoiceOver does). Best-effort and
    ONE-TIME per app per process (with a brief settle only on that first enable
    so Chromium can build the tree); native apps ignore the attribute, so this
    only ever helps. AXEnhancedUserInterface is tried too but is unsupported on
    many app elements — its failure is expected and harmless.
    """
    if pid in _ax_enabled_pids:
        return
    _ax_enabled_pids.add(pid)
    enabled = False
    for attr in ("AXManualAccessibility", "AXEnhancedUserInterface"):
        try:
            if _ax_set(app_el, attr, True) == kAXErrorSuccess:
                enabled = True
        except Exception:
            pass
    if enabled:
        time.sleep(0.4)  # give Chromium a moment to build the content tree


def _ax_attr(el, name, default=None):
    try:
        err, value = AXUIElementCopyAttributeValue(el, name, None)
    except Exception:
        return default
    if err != kAXErrorSuccess or value is None:
        return default
    return value


def _ax_actions(el) -> list[str]:
    if AXUIElementCopyActionNames is None:
        return []
    try:
        err, names = AXUIElementCopyActionNames(el, None)
    except Exception:
        return []
    if err != kAXErrorSuccess or not names:
        return []
    return [str(n) for n in names]


def _ax_perform(el, action) -> int:
    try:
        return int(AXUIElementPerformAction(el, action))
    except Exception:
        return int(kAXErrorFailure) if kAXErrorFailure is not None else -25200


def _ax_set(el, attr, value) -> int:
    try:
        return int(AXUIElementSetAttributeValue(el, attr, value))
    except Exception:
        return int(kAXErrorFailure) if kAXErrorFailure is not None else -25200


def _main_display_bounds() -> tuple[float, float, float, float]:
    r = CGDisplayBounds(CGMainDisplayID())
    return float(r.origin.x), float(r.origin.y), float(r.size.width), float(r.size.height)


def _event_source():
    try:
        if CGEventSourceCreate is not None:
            return CGEventSourceCreate(kCGEventSourceStateHIDSystemState)
    except Exception:
        pass
    return None


def _post_mouse(x: float, y: float, kind, button, click_state: int = 1) -> None:
    ev = CGEventCreateMouseEvent(None, kind, (float(x), float(y)), button)
    if click_state > 1 and CGEventSetIntegerValueField is not None and kCGMouseEventClickState is not None:
        CGEventSetIntegerValueField(ev, kCGMouseEventClickState, int(click_state))
    CGEventPost(kCGHIDEventTap, ev)


def _post_mouse_to_pid(pid: int, x: float, y: float, kind, button, click_state: int = 1) -> None:
    """Same as _post_mouse but targets a specific process (no focus steal via HID tap)."""
    ev = CGEventCreateMouseEvent(None, kind, (float(x), float(y)), button)
    if click_state > 1 and CGEventSetIntegerValueField is not None and kCGMouseEventClickState is not None:
        CGEventSetIntegerValueField(ev, kCGMouseEventClickState, int(click_state))
    CGEventPostToPid(int(pid), ev)


def _post_key_down(keycode: int, flags: int = 0, source=None) -> None:
    ev = CGEventCreateKeyboardEvent(source, int(keycode), True)
    if flags:
        CGEventSetFlags(ev, int(flags))
    CGEventPost(kCGHIDEventTap, ev)


def _post_key_up(keycode: int, flags: int = 0, source=None) -> None:
    ev = CGEventCreateKeyboardEvent(source, int(keycode), False)
    if flags:
        CGEventSetFlags(ev, int(flags))
    CGEventPost(kCGHIDEventTap, ev)


def _post_key_down_to_pid(pid: int, keycode: int, flags: int = 0, source=None) -> None:
    ev = CGEventCreateKeyboardEvent(source, int(keycode), True)
    if flags:
        CGEventSetFlags(ev, int(flags))
    CGEventPostToPid(int(pid), ev)


def _post_key_up_to_pid(pid: int, keycode: int, flags: int = 0, source=None) -> None:
    ev = CGEventCreateKeyboardEvent(source, int(keycode), False)
    if flags:
        CGEventSetFlags(ev, int(flags))
    CGEventPostToPid(int(pid), ev)


def _post_unicode(text: str, source=None) -> None:
    """Type a short run of characters via the unicode-string keyboard event
    (keycode 0) — how text input works regardless of keyboard layout."""
    down = CGEventCreateKeyboardEvent(source, 0, True)
    CGEventKeyboardSetUnicodeString(down, len(text), text)
    CGEventPost(kCGHIDEventTap, down)
    up = CGEventCreateKeyboardEvent(source, 0, False)
    CGEventKeyboardSetUnicodeString(up, len(text), text)
    CGEventPost(kCGHIDEventTap, up)


def _post_unicode_to_pid(pid: int, text: str, source=None) -> None:
    down = CGEventCreateKeyboardEvent(source, 0, True)
    CGEventKeyboardSetUnicodeString(down, len(text), text)
    CGEventPostToPid(int(pid), down)
    up = CGEventCreateKeyboardEvent(source, 0, False)
    CGEventKeyboardSetUnicodeString(up, len(text), text)
    CGEventPostToPid(int(pid), up)


def _type_via_events(text: str) -> int:
    """Type `text`; newlines/tabs go as their real keycodes. Returns chars typed."""
    src = _event_source()
    count = 0
    for ch in text:
        if ch in ("\n", "\r"):
            _post_key_down(VIRTUAL_KEYCODES["return"], 0, src)
            _post_key_up(VIRTUAL_KEYCODES["return"], 0, src)
        elif ch == "\t":
            _post_key_down(VIRTUAL_KEYCODES["tab"], 0, src)
            _post_key_up(VIRTUAL_KEYCODES["tab"], 0, src)
        else:
            _post_unicode(ch, src)
        count += 1
        time.sleep(0.004)
    return count


def _type_via_events_to_pid(pid: int, text: str) -> int:
    """Like _type_via_events but posts each keystroke to `pid` (background apps)."""
    src = _event_source()
    count = 0
    for ch in text:
        if ch in ("\n", "\r"):
            _post_key_down_to_pid(pid, VIRTUAL_KEYCODES["return"], 0, src)
            _post_key_up_to_pid(pid, VIRTUAL_KEYCODES["return"], 0, src)
        elif ch == "\t":
            _post_key_down_to_pid(pid, VIRTUAL_KEYCODES["tab"], 0, src)
            _post_key_up_to_pid(pid, VIRTUAL_KEYCODES["tab"], 0, src)
        else:
            _post_unicode_to_pid(pid, ch, src)
        count += 1
        time.sleep(0.004)
    return count


def _post_scroll(delta_y: int, x: float | None = None, y: float | None = None) -> None:
    if x is not None and y is not None:
        _post_mouse(x, y, kCGEventMouseMoved, kCGMouseButtonLeft)
    ev = CGEventCreateScrollWheelEvent(None, kCGScrollEventUnitLine, 1, int(delta_y))
    if x is not None and y is not None:
        CGEventSetLocation(ev, (float(x), float(y)))
    CGEventPost(kCGHIDEventTap, ev)


def _click_points(x: float, y: float, button: str = "left", clicks: int = 1) -> None:
    down, up, btn = (
        (kCGEventRightMouseDown, kCGEventRightMouseUp, kCGMouseButtonRight)
        if button == "right"
        else (kCGEventLeftMouseDown, kCGEventLeftMouseUp, kCGMouseButtonLeft)
    )
    _post_mouse(x, y, kCGEventMouseMoved, btn)
    time.sleep(_CLICK_SETTLE_S)
    for i in range(1, max(1, int(clicks)) + 1):
        _post_mouse(x, y, down, btn, click_state=i)
        time.sleep(_CLICK_SETTLE_S)
        _post_mouse(x, y, up, btn, click_state=i)
        time.sleep(_CLICK_SETTLE_S)


def _click_points_to_pid(pid: int, x: float, y: float, button: str = "left", clicks: int = 1) -> None:
    """Mirror of _click_points posting each event to `pid` instead of the HID tap."""
    down, up, btn = (
        (kCGEventRightMouseDown, kCGEventRightMouseUp, kCGMouseButtonRight)
        if button == "right"
        else (kCGEventLeftMouseDown, kCGEventLeftMouseUp, kCGMouseButtonLeft)
    )
    _post_mouse_to_pid(pid, x, y, kCGEventMouseMoved, btn)
    time.sleep(_CLICK_SETTLE_S)
    for i in range(1, max(1, int(clicks)) + 1):
        _post_mouse_to_pid(pid, x, y, down, btn, click_state=i)
        time.sleep(_CLICK_SETTLE_S)
        _post_mouse_to_pid(pid, x, y, up, btn, click_state=i)
        time.sleep(_CLICK_SETTLE_S)


def _capture_window_screenshot(window_id: int, path: str) -> str | None:
    """Capture one CG window (by window number) to `path`. None on success, error string on failure.
    Never activates the window. Uses screencapture -l<id> -o -x (no shadow, no shutter)."""
    try:
        proc = subprocess.run(
            ["screencapture", f"-l{int(window_id)}", "-o", "-x", path],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return "error: window capture timed out."
    except Exception as exc:
        return f"error: window capture failed: {exc}"
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        stderr = (proc.stderr or "").strip().lower()
        if "could not create image" in stderr or "not authorized" in stderr:
            return (
                "error: look_at_window needs Screen Recording permission — open System Settings > "
                "Privacy & Security > Screen Recording and enable the app that runs aanya, then try again."
            )
        return "error: window capture produced no image."
    return None


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------


def _require_frameworks() -> str | None:
    if not _FRAMEWORKS_AVAILABLE:
        return _UNAVAILABLE.format(err=_FRAMEWORKS_ERROR)
    return None


def _require_trusted() -> str | None:
    if _is_trusted():
        return None
    return "error: Accessibility permission not granted. " + _PERMISSION_GUIDANCE


def _screen_lock_guard() -> str | None:
    return _LOCKED_ERROR if _session_locked() else None


def _input_guards() -> str | None:
    """Everything that must hold before ANY input event is posted."""
    return _require_frameworks() or _require_trusted() or _screen_lock_guard()


# --------------------------------------------------------------------------
# AX tree helpers
# --------------------------------------------------------------------------


def _ax_frame(el) -> tuple[float, float, float, float] | None:
    pos = _unpack_ax_value(_ax_attr(el, kAXPositionAttribute))
    size = _unpack_ax_value(_ax_attr(el, kAXSizeAttribute))
    if pos is None or size is None:
        return None
    return pos[0], pos[1], size[0], size[1]


def _ax_point(el) -> tuple[float, float] | None:
    """Center of the element in global points, or None if it has no frame."""
    frame = _ax_frame(el)
    if frame is None:
        return None
    x, y, w, h = frame
    return round(x + w / 2.0, 1), round(y + h / 2.0, 1)


def _ax_children(el) -> list:
    kids = _ax_attr(el, kAXChildrenAttribute)
    if not kids:
        return []
    try:
        return list(kids)
    except TypeError:
        return []


def _element_info(el, node_id: str) -> dict | None:
    role = _ax_attr(el, kAXRoleAttribute)
    if not role:
        return None
    info: dict = {"id": node_id, "role": str(role)}
    sub = _ax_attr(el, kAXSubroleAttribute)
    if sub:
        info["subrole"] = str(sub)
    title = _ax_attr(el, kAXTitleAttribute)
    if title:
        info["title"] = _truncate(title)
    desc = _ax_attr(el, kAXDescriptionAttribute)
    if desc:
        info["description"] = _truncate(desc)
    value = _ax_attr(el, kAXValueAttribute)
    if value is not None and str(value) != "":
        if isinstance(value, (int, float, bool)) or (isinstance(value, str)):
            info["value"] = _truncate(value)
        else:
            unpacked = _unpack_ax_value(value)
            info["value"] = list(unpacked) if unpacked else _truncate(value)
    enabled = _ax_attr(el, kAXEnabledAttribute)
    if enabled is not None:
        info["enabled"] = bool(enabled)
    frame = _ax_frame(el)
    if frame is not None:
        info["position"] = [frame[0], frame[1]]
        info["size"] = [frame[2], frame[3]]
    return info


def _resolve_app(app_name: str | None) -> dict | str:
    """Running-app dict for `app_name` (case-insensitive exact, then substring),
    or the frontmost app when None. Error string when not found."""
    if not app_name:
        app = _frontmost_app()
        return app if app else "error: could not determine the frontmost app."
    want = app_name.strip().lower()
    apps = _running_apps()
    for a in apps:
        if (a.get("name") or "").lower() == want or (a.get("bundle_id") or "").lower() == want:
            return a
    partial = [a for a in apps if want in (a.get("name") or "").lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(a["name"] for a in partial)
        return f"error: app name {app_name!r} is ambiguous — matches: {names}. Be more specific."
    running = ", ".join(a["name"] for a in apps) or "(none)"
    return f"error: no running app named {app_name!r}. Running apps: {running}. Use launch_app to start it."


def _select_ax_window(app_el, app=None, window_title=None, for_action_desc=""):
    """Pick which AX window of `app_el` to use. Never activates the app.

    With no window_title: focused window else first window else the app element
    itself (existing behavior). With window_title: case-insensitive substring
    match on kAXTitleAttribute — exactly one match required.
    """
    wins_raw = _ax_attr(app_el, kAXWindowsAttribute) or []
    try:
        wins = list(wins_raw)
    except TypeError:
        wins = []
    if not window_title:
        win = _ax_attr(app_el, kAXFocusedWindowAttribute)
        if win is None and wins:
            try:
                win = wins[0]
            except (TypeError, IndexError):
                win = None
        return win if win is not None else app_el

    want = str(window_title).strip().lower()
    matches: list[tuple] = []
    titles: list[str] = []
    for w in wins:
        title = _ax_attr(w, kAXTitleAttribute)
        title_s = "" if title is None else str(title)
        titles.append(title_s or "(untitled)")
        if want in title_s.lower():
            matches.append((w, title_s))
    app_label = (app or {}).get("name") if isinstance(app, dict) else (app or "app")
    action_bit = f" for {for_action_desc}" if for_action_desc else ""
    if len(matches) == 1:
        return matches[0][0]
    if len(matches) > 1:
        listed = ", ".join(repr(t or "(untitled)") for _, t in matches)
        return (
            f"error: window_title {window_title!r} is ambiguous in {app_label}{action_bit} — "
            f"matches: {listed}. Pass a more specific window_title."
        )
    if not titles:
        return f"error: {app_label} has no windows{action_bit}."
    return (
        f"error: no window of {app_label} matches window_title {window_title!r}{action_bit}. "
        f"Window titles: {', '.join(repr(t) for t in titles)}."
    )


def _root_window(app_el, window_title=None, app=None):
    """Focused window of the app, else its first window, else the app element itself.

    AX reads never activate a background app — picking the focused window here
    is only a selection among windows the app already exposes; it does not
    bring the app forward. Pass window_title to target a specific window by
    case-insensitive title substring instead.
    """
    return _select_ax_window(app_el, app=app, window_title=window_title)


def _walk_tree(root, max_depth: int, max_items: int) -> tuple[list[dict], dict]:
    """Pre-order walk. Returns (nodes, id -> element). Root has id '0'."""
    nodes: list[dict] = []
    elements: dict = {}

    def visit(el, node_id: str, depth: int) -> None:
        if len(nodes) >= max_items:
            return
        info = _element_info(el, node_id)
        if info is None:
            return  # skip roleless elements (and their subtrees)
        nodes.append(info)
        elements[node_id] = el
        if depth >= max_depth:
            return
        for i, child in enumerate(_ax_children(el)):
            if len(nodes) >= max_items:
                return
            visit(child, f"{node_id}.{i}", depth + 1)

    visit(root, "0", 0)
    return nodes, elements


# The element map from the most recent tree read, per app. An element id is a
# child-index PATH, and the old resolver re-walked that path from whatever
# window was focused at CLICK time. Zoom opens new windows/panels mid-task, so
# the focused window changed between read_ui_tree and click_element and the
# path resolved against the wrong window ("node 0.7 has only 5 children" — three
# wasted turns in a real run). Now ids resolve against the very elements the read
# returned (live AXUIElement refs), then the SAME window the tree was read from,
# and only lastly the current focused window.
_last_tree: dict[int, dict] = {}


def _remember_tree(pid: int, root, elements: dict) -> None:
    _last_tree[int(pid)] = {"window": root, "elements": dict(elements)}


def _resolve_from_cache(pid: int, element_id: str):
    """The element for `element_id` from the last read of this app, if it is
    still alive; else None."""
    cached = _last_tree.get(int(pid))
    if not cached:
        return None
    eid = element_id.strip()
    el = cached["elements"].get(eid)
    if el is not None and _ax_attr(el, kAXRoleAttribute):
        return el  # still a live element
    # path against the window the tree was read from (not the focused one)
    r = _resolve_element_id(cached["window"], element_id)
    return None if isinstance(r, str) else r


def _resolve_element_id(root, element_id: str):
    """Walk the child-index path from the root window. Returns element or error string."""
    path = _parse_element_id(element_id)
    if isinstance(path, str):
        return path
    el = root
    for depth, idx in enumerate(path[1:], start=1):
        kids = _ax_children(el)
        if idx >= len(kids):
            prefix = ".".join(str(p) for p in path[: depth + 1])
            return (
                f"error: element_id {element_id!r} does not resolve — node {prefix} has only "
                f"{len(kids)} children (the UI may have changed; re-run read_ui_tree)."
            )
        el = kids[idx]
    return el


def _matches(info: dict, role: str | None, title: str | None, description: str | None) -> bool:
    if role and _norm_role(info.get("role")) != _norm_role(role) and _norm_role(info.get("subrole")) != _norm_role(role):
        return False
    if title:
        hay = f"{info.get('title') or ''}\n{info.get('value') or ''}".lower()
        if title.lower() not in hay:
            return False
    if description:
        hay = f"{info.get('description') or ''}\n{info.get('title') or ''}".lower()
        if description.lower() not in hay:
            return False
    return True


def _role_summary(nodes: list[dict], limit: int = 8) -> str:
    counts: dict[str, int] = {}
    for n in nodes:
        counts[n["role"]] = counts.get(n["role"], 0) + 1
    top = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
    return ", ".join(f"{r}×{c}" for r, c in top) or "(no elements)"


def _locate_element(
    app_name: str | None = None,
    role: str | None = None,
    title: str | None = None,
    description: str | None = None,
    index: int = 0,
    element_id: str | None = None,
    window_title: str | None = None,
):
    """Shared locator. Returns (element, info_dict, app_dict) or an error string."""
    app = _resolve_app(app_name)
    if isinstance(app, str):
        return app
    app_el = _app_element(app["pid"])
    _ensure_ax_enabled(app["pid"], app_el)  # Electron/Chromium: build the content tree
    root = _root_window(app_el, window_title=window_title, app=app)
    if isinstance(root, str):
        return root
    if element_id:
        el = _resolve_from_cache(app["pid"], element_id)
        if el is None:
            el = _resolve_element_id(root, element_id)
            if isinstance(el, str):
                return el
        info = _element_info(el, element_id.strip())
        if info is None:
            return f"error: element {element_id!r} has no accessibility role (it may have disappeared)."
        return el, info, app
    if not (role or title or description):
        return "error: give at least one of role / title / description, or an element_id from read_ui_tree."
    nodes, elements = _walk_tree(root, _FIND_DEPTH, _FIND_ITEMS)
    _remember_tree(app["pid"], root, elements)
    matches = [n for n in nodes if _matches(n, role, title, description)]
    role_relaxed = False
    if not matches and role and (title or description):
        # The role guess is often wrong for a web-rendered control (a "button"
        # that's really an AXStaticText/AXGroup/AXLink). When we still have text
        # to match on, don't fail to vision — retry ignoring the role hint.
        relaxed = [n for n in nodes if _matches(n, None, title, description)]
        if relaxed:
            matches, role_relaxed = relaxed, True
    idx = int(index or 0)
    if not matches or idx >= len(matches):
        wanted = ", ".join(f"{k}={v!r}" for k, v in (("role", role), ("title", title), ("description", description)) if v)
        extra = f" (only {len(matches)} match(es) for index {idx})" if matches else ""
        return (
            f"error: element not found in {app['name']} for {wanted}{extra}. Roles present: "
            f"{_role_summary(nodes)}. Try read_ui_tree with a larger max_depth (e.g. 22) to see the "
            "real titles/roles — content in Electron/web apps is nested deep — or "
            "look_at_screen / click_where_vision_says if the app truly exposes no accessibility info."
        )
    info = matches[idx]
    if role_relaxed:
        info = dict(info)
        info["note"] = f"matched on text; its role is {info.get('role')!r}, not the {role!r} you asked for"
    return elements[info["id"]], info, app


# --------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------


def _act_permission_status(**_) -> str:
    fw = _require_frameworks()
    if fw:
        return fw
    trusted = _is_trusted()
    report = {
        "ax_trusted": trusted,
        "screen_recording": _screen_recording_ok(),
        "secure_input_active": _secure_input_active(),
        "session_locked": _session_locked(),
        "frontmost_app": _frontmost_app(),
    }
    out = _json_dump(report)
    if not trusted:
        out += "\n" + _PERMISSION_GUIDANCE
    return out


def _act_list_apps(**_) -> str:
    fw = _require_frameworks()
    if fw:
        return fw
    return _json_dump(_running_apps())


def _act_get_frontmost_app(**_) -> str:
    fw = _require_frameworks()
    if fw:
        return fw
    app = _frontmost_app()
    return _json_dump(app) if app else "error: could not determine the frontmost app."


def _windows_via_cg(app_name: str | None) -> list[dict]:
    raw = CGWindowListCopyWindowInfo(
        kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID
    )
    want = (app_name or "").strip().lower()
    out = []
    for w in raw or []:
        owner = w.get(kCGWindowOwnerName)
        if not owner:
            continue
        if want and want not in str(owner).lower():
            continue
        b = w.get(kCGWindowBounds) or {}
        out.append(
            {
                "app": str(owner),
                "title": w.get(kCGWindowName),
                "bounds": [float(b.get("X", 0)), float(b.get("Y", 0)), float(b.get("Width", 0)), float(b.get("Height", 0))],
                "layer": int(w.get(kCGWindowLayer, 0)),
                "id": int(w.get(kCGWindowNumber, 0) or 0),
                "pid": int(w.get(kCGWindowOwnerPID, 0) or 0),
            }
        )
    return out


def _find_cg_window(app_name=None, window_id=None, window_title=None, pid=None) -> dict | str:
    """Resolve ONE on-screen CG window. Returns a dict with id/pid/app/title/bounds/layer,
    or an error string. Never activates anything."""
    all_wins = _windows_via_cg(None)
    candidates = list(all_wins)
    if app_name:
        want = str(app_name).strip().lower()
        candidates = [w for w in candidates if want in (w.get("app") or "").lower()]
    if pid is not None:
        try:
            want_pid = int(pid)
        except (TypeError, ValueError):
            return f"error: pid must be an integer, got {pid!r}."
        candidates = [w for w in candidates if w.get("pid") == want_pid]

    if window_id is not None:
        try:
            wid = int(window_id)
        except (TypeError, ValueError):
            return f"error: window_id must be an integer, got {window_id!r}."
        for w in all_wins:
            if w.get("id") == wid:
                return w
        listing = candidates if (app_name or pid is not None) else all_wins
        if listing:
            ids = ", ".join(f"id {w.get('id')} ({w.get('app')!r}: {w.get('title')!r})" for w in listing[:20])
            return f"error: no on-screen window with window_id={wid}. Candidates: {ids}."
        return f"error: no on-screen window with window_id={wid}, and no windows match the given filters."

    if window_title:
        want_t = str(window_title).strip().lower()
        candidates = [w for w in candidates if want_t in str(w.get("title") or "").lower()]

    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        listed = ", ".join(
            f"id {w.get('id')} {w.get('title')!r}" for w in candidates[:12]
        )
        return (
            f"error: multiple windows match — matches: {listed} — pass window_id or a more "
            "specific window_title."
        )
    # none
    if all_wins:
        sample = ", ".join(
            f"{w.get('app')!r} id {w.get('id')} {w.get('title')!r}" for w in all_wins[:12]
        )
        filters = []
        if app_name:
            filters.append(f"app_name={app_name!r}")
        if pid is not None:
            filters.append(f"pid={pid}")
        if window_title:
            filters.append(f"window_title={window_title!r}")
        filt = (" (" + ", ".join(filters) + ")") if filters else ""
        return f"error: no on-screen window matched{filt}. Running/windowed: {sample}."
    return "error: no on-screen windows found."


def _match_cg_id_for_ax_window(entry: dict, cg_wins: list[dict]) -> int | None:
    """Best-effort CG window number for an AX list_windows entry of the same app."""
    if not cg_wins:
        return None
    title = entry.get("title")
    if title:
        for cg in cg_wins:
            if (cg.get("title") or "") == title:
                return int(cg["id"])
    pos, size = entry.get("position"), entry.get("size")
    if pos and size and len(pos) >= 2 and len(size) >= 2:
        cx = float(pos[0]) + float(size[0]) / 2.0
        cy = float(pos[1]) + float(size[1]) / 2.0
        for cg in cg_wins:
            b = cg.get("bounds") or [0, 0, 0, 0]
            x, y, w, h = (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
            if x <= cx <= x + w and y <= cy <= y + h:
                return int(cg["id"])
    if len(cg_wins) == 1:
        return int(cg_wins[0]["id"])
    return None


def _act_list_windows(app_name: str | None = None, **_) -> str:
    fw = _require_frameworks()
    if fw:
        return fw
    if _is_trusted():
        apps = []
        if app_name:
            app = _resolve_app(app_name)
            if isinstance(app, str):
                return app
            apps = [app]
        else:
            apps = _running_apps()
        out = []
        for app in apps:
            app_el = _app_element(app["pid"])
            wins = _ax_attr(app_el, kAXWindowsAttribute) or []
            focused = _ax_attr(app_el, kAXFocusedWindowAttribute)
            try:
                wins = list(wins)
            except TypeError:
                wins = []
            cg_wins = _windows_via_cg(app["name"])
            # Prefer same-pid CG windows when the owner name is ambiguous.
            cg_for_app = [w for w in cg_wins if w.get("pid") == app["pid"]] or cg_wins
            for i, w in enumerate(wins):
                frame = _ax_frame(w)
                entry = {"app": app["name"], "pid": app["pid"], "index": i, "title": _truncate(_ax_attr(w, kAXTitleAttribute))}
                if frame:
                    entry["position"] = [frame[0], frame[1]]
                    entry["size"] = [frame[2], frame[3]]
                if focused is not None and w == focused:
                    entry["focused"] = True
                cg_id = _match_cg_id_for_ax_window(entry, cg_for_app)
                if cg_id is not None:
                    entry["cg_window_id"] = cg_id
                out.append(entry)
        return _json_dump(out)
    wins = _windows_via_cg(app_name)
    note = (
        "note: Accessibility permission not granted, so this list comes from the window server; "
        "window titles may be unavailable without Screen Recording permission. "
    )
    return note + _json_dump(wins)


def _wait_for_app(name: str, timeout: float = _LAUNCH_WAIT_S) -> dict | None:
    deadline = time.monotonic() + timeout
    while True:
        app = _resolve_app(name)
        if isinstance(app, dict):
            return app
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


def _activate_or_launch(app_name: str | None, dry_run: bool, launch_if_missing: bool = True, resolved=None) -> str:
    fw = _require_frameworks()
    if fw:
        return fw
    if not app_name:
        return "error: app_name is required."
    app = resolved if resolved is not None else _resolve_app(app_name)
    if isinstance(app, dict):
        if dry_run:
            return f"dry run: would activate {app['name']} (pid {app['pid']}); nothing was done."
        ok = _activate_pid(app["pid"])
        if not ok:
            # AppKit's activate refuses for some apps (Zoom: "running but could not
            # be activated", three wasted turns in a real run) while AppleScript's
            # `activate` works and also raises the app's window. Try that before
            # giving up; it's what the model ended up doing by hand anyway.
            ok = _activate_via_applescript(app.get("name"), app.get("bundle_id"))
        if not ok:
            return f"error: {app['name']} is running (pid {app['pid']}) but could not be activated."
        return _json_dump({"ok": True, "action": "activated", **app})
    if "ambiguous" in app:
        return app
    if not launch_if_missing:
        return app
    if dry_run:
        return f"dry run: would launch {app_name!r} (not currently running); nothing was done."
    if not _launch_app(app_name):
        return f"error: could not launch {app_name!r} — no such application found. Check the exact app name (as shown in /Applications)."
    launched = _wait_for_app(app_name)
    if launched is None:
        return _json_dump({"ok": True, "action": "launch requested", "app": app_name, "note": "launch was accepted but the app hadn't appeared yet after a few seconds"})
    return _json_dump({"ok": True, "action": "launched", **launched})


def _act_activate_app(app_name: str | None = None, dry_run: bool = False, **_) -> str:
    return _activate_or_launch(app_name, dry_run)


def _act_launch_app(app_name: str | None = None, dry_run: bool = False, **_) -> str:
    """Make sure an app is running, in the background. A running app is left
    where it is — bringing it forward is activate_app's job, used only when a
    keystroke or click really needs it frontmost."""
    fw = _require_frameworks()
    if fw:
        return fw
    if not app_name:
        return "error: app_name is required."
    app = _resolve_app(app_name)
    if isinstance(app, dict):
        return _json_dump({"ok": True, "action": "already running (left in the background)", **app})
    return _activate_or_launch(app_name, dry_run, resolved=app)


def _act_read_ui_tree(
    app_name: str | None = None,
    max_depth: int | None = None,
    max_items: int | None = None,
    window_title: str | None = None,
    **_,
) -> str:
    err = _require_frameworks() or _require_trusted()
    if err:
        return err
    app = _resolve_app(app_name)
    if isinstance(app, str):
        return app
    depth = int(max_depth) if max_depth is not None else _TREE_DEPTH_DEFAULT
    items = int(max_items) if max_items is not None else _TREE_ITEMS_DEFAULT
    app_el = _app_element(app["pid"])
    _ensure_ax_enabled(app["pid"], app_el)  # Electron/Chromium: build the content tree
    root = _root_window(app_el, window_title=window_title, app=app)
    if isinstance(root, str):
        return root
    nodes, elements = _walk_tree(root, max(0, depth), max(1, items))
    _remember_tree(app["pid"], root, elements)
    if not nodes:
        return f"error: {app['name']} exposes no accessibility elements (no focused window, or the app doesn't support AX). Try look_at_screen."
    truncated = len(nodes) >= items
    payload = {"app": app["name"], "pid": app["pid"], "count": len(nodes), "truncated": truncated, "elements": nodes}
    if window_title:
        payload["window_title"] = window_title
    return _json_dump(payload)


def _act_find_element(
    app_name=None,
    role=None,
    title=None,
    description=None,
    index=0,
    element_id=None,
    window_title=None,
    **_,
) -> str:
    err = _require_frameworks() or _require_trusted()
    if err:
        return err
    found = _locate_element(
        app_name, role, title, description, index, element_id, window_title=window_title
    )
    if isinstance(found, str):
        return found
    el, info, app = found
    info = dict(info)
    info["app"] = app["name"]
    actions = _ax_actions(el)
    if actions:
        info["actions"] = actions
    return _json_dump(info)


def _partially_offscreen(frame, bounds) -> bool:
    if frame is None:
        return False
    x, y, w, h = frame
    bx, by, bw, bh = bounds
    return x < bx or y < by or x + w > bx + bw or y + h > by + bh


_SILENT_UNSUPPORTED_CLICK = (
    "unsupported: silent interaction not supported by this app/control — element {id} ({label}) "
    "has no AXPress action and no on-screen position. Pass activate=true to allow briefly "
    "bringing the app forward, or operate on the frontmost app."
)
_SILENT_UNSUPPORTED_TYPE = (
    "unsupported: silent typing not supported by this app/control — the field has no settable "
    "AX value and this app ignores synthetic keystrokes while it isn't the active app. Pass "
    "activate=true to allow briefly focusing the app, or ask the user to type it."
)


def _focus_stolen_note(before_pid, after_app, target_pid) -> dict:
    """Extras for a silent result when the target app became frontmost."""
    after_pid = (after_app or {}).get("pid")
    out = {"frontmost_unchanged": after_pid == before_pid}
    if after_pid == target_pid and before_pid != target_pid:
        out["focus_stolen"] = True
        out["note"] = (
            "the target app became frontmost after this silent action; aanya did not try to "
            "re-hide it"
        )
    return out


def _click_element_nonsilent(el, info, app, dry_run: bool = False) -> str:
    """Existing foreground click path (AXPress, else CG click at center)."""
    label = f"{info['role']} {info.get('title') or info.get('description') or ''!s}".strip()
    center = _ax_point(el)
    if dry_run:
        where = f" at {center}" if center else ""
        return f"dry run: would click element {info['id']} ({label}) in {app['name']}{where}; nothing was done."
    actions = _ax_actions(el)
    result = {"ok": True, "clicked": label, "id": info["id"], "app": app["name"], "coords": center}
    if kAXPressAction in actions or not actions:
        code = _ax_perform(el, kAXPressAction)
        if code == kAXErrorSuccess:
            result["method"] = "ax_press"
            return _json_dump(result)
    if center is None:
        return f"error: element {info['id']} ({label}) has no on-screen position and does not support AXPress — can't click it."
    try:
        bounds = _main_display_bounds()
        if _partially_offscreen(_ax_frame(el), bounds):
            _ax_perform(el, kAXScrollToVisibleAction)
            time.sleep(0.1)
            center = _ax_point(el) or center
            result["coords"] = center
    except Exception:
        pass
    _click_points(center[0], center[1], "left", 1)
    result["method"] = "cg_click"
    return _json_dump(result)


def _click_element_silent(el, info, app, dry_run: bool = False, activate: bool = False) -> str:
    label = f"{info['role']} {info.get('title') or info.get('description') or ''!s}".strip()
    actions = _ax_actions(el)
    center = _ax_point(el)
    has_press = kAXPressAction in actions
    front_before = _frontmost_app()
    before_pid = (front_before or {}).get("pid")

    if dry_run:
        if has_press:
            method = "ax_press_silent"
        elif center is not None:
            method = "cg_click_to_pid"
        elif activate:
            method = "activated_fallback"
        else:
            return _SILENT_UNSUPPORTED_CLICK.format(id=info["id"], label=label)
        return (
            f"dry run: would silently click element {info['id']} ({label}) in {app['name']} "
            f"via {method}; nothing was done."
        )

    if has_press:
        code = _ax_perform(el, kAXPressAction)
        if code == kAXErrorSuccess:
            result = {
                "ok": True,
                "clicked": label,
                "id": info["id"],
                "app": app["name"],
                "method": "ax_press_silent",
            }
            result.update(_focus_stolen_note(before_pid, _frontmost_app(), app["pid"]))
            return _json_dump(result)

    if center is not None:
        _click_points_to_pid(app["pid"], center[0], center[1], "left", 1)
        time.sleep(_CLICK_SETTLE_S)
        result = {
            "ok": True,
            "clicked": label,
            "id": info["id"],
            "app": app["name"],
            "method": "cg_click_to_pid",
            "coords": [center[0], center[1]],
            "note": (
                "click posted to the app's process; some apps ignore synthetic clicks or "
                "activate when not frontmost"
            ),
        }
        stolen = _focus_stolen_note(before_pid, _frontmost_app(), app["pid"])
        result.update(stolen)
        if stolen.get("focus_stolen"):
            result["note"] = (
                "click posted to the app's process; the target app became frontmost "
                "(aanya did not try to re-hide it)"
            )
        return _json_dump(result)

    if activate:
        ok = _activate_pid(app["pid"])
        if not ok:
            ok = _activate_via_applescript(app.get("name"), app.get("bundle_id"))
        if not ok:
            return f"error: {app['name']} is running (pid {app['pid']}) but could not be activated."
        time.sleep(0.15)
        out = _click_element_nonsilent(el, info, app, dry_run=False)
        if out.startswith("error:"):
            return out
        try:
            data = json.loads(out)
        except Exception:
            return out
        data["method"] = "activated_fallback"
        data["note"] = "briefly activated the target app because silent click was not possible"
        return _json_dump(data)

    return _SILENT_UNSUPPORTED_CLICK.format(id=info["id"], label=label)


def _act_click_element(
    app_name=None,
    role=None,
    title=None,
    description=None,
    index=0,
    element_id=None,
    dry_run=False,
    silent=False,
    activate=False,
    window_title=None,
    **_,
) -> str:
    silent = bool(silent)
    activate = bool(activate)
    if silent:
        err = _require_frameworks() or _require_trusted() or _screen_lock_guard()
    else:
        err = _input_guards()
    if err:
        return err
    found = _locate_element(
        app_name, role, title, description, index, element_id, window_title=window_title
    )
    if isinstance(found, str):
        return found
    el, info, app = found
    if silent:
        return _click_element_silent(el, info, app, dry_run=bool(dry_run), activate=activate)
    return _click_element_nonsilent(el, info, app, dry_run=bool(dry_run))


def _type_into_element_nonsilent(el, info, app, text: str, dry_run: bool = False) -> str:
    label = f"{info['role']} {info.get('title') or info.get('description') or ''}".strip()
    if dry_run:
        return f"dry run: would click element {info['id']} ({label}) in {app['name']} to focus it, then type {len(text)} character(s); nothing was done."
    center = _ax_point(el)
    if center is not None:
        _click_points(center[0], center[1], "left", 1)
    else:
        _ax_set(el, kAXFocusedAttribute, True)
    time.sleep(0.05)
    # Checked AFTER focusing — focusing the field is what turns secure input on.
    if _secure_input_active():
        return _SECURE_INPUT_ERROR
    typed = _type_via_events(text)
    time.sleep(0.05)
    result = {"ok": True, "typed_chars": typed, "into": label, "id": info["id"], "app": app["name"]}
    after = _ax_attr(el, kAXValueAttribute)
    if isinstance(after, str):
        result["verified"] = text in after
        result["value_now"] = _truncate(after)
    return _json_dump(result)


def _ax_set_retryable(code: int) -> bool:
    retryable = {
        c
        for c in (
            kAXErrorAttributeUnsupported,
            kAXErrorCannotComplete,
            kAXErrorFailure,
            kAXErrorActionUnsupported,
            kAXErrorIllegalArgument,
        )
        if c is not None
    }
    return code in retryable


def _type_into_element_silent(el, info, app, text: str, dry_run: bool = False, activate: bool = False) -> str:
    label = f"{info['role']} {info.get('title') or info.get('description') or ''}".strip()
    front_before = _frontmost_app()
    before_pid = (front_before or {}).get("pid")

    if dry_run:
        return (
            f"dry run: would silently type {len(text)} character(s) into element {info['id']} "
            f"({label}) in {app['name']} via ax_set_value (preferred) or keys_to_pid; nothing was done."
        )

    # Attempt 1 — AX value set (works on background windows).
    code = _ax_set(el, kAXValueAttribute, text)
    if code == kAXErrorSuccess:
        after = _ax_attr(el, kAXValueAttribute)
        if not isinstance(after, str) or text in after:
            result = {
                "ok": True,
                "typed_chars": len(text),
                "into": label,
                "id": info["id"],
                "app": app["name"],
                "method": "ax_set_value",
                "frontmost_unchanged": True,
            }
            if isinstance(after, str):
                result["verified"] = True
                result["value_now"] = _truncate(after)
            return _json_dump(result)
        # set claimed success but value doesn't contain text — fall through

    # Attempt 2 — synthetic keystrokes to the pid (only on unsupported-style AX errors,
    # or when set "succeeded" but verification failed).
    if code == kAXErrorSuccess or _ax_set_retryable(code):
        _type_via_events_to_pid(app["pid"], text)
        time.sleep(0.05)
        after = _ax_attr(el, kAXValueAttribute)
        if isinstance(after, str) and text in after:
            result = {
                "ok": True,
                "typed_chars": len(text),
                "into": label,
                "id": info["id"],
                "app": app["name"],
                "method": "keys_to_pid",
                "verified": True,
                "value_now": _truncate(after),
                "note": (
                    "keystrokes posted to the app's process; some apps ignore synthetic keys "
                    "while inactive"
                ),
            }
            result.update(_focus_stolen_note(before_pid, _frontmost_app(), app["pid"]))
            return _json_dump(result)

    if activate:
        ok = _activate_pid(app["pid"])
        if not ok:
            ok = _activate_via_applescript(app.get("name"), app.get("bundle_id"))
        if not ok:
            return f"error: {app['name']} is running (pid {app['pid']}) but could not be activated."
        time.sleep(0.15)
        out = _type_into_element_nonsilent(el, info, app, text, dry_run=False)
        if out.startswith("error:") or out == _SECURE_INPUT_ERROR:
            return out
        try:
            data = json.loads(out)
        except Exception:
            return out
        data["method"] = "activated_fallback"
        data["note"] = "briefly activated the target app because silent typing was not possible"
        return _json_dump(data)

    return _SILENT_UNSUPPORTED_TYPE


def _act_type_into_element(
    app_name=None,
    role=None,
    title=None,
    description=None,
    index=0,
    element_id=None,
    text=None,
    dry_run=False,
    silent=False,
    activate=False,
    window_title=None,
    **_,
) -> str:
    silent = bool(silent)
    activate = bool(activate)
    if silent:
        err = _require_frameworks() or _require_trusted() or _screen_lock_guard()
    else:
        err = _input_guards()
    if err:
        return err
    if text is None or text == "":
        return "error: text is required."
    found = _locate_element(
        app_name, role, title, description, index, element_id, window_title=window_title
    )
    if isinstance(found, str):
        return found
    el, info, app = found
    if _norm_role(info.get("role")) == "securetextfield" or _norm_role(info.get("subrole")) == "securetextfield":
        return _SECURE_FIELD_ERROR
    if silent:
        return _type_into_element_silent(
            el, info, app, text, dry_run=bool(dry_run), activate=activate
        )
    return _type_into_element_nonsilent(el, info, app, text, dry_run=bool(dry_run))


def _act_key_combo(keys=None, app_name=None, confirm=False, dry_run=False, **_) -> str:
    err = _input_guards()
    if err:
        return err
    parsed = _parse_keys(keys or "")
    if isinstance(parsed, str):
        return parsed
    keycode, flags, canonical, mods, key = parsed
    danger = _is_dangerous_combo(mods, key)
    if danger and not confirm:
        return (
            f"refused: {canonical} triggers {danger}. Re-run with confirm=true only if the user "
            "explicitly asked for exactly this."
        )
    if _secure_input_active() and _key_produces_character(mods, key):
        return _SECURE_INPUT_ERROR
    if app_name:
        app = _resolve_app(app_name)
        if isinstance(app, str):
            return app
        if not dry_run:
            _activate_pid(app["pid"])
            time.sleep(0.15)
    if dry_run:
        target = f" in {app_name}" if app_name else ""
        return f"dry run: would post key combo {canonical} (keycode 0x{keycode:02X}, flags 0x{flags:X}){target}; nothing was done."
    src = _event_source()
    _post_key_down(keycode, flags, src)
    time.sleep(0.02)
    _post_key_up(keycode, flags, src)
    return _json_dump({"ok": True, "keys": canonical, "keycode": keycode, "flags": flags})


def _coerce_xy(x, y) -> tuple[float, float] | str:
    if x is None or y is None:
        return "error: x and y (global screen points) are required."
    try:
        return float(x), float(y)
    except (TypeError, ValueError):
        return f"error: x/y must be numbers, got {x!r}, {y!r}."


def _act_move_mouse(x=None, y=None, dry_run=False, **_) -> str:
    err = _input_guards()
    if err:
        return err
    pt = _coerce_xy(x, y)
    if isinstance(pt, str):
        return pt
    if dry_run:
        return f"dry run: would move the mouse to ({pt[0]}, {pt[1]}); nothing was done."
    _post_mouse(pt[0], pt[1], kCGEventMouseMoved, kCGMouseButtonLeft)
    note = ""
    try:
        bx, by, bw, bh = _main_display_bounds()
        if not (bx <= pt[0] <= bx + bw and by <= pt[1] <= by + bh):
            note = " (outside the main display — fine if a second display extends there)"
    except Exception:
        pass
    return f"ok: mouse moved to ({pt[0]}, {pt[1]}){note}"


def _act_click_at(x=None, y=None, button="left", clicks=1, dry_run=False, **_) -> str:
    err = _input_guards()
    if err:
        return err
    pt = _coerce_xy(x, y)
    if isinstance(pt, str):
        return pt
    button = (button or "left").strip().lower()
    if button not in ("left", "right"):
        return f"error: button must be 'left' or 'right', got {button!r}."
    n = max(1, int(clicks or 1))
    if dry_run:
        return f"dry run: would {button}-click {n}x at ({pt[0]}, {pt[1]}); nothing was done."
    _click_points(pt[0], pt[1], button, n)
    return f"ok: {button}-clicked {n}x at ({pt[0]}, {pt[1]})"


def _act_type_text(text=None, dry_run=False, **_) -> str:
    err = _input_guards()
    if err:
        return err
    if text is None or text == "":
        return "error: text is required."
    if _secure_input_active():
        return _SECURE_INPUT_ERROR
    if dry_run:
        return f"dry run: would type {len(text)} character(s) into the focused field; nothing was done."
    typed = _type_via_events(text)
    return f"ok: typed {typed} character(s)"


def _act_scroll(delta_y=None, x=None, y=None, clicks=1, dry_run=False, **_) -> str:
    err = _input_guards()
    if err:
        return err
    if delta_y is None:
        return "error: delta_y is required (positive scrolls the content UP / toward the top, negative scrolls DOWN)."
    try:
        d = int(delta_y)
    except (TypeError, ValueError):
        return f"error: delta_y must be an integer, got {delta_y!r}."
    n = max(1, int(clicks or 1))
    at = None
    if x is not None or y is not None:
        pt = _coerce_xy(x, y)
        if isinstance(pt, str):
            return pt
        at = pt
    direction = "up" if d > 0 else "down"
    where = f" at ({at[0]}, {at[1]})" if at else " at the current mouse position"
    if dry_run:
        return f"dry run: would scroll {direction} by {abs(d)} line(s) {n}x{where}; nothing was done."
    for _ in range(n):
        _post_scroll(d, at[0] if at else None, at[1] if at else None)
        time.sleep(0.03)
    return f"ok: scrolled {direction} by {abs(d)} line(s) {n}x{where}"


def _act_look_at_screen(question=None, **_) -> str:
    # Needs Screen Recording, not Accessibility — capture_screen reports that itself.
    from ..vision import capture_and_analyze

    return capture_and_analyze(question=question or "", region="full")


def _act_look_at_window(
    question=None,
    app_name=None,
    window_id=None,
    window_title=None,
    **_,
) -> str:
    """Screenshot ONE CG window in the background (no activation) and ask vision about it."""
    fw = _require_frameworks()
    if fw:
        return fw
    if not _screen_recording_ok():
        return (
            "error: look_at_window needs Screen Recording permission — open System Settings > "
            "Privacy & Security > Screen Recording and enable the app that runs aanya, then try again."
        )
    win = _find_cg_window(app_name=app_name, window_id=window_id, window_title=window_title)
    if isinstance(win, str):
        return win

    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        err = _capture_window_screenshot(int(win["id"]), path)
        if err:
            return err
        subprocess.run(
            ["sips", "-Z", str(_MAX_EDGE_PX), path], capture_output=True, timeout=20
        )
        with open(path, "rb") as f:
            image_b64 = base64.b64encode(f.read()).decode("ascii")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

    context = (
        f"Captured window {win.get('title')!r} of app {win.get('app')!r} "
        f"(window id {win.get('id')}), captured in the background — content may be "
        "occluded by other windows"
    )
    return analyze(image_b64, question or "", context)


def _act_look_at_region(question=None, region="full", **_) -> str:
    region = (region or "full").strip().lower()
    if region != "full":
        q = (question or "").lower()
        if not any(kw in q for kw in _SELECT_INTENT):
            region = "full"
    image_b64, err = capture_screen(region)
    if err:
        return err
    return analyze(image_b64, question or "", on_screen_context())


def _act_click_where_vision_says(description=None, dry_run=False, **_) -> str:
    err = _input_guards()
    if err:
        return err
    if not description:
        return "error: description is required (e.g. \"the blue 'Sign in' button near the top right\")."
    before = _frontmost_app()
    image_b64, cap_err = capture_screen("full")
    if cap_err:
        return cap_err
    prompt = _VISION_CLICK_PROMPT.format(description=description)
    answer = analyze(image_b64, prompt, on_screen_context())
    if (answer or "").startswith("error:"):
        return answer
    data = _extract_json(answer)
    if data is None:
        return f"error: vision did not return coordinates for {description!r}; it said: {_truncate(answer, 300)}"
    if "error" in data and ("x" not in data or "y" not in data):
        return f"error: vision could not locate {description!r}: {data.get('error')}. Nothing was clicked."
    try:
        fx, fy = float(data["x"]), float(data["y"])
    except (KeyError, TypeError, ValueError):
        return f"error: vision returned unusable coordinates for {description!r}: {_truncate(answer, 300)}. Nothing was clicked."
    if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
        return f"error: vision returned non-normalized coordinates ({fx}, {fy}) — expected 0..1 fractions. Nothing was clicked."
    bounds = _main_display_bounds()
    px, py = _fraction_to_points(fx, fy, bounds)
    note = data.get("note") or ""
    if dry_run:
        return f"dry run: would click at ({px}, {py}) for {description!r} (vision: {note or 'located'}); nothing was done."
    _click_points(px, py, "left", 1)
    time.sleep(0.15)
    result = {"ok": True, "clicked_at": [px, py], "normalized": [fx, fy], "target": description, "vision_note": note}
    after = _frontmost_app()
    if before and after and before.get("pid") != after.get("pid"):
        result["frontmost_changed_to"] = after.get("name")
    return _json_dump(result)


def _ocr_matches(text: str):
    """OCR the screen and return boxes whose recognized text contains `text`
    (case-insensitive), in reading order. Returns (matches, all_boxes, error)."""
    boxes, err = _ocr.ocr_screen()
    if err:
        return [], [], err
    q = (text or "").strip().lower()
    if not q:
        return [], boxes, "error: 'text' is required."
    matches = [b for b in boxes if q in b["text"].lower()]
    return matches, boxes, None


def _act_find_text(text=None, **_) -> str:
    """Locate on-screen TEXT precisely via on-device OCR (works even when the app
    exposes nothing to accessibility — Zoom, games, custom UIs). Read-only."""
    matches, boxes, err = _ocr_matches(text)
    if err:
        return err
    if not matches:
        nearby = ", ".join(sorted({b["text"][:24] for b in boxes})[:20])
        return (f"error: no on-screen text matching {text!r}. Text currently visible includes: "
                f"{nearby or '(none)'}.")
    out = [{"text": b["text"], "center": [b["cx"], b["cy"]], "box": [b["x"], b["y"], b["w"], b["h"]],
            "conf": round(b["conf"], 2)} for b in matches[:12]]
    return _json_dump({"query": text, "count": len(matches), "matches": out})


def _act_click_text(text=None, occurrence=0, button="left", clicks=1, dry_run=False, **_) -> str:
    """Click a piece of on-screen TEXT precisely by clicking the exact centre of
    its OCR bounding box — no LLM coordinate guessing. This is the reliable way
    to hit a text-labelled control (a button, a menu entry) in an app that AX
    doesn't expose. `occurrence` picks the Nth match (0-based, reading order)
    when the same text appears more than once."""
    err = _input_guards()
    if err:
        return err
    matches, boxes, oerr = _ocr_matches(text)
    if oerr:
        return oerr
    if not matches:
        nearby = ", ".join(sorted({b["text"][:24] for b in boxes})[:20])
        return (f"error: no on-screen text matching {text!r} to click. Visible text includes: "
                f"{nearby or '(none)'}. Try find_text to see what's readable, or look_at_screen.")
    idx = max(0, int(occurrence or 0))
    if idx >= len(matches):
        return f"error: only {len(matches)} match(es) for {text!r}; occurrence {idx} is out of range."
    b = matches[idx]
    button = (button or "left").strip().lower()
    if button not in ("left", "right"):
        return f"error: button must be 'left' or 'right', got {button!r}."
    n = max(1, int(clicks or 1))
    where = f"'{b['text'][:40]}' at ({b['cx']}, {b['cy']})"
    if dry_run:
        extra = f" ({len(matches)} matches; clicking #{idx})" if len(matches) > 1 else ""
        return f"dry run: would {button}-click {where}{extra}; nothing was done."
    _click_points(b["cx"], b["cy"], button, n)
    return f"ok: {button}-clicked {where} (OCR-precise)"


_ACTIONS = {
    "permission_status": _act_permission_status,
    "list_apps": _act_list_apps,
    "list_windows": _act_list_windows,
    "get_frontmost_app": _act_get_frontmost_app,
    "activate_app": _act_activate_app,
    "launch_app": _act_launch_app,
    "read_ui_tree": _act_read_ui_tree,
    "find_element": _act_find_element,
    "click_element": _act_click_element,
    "type_into_element": _act_type_into_element,
    "key_combo": _act_key_combo,
    "press_keyboard_shortcut": _act_key_combo,
    "move_mouse": _act_move_mouse,
    "click_at": _act_click_at,
    "type_text": _act_type_text,
    "scroll": _act_scroll,
    "look_at_screen": _act_look_at_screen,
    "look_at_window": _act_look_at_window,
    "look_at_region": _act_look_at_region,
    "click_where_vision_says": _act_click_where_vision_says,
    "find_text": _act_find_text,
    "click_text": _act_click_text,
}

ACTION_NAMES = list(_ACTIONS)


def _desktop_control(action: str, **kwargs) -> str:
    handler = _ACTIONS.get((action or "").strip().lower())
    if handler is None:
        return f"error: unknown action {action!r}. Valid actions: {', '.join(ACTION_NAMES)}."
    try:
        out = handler(**kwargs)
    except Exception as exc:
        return f"error: {action} failed: {exc}"
    return out if isinstance(out, str) else _json_dump(out)


register(
    Tool(
        name="desktop_control",
        description=(
            "Operate the Mac's own desktop like a person at the keyboard: see and act on any native "
            "app (not just the browser) via the macOS Accessibility (AX) tree, with mouse/keyboard "
            "events and screen+vision as fallbacks. Accessibility-first: read_ui_tree / find_element "
            "show exactly what an app exposes (roles, titles, positions), click_element / "
            "type_into_element act on those elements precisely, key_combo posts shortcuts "
            "('cmd+s', 'cmd+shift+p', 'return'). launch_app starts an app in the BACKGROUND (a running "
            "app is left where it is); activate_app brings one to the front — use it only when a "
            "keystroke or click really needs focus, because it interrupts what the user is doing, and "
            "reading an app (read_ui_tree, find_element, look_at_window) never needs it. "
            "When an app exposes nothing useful to AX (Zoom's meeting UI, games, custom dialogs), "
            "look_at_screen / look_at_region answer questions from a screenshot; and to CLICK a "
            "text-labelled control there, use click_text (on-device OCR finds the label's EXACT box "
            "and clicks its centre — precise), falling back to click_where_vision_says (an LLM "
            "coordinate guess — approximate, can miss) only for a control with no readable text. "
            "find_text locates on-screen text without clicking. "
            "BACKGROUND / SILENT WINDOW OPS — list_windows now includes cg_window_id (and id/pid on "
            "the CG fallback). You can READ a background app's AX tree (read_ui_tree / find_element "
            "with optional window_title), CAPTURE one window without activating it "
            "(look_at_window with window_id / window_title / app_name + question), and OPERATE on it "
            "(click_element / type_into_element with silent=true and optional window_title) WITHOUT "
            "disturbing the user's foreground app or activating the target. Silent mode never brings "
            "apps forward: it prefers AXPress / AX value-set, falls back to pid-targeted CG events, "
            "and returns 'unsupported: ...' (with activate=true as an explicit opt-in) when a control "
            "genuinely needs focus. Pass activate=true ONLY when the user accepts briefly focusing "
            "the target app — never done implicitly. "
            "Raw click_at / move_mouse / type_text / scroll take global screen points (origin top-left "
            "of the main display; scroll: positive delta_y = up, negative = down). "
            "Start with permission_status if unsure: input and AX actions need macOS Accessibility "
            "permission for the process running aanya, and the tool returns setup guidance when it's "
            "missing. look_at_window additionally needs Screen Recording. Every mutating action "
            "accepts dry_run=true to describe what WOULD happen "
            "without doing it. Safety: never types while secure input is active (password/sudo "
            "prompts) or into AXSecureTextField, refuses force-quit/logout/lock shortcuts unless "
            "confirm=true, and does nothing while the screen is locked. Element ids ('0.3.1') are "
            "child-index paths returned by read_ui_tree/find_element and are only valid until the "
            "UI changes. Use this for native Mac apps (Finder, Mail, Slack, Xcode, System Settings, "
            "menus, dialogs); keep using the browser_* tools for web pages. "
            "ACCESSIBILITY-FIRST — the AX path (read_ui_tree / find_element -> click_element / "
            "type_into_element) is EXACT and deterministic: it gives you real element frames, so it "
            "clicks precisely. ICON-ONLY buttons (no visible text) almost always still carry an AX "
            "LABEL — their `description` is what a screen reader announces (Slack's search glyph is "
            "description='Search', a toolbar arrow is 'Back in history') — so find_element("
            "role='AXButton', description='what it does') finds an icon button too; try that before "
            "any vision. Vision (look_at_screen / click_where_vision_says) is a screenshot + a "
            "vision-model guess — slower AND less precise (it can click off-target), so use it ONLY "
            "when AX genuinely exposes nothing for the control, not as your first move. Electron/web "
            "apps (Slack, VS Code, Zoom, Discord, Teams, Notion) nest their content DEEP — if "
            "find_element or read_ui_tree comes back thin, retry read_ui_tree with a larger max_depth "
            "(e.g. 22) before falling back to vision; the tool already turns on the app's a11y tree "
            "for you. EFFICIENCY — do, then verify ONCE: each look_at_screen is an expensive "
            "screenshot + vision call, so don't re-screenshot to check after every step. Act on a "
            "plan, then use look_at_screen a SINGLE time at the end to confirm the final outcome — "
            "not once per action. Anything you learn about driving an app (a quirk, "
            "the working approach) — save it with app_note; a known app's notes are shown to you "
            "automatically before you start."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ACTION_NAMES,
                    "description": (
                        "permission_status | list_apps | list_windows [app_name] (returns cg_window_id) | "
                        "get_frontmost_app | activate_app app_name | launch_app app_name | "
                        "read_ui_tree [app_name, max_depth, max_items, window_title] | "
                        "find_element role/title/description [app_name, index, window_title] | "
                        "click_element (locator or element_id) [silent, activate, window_title] | "
                        "type_into_element (locator or element_id) text [silent, activate, window_title] | "
                        "key_combo keys [app_name, confirm] "
                        "(press_keyboard_shortcut is an alias) | move_mouse x y | click_at x y [button, clicks] | "
                        "type_text text | scroll delta_y [x, y, clicks] | look_at_screen [question] | "
                        "look_at_window [question, app_name, window_id, window_title] | "
                        "look_at_region [question, region] | click_where_vision_says description | "
                        "find_text text | click_text text [occurrence, button, clicks]."
                    ),
                },
                "app_name": {"type": "string", "description": "App display name (e.g. 'Finder', 'Safari', 'Slack'); case-insensitive. Defaults to the frontmost app for AX actions."},
                "question": {"type": "string", "description": "For look_at_screen / look_at_region / look_at_window: what to ask the vision model about the screenshot."},
                "description": {"type": "string", "description": "find_element/click_element/type_into_element: case-insensitive substring of the element's AX description. click_where_vision_says: natural-language description of the on-screen target to click."},
                "role": {"type": "string", "description": "AX role filter, e.g. 'AXButton', 'button', 'AXTextField', 'AXMenuItem' (the AX prefix is optional)."},
                "title": {"type": "string", "description": "Case-insensitive substring of the element's title (also matched against its value)."},
                "element_id": {"type": "string", "description": "Dotted child-index path from read_ui_tree/find_element, e.g. '0.3.1'. Resolves against the app's focused window."},
                "index": {"type": "integer", "description": "Which match to use when several elements fit the filters (0-based, default 0)."},
                "max_depth": {"type": "integer", "description": "read_ui_tree: how deep to descend (default 16; use 22+ for deeply-nested Electron/web apps)."},
                "max_items": {"type": "integer", "description": "read_ui_tree: maximum elements to return (default 400)."},
                "text": {"type": "string", "description": "type_text / type_into_element: the text to type (newlines/tabs sent as Return/Tab). find_text / click_text: the on-screen text to locate/click (case-insensitive substring)."},
                "occurrence": {"type": "integer", "description": "click_text: which match to click when the same text appears more than once (0-based, reading order; default 0)."},
                "keys": {"type": "string", "description": "key_combo: e.g. 'cmd+s', 'cmd+shift+p', 'ctrl+c', 'option+command+escape', 'return', 'cmd+space'. Modifiers: cmd/command, shift, opt/option/alt, ctrl/control."},
                "confirm": {"type": "boolean", "description": "key_combo: set true to allow a dangerous shortcut (force quit, log out, lock screen) the user explicitly asked for."},
                "x": {"type": "number", "description": "Global screen x in points (origin top-left of the main display)."},
                "y": {"type": "number", "description": "Global screen y in points."},
                "button": {"type": "string", "enum": ["left", "right"], "description": "click_at: mouse button (default left)."},
                "clicks": {"type": "integer", "description": "click_at: number of clicks (2 = double-click). scroll: how many times to repeat the scroll."},
                "delta_y": {"type": "integer", "description": "scroll: lines to scroll; positive scrolls UP (toward the top of the content), negative scrolls DOWN."},
                "region": {"type": "string", "enum": ["full", "region"], "description": "look_at_region: 'full' (default) or 'region' — the latter pops the native drag-to-select crosshair and is used ONLY when the question shows the user explicitly asked to select a part."},
                "dry_run": {"type": "boolean", "description": "If true, describe exactly what would happen and perform no side effects (no clicks, keys, launches or activation)."},
                "silent": {
                    "type": "boolean",
                    "description": (
                        "click_element / type_into_element only (default false). When true, operate "
                        "on a background app WITHOUT activating it or stealing focus — prefers "
                        "AXPress / AX value-set, else pid-targeted CG events. Never brings the app "
                        "forward unless activate=true is also passed."
                    ),
                },
                "activate": {
                    "type": "boolean",
                    "description": (
                        "click_element / type_into_element with silent=true only (default false). "
                        "Explicit opt-in: if silent interaction is unsupported, briefly activate the "
                        "target app and fall back to the normal click/type path. Never done implicitly."
                    ),
                },
                "window_title": {
                    "type": "string",
                    "description": (
                        "Case-insensitive substring choosing WHICH window of the app to read/act on "
                        "(read_ui_tree, find_element, click_element, type_into_element, look_at_window)."
                    ),
                },
                "window_id": {
                    "type": "integer",
                    "description": (
                        "CG window number from list_windows (cg_window_id / id). Used by look_at_window "
                        "to capture one specific window without activating it."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_desktop_control,
        # Not concurrency-safe: drives exclusive resources (screen, mouse, keyboard, focus).
        parallel_safe=False,
        # macOS desktop AX / mouse / keyboard — purpose is the user's own
        # machine. The shell bridge cannot carry this yet; when the brain is
        # remote and no Mac is connected the call is refused rather than
        # silently attempted on the server.
        runs_on="device",
        bridgeable=False,
    )
)
