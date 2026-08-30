"""The HUD's NSColor -> CGColorRef conversions must not spam ObjCPointerWarning.

Three .CGColor() calls in hud/panel.py printed a warning line each on every
aanya-voice startup (PyObjC has no full bridge for CGColorRef). They now go
through panel._cgcolor, which silences just that conversion. macOS + pyobjc
only (the HUD is macOS-only and pyobjc is the optional [hud] extra), so this
skips cleanly elsewhere.
"""

from __future__ import annotations

import sys
import warnings

import pytest

objc = pytest.importorskip("objc")
pytest.importorskip("AppKit")
if sys.platform != "darwin":  # pragma: no cover
    pytest.skip("HUD is macOS-only", allow_module_level=True)

from AppKit import NSColor  # noqa: E402

from orchestrator.hud import panel  # noqa: E402


def test_cgcolor_helper_suppresses_the_objc_pointer_warning():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        c = panel._cgcolor(NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.40))
    assert c is not None
    assert not any(issubclass(w.category, objc.ObjCPointerWarning) for w in caught), \
        [str(w.message) for w in caught]


def test_panel_has_no_bare_cgcolor_call_sites():
    """Every layer-color conversion must route through the helper, or a new one
    would re-introduce the startup spam."""
    import inspect

    # Strip the helper's own source (its real call AND its docstring mention),
    # then assert nothing else in the module calls .CGColor() directly.
    src = inspect.getsource(panel)
    outside = src.replace(inspect.getsource(panel._cgcolor), "")
    assert ".CGColor()" not in outside, "a bare .CGColor() crept back in outside _cgcolor"
