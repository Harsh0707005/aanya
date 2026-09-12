"""HUD keyboard mode must never depend on the app being active.

Regression guard for the "HUD freezes after losing focus mid-typing" bug:
keyboard mode used to strip NSWindowStyleMaskNonactivatingPanel and call
activateIgnoringOtherApps_. Once another app took activation, an accessory
app cannot re-activate itself on macOS 14+, so every later click/drag on the
panel was swallowed as a failed activation attempt — reproduced with
synthetic input, and fixed by keeping the non-activating style and only
making the panel key. The live behaviour needs a GUI session; this pins the
source so the mechanism can't silently regress.
"""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "hud" / "panel.py"


def _source() -> str:
    return SRC.read_text()


def test_no_programmatic_app_activation_anywhere():
    code = "\n".join(l for l in _source().splitlines() if not l.lstrip().startswith("#"))
    assert "activateIgnoringOtherApps_(" not in code
    assert "activateWithOptions_(" not in code
    assert not re.search(r"\.activate\(\)", code)


def test_keyboard_mode_keeps_the_nonactivating_style():
    src = _source()
    enter = src[src.index("def _enter_keyboard_input"): src.index("def _focus_keyboard_field")]
    m = re.search(r"setStyleMask_\(([^)]*)\)", enter)
    assert m, "keyboard mode must set the style mask explicitly"
    assert "_STYLE_NONACTIVATING_PANEL" in m.group(1)


def test_field_click_only_makes_the_panel_key():
    src = _source()
    field = src[src.index("class KeyboardInputField"): src.index("class KeyboardFieldDelegate")]
    assert "makeKeyAndOrderFront_(" in field and "makeFirstResponder_(" in field
    assert "activateIgnoringOtherApps_" not in "\n".join(
        l for l in field.splitlines() if not l.lstrip().startswith("#"))
