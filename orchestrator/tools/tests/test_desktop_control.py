"""Hermetic tests for desktop_control — no Accessibility permission needed, no
real input events posted, no vision API calls. Every platform seam is
monkeypatched; recorders capture what WOULD have been posted."""

from __future__ import annotations

import base64

import pytest

from orchestrator.tools import desktop_control as dc
from orchestrator.tools.registry import all_schemas, execute, parallel_safe

# Tiny valid 1x1 PNG, base64 — what capture_screen would hand back.
_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
assert base64.b64decode(_PNG_B64)

_ALL_ACTIONS = [
    "permission_status", "list_apps", "list_windows", "get_frontmost_app", "activate_app",
    "launch_app", "read_ui_tree", "find_element", "click_element", "type_into_element",
    "key_combo", "move_mouse", "click_at", "type_text", "scroll", "look_at_screen",
    "look_at_window", "look_at_region", "click_where_vision_says",
]
_INPUT_ACTIONS = [
    ("click_element", {"title": "OK"}),
    ("type_into_element", {"title": "Name", "text": "hi"}),
    ("key_combo", {"keys": "cmd+s"}),
    ("move_mouse", {"x": 10, "y": 10}),
    ("click_at", {"x": 10, "y": 10}),
    ("type_text", {"text": "hi"}),
    ("scroll", {"delta_y": -3}),
    ("click_where_vision_says", {"description": "the Send button"}),
    ("read_ui_tree", {}),
    ("find_element", {"title": "OK"}),
]

needs_frameworks = pytest.mark.skipif(
    not dc._FRAMEWORKS_AVAILABLE, reason="pyobjc Quartz/ApplicationServices not installed"
)


# ------------------------------------------------------------------ fixtures


class _Recorder:
    def __init__(self):
        self.mouse: list[tuple] = []
        self.keys: list[tuple] = []
        self.unicode: list[str] = []
        self.scroll: list[tuple] = []
        self.launched: list[str] = []
        self.activated: list[int] = []

    @property
    def total(self) -> int:
        return len(self.mouse) + len(self.keys) + len(self.unicode) + len(self.scroll) + len(self.launched) + len(self.activated)


@pytest.fixture
def rec(monkeypatch):
    """Trusted, unlocked, no secure input — and every output seam recorded, never posted."""
    r = _Recorder()
    monkeypatch.setattr(dc, "_FRAMEWORKS_AVAILABLE", True)
    monkeypatch.setattr(dc, "_is_trusted", lambda: True)
    monkeypatch.setattr(dc, "_session_locked", lambda: False)
    monkeypatch.setattr(dc, "_secure_input_active", lambda: False)
    monkeypatch.setattr(dc, "_main_display_bounds", lambda: (0.0, 0.0, 1470.0, 956.0))
    monkeypatch.setattr(dc, "_frontmost_app", lambda: {"name": "Notes", "pid": 42, "bundle_id": "com.apple.Notes"})
    monkeypatch.setattr(dc, "_running_apps", lambda: [
        {"name": "Finder", "pid": 7, "bundle_id": "com.apple.finder"},
        {"name": "Notes", "pid": 42, "bundle_id": "com.apple.Notes"},
    ])
    monkeypatch.setattr(dc, "_post_mouse", lambda x, y, kind, button, click_state=1: r.mouse.append((x, y, kind, button, click_state)))
    monkeypatch.setattr(dc, "_post_key_down", lambda kc, flags=0, source=None: r.keys.append(("down", kc, flags)))
    monkeypatch.setattr(dc, "_post_key_up", lambda kc, flags=0, source=None: r.keys.append(("up", kc, flags)))
    monkeypatch.setattr(dc, "_post_unicode", lambda text, source=None: r.unicode.append(text))
    monkeypatch.setattr(dc, "_post_scroll", lambda d, x=None, y=None: r.scroll.append((d, x, y)))
    monkeypatch.setattr(dc, "_post_mouse_to_pid", lambda pid, x, y, kind, button, click_state=1: r.mouse.append(("to_pid", pid, x, y, kind, button, click_state)))
    monkeypatch.setattr(dc, "_post_key_down_to_pid", lambda pid, kc, flags=0, source=None: r.keys.append(("to_pid", "down", pid, kc, flags)))
    monkeypatch.setattr(dc, "_post_key_up_to_pid", lambda pid, kc, flags=0, source=None: r.keys.append(("to_pid", "up", pid, kc, flags)))
    monkeypatch.setattr(dc, "_post_unicode_to_pid", lambda pid, text, source=None: r.unicode.append(("to_pid", pid, text)))
    monkeypatch.setattr(dc, "_launch_app", lambda name: (r.launched.append(name), True)[1])
    monkeypatch.setattr(dc, "_activate_pid", lambda pid: (r.activated.append(pid), True)[1])
    monkeypatch.setattr(dc, "_activate_via_applescript", lambda n, b=None: (r.activated.append(("as", n)), True)[1])
    monkeypatch.setattr(dc, "_event_source", lambda: None)
    monkeypatch.setattr(dc.time, "sleep", lambda s: None)
    return r


class _FakeEl:
    """Stand-in for an AXUIElement: attrs keyed by the real kAX* constant values."""

    def __init__(self, role, title=None, description=None, value=None, pos=(0, 0), size=(10, 10), children=(), actions=(), enabled=True, subrole=None):
        self.attrs = {
            dc.kAXRoleAttribute: role,
            dc.kAXTitleAttribute: title,
            dc.kAXDescriptionAttribute: description,
            dc.kAXValueAttribute: value,
            dc.kAXPositionAttribute: tuple(pos),
            dc.kAXSizeAttribute: tuple(size),
            dc.kAXEnabledAttribute: enabled,
            dc.kAXSubroleAttribute: subrole,
            dc.kAXChildrenAttribute: list(children),
        }
        self.actions = list(actions)
        self.performed: list = []
        self.sets: list = []


def _fake_ax_attr(el, name, default=None):
    v = el.attrs.get(name)
    return default if v is None else v


@pytest.fixture
def tree(monkeypatch, rec):
    """A small fake window tree: window -> [button OK, textfield Name, secure field, group -> [button Cancel]]."""
    ok = _FakeEl("AXButton", title="OK", pos=(100, 200), size=(80, 30), actions=["AXPress"])
    name = _FakeEl("AXTextField", title="Name", value="", pos=(100, 300), size=(200, 24))
    secret = _FakeEl("AXSecureTextField", title="Password", pos=(100, 340), size=(200, 24))
    cancel = _FakeEl("AXButton", title="Cancel", description="Dismiss the dialog", pos=(200, 200), size=(80, 30))
    group = _FakeEl("AXGroup", children=[cancel])
    roleless = _FakeEl(None, title="ghost")
    window = _FakeEl("AXWindow", title="Untitled", pos=(50, 50), size=(600, 400), children=[ok, name, secret, group, roleless])
    monkeypatch.setattr(dc, "_ax_attr", _fake_ax_attr)
    monkeypatch.setattr(dc, "_ax_actions", lambda el: list(el.actions))
    monkeypatch.setattr(dc, "_ax_perform", lambda el, action: (el.performed.append(action), dc.kAXErrorSuccess if action in el.actions else dc.kAXErrorActionUnsupported)[1])
    monkeypatch.setattr(dc, "_ax_set", lambda el, attr, value: (el.sets.append((attr, value)), dc.kAXErrorSuccess)[1])
    monkeypatch.setattr(dc, "_app_element", lambda pid: ("app-element", pid))
    monkeypatch.setattr(dc, "_root_window", lambda app_el, window_title=None, app=None: window)
    return {"window": window, "ok": ok, "name": name, "secret": secret, "cancel": cancel, "group": group}


# ------------------------------------------------------------- registration


def test_registered_with_all_actions_and_not_parallel_safe():
    schemas = {s["name"]: s for s in all_schemas()}
    assert "desktop_control" in schemas
    assert parallel_safe("desktop_control") is False
    params = schemas["desktop_control"]["parameters"]
    enum = params["properties"]["action"]["enum"]
    for action in _ALL_ACTIONS:
        assert action in enum, action
    assert "press_keyboard_shortcut" in enum  # alias of key_combo
    assert params["required"] == ["action"]
    for p in ("app_name", "text", "keys", "x", "y", "dry_run", "element_id", "confirm", "delta_y",
              "silent", "activate", "window_title", "window_id"):
        assert p in params["properties"], p


def test_unknown_action():
    out = dc._desktop_control("teleport")
    assert out.startswith("error: unknown action")
    assert "click_at" in out


def test_registry_execute_reaches_handler(rec):
    out = execute("desktop_control", {"action": "click_at", "x": 5, "y": 6, "dry_run": True})
    assert "dry run" in out
    assert rec.total == 0


# ------------------------------------------------------------- availability


@pytest.mark.parametrize("action,args", _INPUT_ACTIONS + [("permission_status", {}), ("list_apps", {}), ("activate_app", {"app_name": "Finder"})])
def test_frameworks_unavailable_branch(monkeypatch, action, args):
    monkeypatch.setattr(dc, "_FRAMEWORKS_AVAILABLE", False)
    monkeypatch.setattr(dc, "_FRAMEWORKS_ERROR", "No module named 'Quartz'")
    out = dc._desktop_control(action, **args)
    assert out.startswith("error: desktop_control unavailable on this machine")
    assert "Quartz" in out


@pytest.mark.parametrize("action,args", _INPUT_ACTIONS)
def test_input_actions_refuse_when_not_trusted(monkeypatch, action, args):
    posted = []
    monkeypatch.setattr(dc, "_FRAMEWORKS_AVAILABLE", True)
    monkeypatch.setattr(dc, "_is_trusted", lambda: False)
    monkeypatch.setattr(dc, "_post_mouse", lambda *a, **k: posted.append(a))
    monkeypatch.setattr(dc, "_post_key_down", lambda *a, **k: posted.append(a))
    monkeypatch.setattr(dc, "_post_unicode", lambda *a, **k: posted.append(a))
    monkeypatch.setattr(dc, "_post_scroll", lambda *a, **k: posted.append(a))
    out = dc._desktop_control(action, **args)
    assert out.startswith("error: Accessibility permission not granted")
    assert "System Settings > Privacy & Security > Accessibility" in out
    assert posted == []


def test_permission_status_reports_and_guides_when_untrusted(monkeypatch):
    monkeypatch.setattr(dc, "_FRAMEWORKS_AVAILABLE", True)
    monkeypatch.setattr(dc, "AXIsProcessTrusted", lambda: False)  # the real seam path
    monkeypatch.setattr(dc, "_screen_recording_ok", lambda: True)
    monkeypatch.setattr(dc, "_secure_input_active", lambda: False)
    monkeypatch.setattr(dc, "_session_locked", lambda: False)
    monkeypatch.setattr(dc, "_frontmost_app", lambda: {"name": "Terminal", "pid": 1, "bundle_id": "com.apple.Terminal"})
    out = dc._desktop_control("permission_status")
    assert '"ax_trusted":false' in out
    assert '"screen_recording":true' in out
    assert '"secure_input_active":false' in out
    assert '"session_locked":false' in out
    assert '"name":"Terminal"' in out
    assert "System Settings > Privacy & Security > Accessibility" in out


def test_permission_status_no_guidance_when_trusted(monkeypatch, rec):
    monkeypatch.setattr(dc, "_screen_recording_ok", lambda: False)
    out = dc._desktop_control("permission_status")
    assert '"ax_trusted":true' in out
    assert "System Settings" not in out


def test_list_apps_and_frontmost_need_no_trust(monkeypatch):
    monkeypatch.setattr(dc, "_FRAMEWORKS_AVAILABLE", True)
    monkeypatch.setattr(dc, "_is_trusted", lambda: False)
    monkeypatch.setattr(dc, "_running_apps", lambda: [{"name": "Finder", "pid": 7, "bundle_id": "com.apple.finder"}])
    monkeypatch.setattr(dc, "_frontmost_app", lambda: {"name": "Finder", "pid": 7, "bundle_id": "com.apple.finder"})
    assert dc._desktop_control("list_apps") == '[{"name":"Finder","pid":7,"bundle_id":"com.apple.finder"}]'
    assert dc._desktop_control("get_frontmost_app") == '{"name":"Finder","pid":7,"bundle_id":"com.apple.finder"}'


def test_screen_lock_guard_blocks_input(rec, monkeypatch):
    monkeypatch.setattr(dc, "_session_locked", lambda: True)
    out = dc._desktop_control("click_at", x=1, y=1)
    assert out.startswith("error: the screen is locked")
    assert rec.total == 0


# ------------------------------------------------------------- key parsing


def test_parse_keys_cmd_shift_p():
    keycode, flags, canonical, mods, key = dc._parse_keys("cmd+shift+p")
    assert keycode == 0x23
    assert flags == dc._FLAG_COMMAND | dc._FLAG_SHIFT
    if dc._FRAMEWORKS_AVAILABLE:
        assert flags == dc.kCGEventFlagMaskCommand | dc.kCGEventFlagMaskShift
    assert canonical == "cmd+shift+p"
    assert mods == {"cmd", "shift"} and key == "p"


def test_parse_keys_return_alone():
    keycode, flags, canonical, mods, key = dc._parse_keys("return")
    assert keycode == 0x24 and flags == 0 and mods == set()
    assert dc._parse_keys("Enter")[0] == 0x24


@pytest.mark.parametrize("combo,keycode,flags", [
    ("ctrl+c", 0x08, dc._FLAG_CONTROL),
    ("option+command+escape", 0x35, dc._FLAG_COMMAND | dc._FLAG_ALTERNATE),
    ("cmd+space", 0x31, dc._FLAG_COMMAND),
    ("esc", 0x35, 0),
    ("backspace", 0x33, 0),
    ("page-up", 0x74, 0),
    ("F12", 0x6F, 0),
    ("cmd++", 0x18, dc._FLAG_COMMAND | dc._FLAG_SHIFT),
    ("alt+left", 0x7B, dc._FLAG_ALTERNATE),
    ("cmd+i", 0x22, dc._FLAG_COMMAND),
])
def test_parse_keys_table(combo, keycode, flags):
    parsed = dc._parse_keys(combo)
    assert not isinstance(parsed, str), parsed
    assert parsed[0] == keycode
    assert parsed[1] == flags


def test_parse_keys_unknown_key_is_error():
    assert dc._parse_keys("cmd+bogus").startswith("error: unknown key 'bogus'")
    assert dc._parse_keys("").startswith("error: keys is required")
    assert dc._parse_keys("cmd+a+b").startswith("error:")
    assert dc._parse_keys("cmd+ü").startswith("error: no virtual keycode")


def test_key_combo_posts_down_then_up_with_flags(rec):
    out = dc._desktop_control("key_combo", keys="cmd+shift+p")
    assert '"ok":true' in out
    assert rec.keys == [("down", 0x23, dc._FLAG_COMMAND | dc._FLAG_SHIFT), ("up", 0x23, dc._FLAG_COMMAND | dc._FLAG_SHIFT)]


def test_press_keyboard_shortcut_alias(rec):
    out = dc._desktop_control("press_keyboard_shortcut", keys="return")
    assert '"ok":true' in out
    assert rec.keys == [("down", 0x24, 0), ("up", 0x24, 0)]


def test_key_combo_activates_named_app_first(rec):
    dc._desktop_control("key_combo", keys="cmd+n", app_name="finder")
    assert rec.activated == [7]
    assert rec.keys[0][1] == dc.VIRTUAL_KEYCODES["n"]


@pytest.mark.parametrize("combo", ["cmd+opt+esc", "option+command+escape", "cmd+shift+opt+q", "ctrl+cmd+q"])
def test_dangerous_combos_refused_without_confirm(rec, combo):
    out = dc._desktop_control("key_combo", keys=combo)
    assert out.startswith("refused:")
    assert "confirm=true" in out
    assert rec.total == 0


def test_dangerous_combo_allowed_with_confirm(rec):
    out = dc._desktop_control("key_combo", keys="cmd+opt+esc", confirm=True)
    assert '"ok":true' in out
    assert len(rec.keys) == 2


def test_power_key_never_posted(rec):
    out = dc._desktop_control("key_combo", keys="cmd+power", confirm=True)
    assert out.startswith("error:")
    assert rec.total == 0


def test_key_combo_secure_input_blocks_printable_but_not_shortcuts(rec, monkeypatch):
    monkeypatch.setattr(dc, "_secure_input_active", lambda: True)
    assert dc._desktop_control("key_combo", keys="a") == dc._SECURE_INPUT_ERROR
    assert dc._desktop_control("key_combo", keys="return") == dc._SECURE_INPUT_ERROR
    assert rec.total == 0
    out = dc._desktop_control("key_combo", keys="cmd+c")
    assert '"ok":true' in out


# ------------------------------------------------------------- typing


def test_type_text_refuses_on_secure_input(rec, monkeypatch):
    monkeypatch.setattr(dc, "_secure_input_active", lambda: True)
    out = dc._desktop_control("type_text", text="hunter2")
    assert out == dc._SECURE_INPUT_ERROR
    assert "ask the user to type it themselves" in out
    assert rec.total == 0


def test_type_text_records_unicode_and_return_keys(rec):
    out = dc._desktop_control("type_text", text="hi\n\tx")
    assert out == "ok: typed 5 character(s)"
    assert rec.unicode == ["h", "i", "x"]
    assert rec.keys == [("down", 0x24, 0), ("up", 0x24, 0), ("down", 0x30, 0), ("up", 0x30, 0)]


def test_type_text_requires_text(rec):
    assert dc._desktop_control("type_text").startswith("error: text is required")


# ------------------------------------------------------------- dry runs


def test_dry_run_click_at_posts_nothing(rec):
    out = dc._desktop_control("click_at", x=100, y=200, button="right", clicks=2, dry_run=True)
    assert "dry run" in out and "right-click 2x at (100.0, 200.0)" in out
    assert rec.total == 0


def test_dry_run_type_text_posts_nothing(rec):
    out = dc._desktop_control("type_text", text="hello world", dry_run=True)
    assert "dry run" in out and "11 character(s)" in out
    assert rec.total == 0


def test_dry_run_key_combo_posts_nothing(rec):
    out = dc._desktop_control("key_combo", keys="cmd+s", dry_run=True)
    assert "dry run" in out and "cmd+s" in out
    assert rec.total == 0


def test_dry_run_move_mouse_and_scroll(rec):
    assert "dry run" in dc._desktop_control("move_mouse", x=1, y=2, dry_run=True)
    assert "dry run" in dc._desktop_control("scroll", delta_y=-5, clicks=3, dry_run=True)
    assert "dry run" in dc._desktop_control("launch_app", app_name="TextEdit", dry_run=True)
    assert "dry run" in dc._desktop_control("activate_app", app_name="Finder", dry_run=True)
    assert rec.total == 0


# ------------------------------------------------------------- raw input


def test_click_at_posts_move_down_up(rec):
    out = dc._desktop_control("click_at", x=300, y=400)
    assert out == "ok: left-clicked 1x at (300.0, 400.0)"
    kinds = [m[2] for m in rec.mouse]
    assert kinds == [dc.kCGEventMouseMoved, dc.kCGEventLeftMouseDown, dc.kCGEventLeftMouseUp]
    assert all(m[0] == 300.0 and m[1] == 400.0 for m in rec.mouse)


def test_click_at_right_double(rec):
    dc._desktop_control("click_at", x=1, y=2, button="right", clicks=2)
    kinds = [m[2] for m in rec.mouse]
    assert kinds == [dc.kCGEventMouseMoved, dc.kCGEventRightMouseDown, dc.kCGEventRightMouseUp, dc.kCGEventRightMouseDown, dc.kCGEventRightMouseUp]
    assert [m[4] for m in rec.mouse][1:] == [1, 1, 2, 2]


def test_click_at_validation(rec):
    assert dc._desktop_control("click_at", x=1).startswith("error: x and y")
    assert dc._desktop_control("click_at", x=1, y=2, button="middle").startswith("error: button")
    assert rec.total == 0


def test_move_mouse_reports_offscreen(rec):
    out = dc._desktop_control("move_mouse", x=5000, y=10)
    assert out.startswith("ok: mouse moved to (5000.0, 10.0)")
    assert "outside the main display" in out
    assert rec.mouse == [(5000.0, 10.0, dc.kCGEventMouseMoved, dc.kCGMouseButtonLeft, 1)]


def test_scroll_direction_and_repeat(rec):
    out = dc._desktop_control("scroll", delta_y=-3, clicks=2, x=10, y=20)
    assert out.startswith("ok: scrolled down by 3 line(s) 2x at (10.0, 20.0)")
    assert rec.scroll == [(-3, 10.0, 20.0), (-3, 10.0, 20.0)]
    assert "scrolled up" in dc._desktop_control("scroll", delta_y=4)
    assert dc._desktop_control("scroll").startswith("error: delta_y is required")


# ------------------------------------------------------------- AX tree


@needs_frameworks
def test_read_ui_tree_ids_roles_and_skips_roleless(tree, rec):
    out = dc._desktop_control("read_ui_tree")
    assert '"app":"Notes"' in out
    assert '"id":"0","role":"AXWindow"' in out
    assert '"id":"0.0","role":"AXButton"' in out and '"title":"OK"' in out
    assert '"id":"0.3.0","role":"AXButton"' in out and '"title":"Cancel"' in out
    assert "ghost" not in out
    assert '"position":[100.0,200.0],"size":[80.0,30.0]' in out


@needs_frameworks
def test_read_ui_tree_caps(tree, rec):
    import json

    data = json.loads(dc._desktop_control("read_ui_tree", max_items=2))
    assert data["count"] == 2 and data["truncated"] is True
    data = json.loads(dc._desktop_control("read_ui_tree", max_depth=1))
    assert all(len(e["id"].split(".")) <= 2 for e in data["elements"])


@needs_frameworks
def test_find_element_by_role_title_description_and_index(tree, rec):
    out = dc._desktop_control("find_element", role="button", title="ok")
    assert '"id":"0.0"' in out and '"actions":["AXPress"]' in out
    out = dc._desktop_control("find_element", description="dismiss")
    assert '"id":"0.3.0"' in out
    out = dc._desktop_control("find_element", role="AXButton", index=1)
    assert '"title":"Cancel"' in out


@needs_frameworks
def test_find_element_not_found_lists_roles(tree, rec):
    out = dc._desktop_control("find_element", title="Nonexistent")
    assert out.startswith("error: element not found in Notes")
    assert "AXButton×2" in out
    assert "read_ui_tree" in out
    assert dc._desktop_control("find_element").startswith("error: give at least one of")


@needs_frameworks
def test_element_id_resolution_and_errors(tree, rec):
    out = dc._desktop_control("find_element", element_id="0.3.0")
    assert '"title":"Cancel"' in out
    out = dc._desktop_control("click_element", element_id="0.9")
    assert out.startswith("error: element_id '0.9' does not resolve")
    assert "5 children" in out
    assert dc._desktop_control("click_element", element_id="x.y").startswith("error: invalid element_id")
    assert dc._desktop_control("click_element", element_id="1.0").startswith("error: invalid element_id")
    assert rec.total == 0


@needs_frameworks
def test_click_element_uses_ax_press_when_supported(tree, rec):
    out = dc._desktop_control("click_element", title="OK")
    assert '"method":"ax_press"' in out and '"coords":[140.0,215.0]' in out
    assert tree["ok"].performed == [dc.kAXPressAction]
    assert rec.mouse == []


@needs_frameworks
def test_click_element_falls_back_to_cg_click_at_center(tree, rec):
    out = dc._desktop_control("click_element", title="Cancel")
    assert '"method":"cg_click"' in out
    assert [m[2] for m in rec.mouse] == [dc.kCGEventMouseMoved, dc.kCGEventLeftMouseDown, dc.kCGEventLeftMouseUp]
    assert all((m[0], m[1]) == (240.0, 215.0) for m in rec.mouse)  # center of (200,200)+(80,30)


@needs_frameworks
def test_click_element_allowed_under_secure_input_but_needs_trust(tree, rec, monkeypatch):
    monkeypatch.setattr(dc, "_secure_input_active", lambda: True)
    assert '"ok":true' in dc._desktop_control("click_element", title="Cancel")
    monkeypatch.setattr(dc, "_is_trusted", lambda: False)
    assert dc._desktop_control("click_element", title="Cancel").startswith("error: Accessibility permission")


@needs_frameworks
def test_click_element_dry_run_and_not_found(tree, rec):
    out = dc._desktop_control("click_element", title="Cancel", dry_run=True)
    assert "dry run" in out and "would click element 0.3.0" in out
    assert rec.total == 0
    out = dc._desktop_control("click_element", title="Missing")
    assert out.startswith("error: element not found")
    assert "look_at_screen" in out


@needs_frameworks
def test_type_into_element_refuses_secure_text_field(tree, rec):
    out = dc._desktop_control("type_into_element", title="Password", text="hunter2")
    assert out == dc._SECURE_FIELD_ERROR
    assert rec.total == 0


@needs_frameworks
def test_type_into_element_clicks_to_focus_then_types(tree, rec):
    tree["name"].attrs[dc.kAXValueAttribute] = "Harsh"  # what the field reads back afterwards
    out = dc._desktop_control("type_into_element", title="Name", text="Harsh")
    assert '"typed_chars":5' in out and '"verified":true' in out
    assert [m[2] for m in rec.mouse] == [dc.kCGEventMouseMoved, dc.kCGEventLeftMouseDown, dc.kCGEventLeftMouseUp]
    assert (rec.mouse[0][0], rec.mouse[0][1]) == (200.0, 312.0)
    assert rec.unicode == list("Harsh")


@needs_frameworks
def test_type_into_element_refuses_when_secure_input_turns_on_after_focus(tree, rec, monkeypatch):
    monkeypatch.setattr(dc, "_secure_input_active", lambda: True)
    out = dc._desktop_control("type_into_element", title="Name", text="x")
    assert out == dc._SECURE_INPUT_ERROR
    assert rec.unicode == []  # focus click happened, but no characters


@needs_frameworks
def test_list_windows_via_ax_when_trusted(tree, rec, monkeypatch):
    win = tree["window"]
    win.attrs[dc.kAXWindowsAttribute] = None
    app_el = _FakeEl("AXApplication", children=[])
    app_el.attrs[dc.kAXWindowsAttribute] = [win]
    app_el.attrs[dc.kAXFocusedWindowAttribute] = win
    monkeypatch.setattr(dc, "_app_element", lambda pid: app_el)
    out = dc._desktop_control("list_windows", app_name="notes")
    assert '"title":"Untitled"' in out and '"focused":true' in out and '"pid":42' in out


def test_list_windows_falls_back_to_window_server_when_untrusted(monkeypatch):
    monkeypatch.setattr(dc, "_FRAMEWORKS_AVAILABLE", True)
    monkeypatch.setattr(dc, "_is_trusted", lambda: False)
    monkeypatch.setattr(
        dc,
        "_windows_via_cg",
        lambda app_name: [{"app": "Finder", "title": None, "bounds": [0.0, 0.0, 1.0, 1.0], "layer": 0, "id": 99, "pid": 7}],
    )
    out = dc._desktop_control("list_windows")
    assert out.startswith("note: Accessibility permission not granted")
    assert "Screen Recording" in out
    assert '"app":"Finder"' in out
    assert '"id":99' in out and '"pid":7' in out


def test_find_cg_window_resolution_and_ambiguity(monkeypatch):
    wins = [
        {"app": "WhatsApp", "title": "Alice", "bounds": [0, 0, 100, 100], "layer": 0, "id": 11, "pid": 50},
        {"app": "WhatsApp", "title": "Bob", "bounds": [10, 10, 100, 100], "layer": 0, "id": 22, "pid": 50},
        {"app": "Slack", "title": "general", "bounds": [20, 20, 100, 100], "layer": 0, "id": 33, "pid": 60},
    ]
    monkeypatch.setattr(dc, "_windows_via_cg", lambda app_name: [
        w for w in wins if not app_name or app_name.lower() in w["app"].lower()
    ] if app_name else list(wins))
    got = dc._find_cg_window(window_id=22)
    assert got["id"] == 22 and got["title"] == "Bob"
    got = dc._find_cg_window(app_name="WhatsApp", window_title="ali")
    assert got["id"] == 11
    err = dc._find_cg_window(app_name="WhatsApp")
    assert err.startswith("error: multiple windows match")
    assert "id 11" in err and "id 22" in err
    err = dc._find_cg_window(window_id=999, app_name="Slack")
    assert "window_id=999" in err and "id 33" in err


def test_look_at_window_returns_analyze_answer_without_activating(monkeypatch, rec):
    fake_win = {"app": "WhatsApp", "title": "Alice", "bounds": [0, 0, 200, 200], "layer": 0, "id": 55, "pid": 50}
    monkeypatch.setattr(dc, "_find_cg_window", lambda **k: fake_win)
    monkeypatch.setattr(dc, "_screen_recording_ok", lambda: True)
    monkeypatch.setattr(dc, "_capture_window_screenshot", lambda wid, path: None)

    def fake_sips(args, capture_output=True, timeout=20):
        path = args[-1]
        with open(path, "wb") as f:
            f.write(base64.b64decode(_PNG_B64))
        class R:
            returncode = 0
        return R()

    monkeypatch.setattr(dc.subprocess, "run", fake_sips)
    monkeypatch.setattr(dc, "analyze", lambda img, q, ctx=None: f"ANSWER:{q}:{ctx}")
    out = dc._desktop_control("look_at_window", question="who is this?", app_name="WhatsApp")
    assert out.startswith("ANSWER:who is this?:Captured window 'Alice'")
    assert "window id 55" in out
    assert rec.activated == []
    assert rec.total == 0


def test_look_at_window_needs_screen_recording(monkeypatch, rec):
    monkeypatch.setattr(dc, "_screen_recording_ok", lambda: False)
    out = dc._desktop_control("look_at_window", question="hi", window_id=1)
    assert out.startswith("error: look_at_window needs Screen Recording permission")
    assert rec.total == 0


@needs_frameworks
def test_click_element_silent_uses_ax_press(tree, rec):
    out = dc._desktop_control("click_element", title="OK", silent=True)
    assert '"method":"ax_press_silent"' in out
    assert tree["ok"].performed == [dc.kAXPressAction]
    assert rec.mouse == []
    assert rec.activated == []


@needs_frameworks
def test_click_element_silent_cg_to_pid_when_no_ax_press(tree, rec, monkeypatch):
    clicked = []
    monkeypatch.setattr(
        dc,
        "_click_points_to_pid",
        lambda pid, x, y, button="left", clicks=1: clicked.append((pid, x, y, button, clicks)),
    )
    out = dc._desktop_control("click_element", title="Cancel", silent=True)
    assert '"method":"cg_click_to_pid"' in out
    assert clicked == [(42, 240.0, 215.0, "left", 1)]
    assert rec.mouse == []
    assert rec.activated == []


@needs_frameworks
def test_click_element_silent_unsupported_without_activate(tree, rec, monkeypatch):
    ghost = _FakeEl("AXButton", title="GhostBtn", pos=(0, 0), size=(10, 10), actions=[])
    ghost.attrs[dc.kAXPositionAttribute] = None
    ghost.attrs[dc.kAXSizeAttribute] = None
    tree["window"].attrs[dc.kAXChildrenAttribute] = [ghost]
    out = dc._desktop_control("click_element", title="GhostBtn", silent=True)
    assert out.startswith("unsupported: silent interaction")
    assert "activate=true" in out
    assert rec.activated == []
    assert rec.mouse == []


@needs_frameworks
def test_click_element_silent_activate_fallback(tree, rec, monkeypatch):
    ghost = _FakeEl("AXButton", title="GhostBtn", pos=(0, 0), size=(10, 10), actions=[])
    ghost.attrs[dc.kAXPositionAttribute] = None
    ghost.attrs[dc.kAXSizeAttribute] = None
    tree["window"].attrs[dc.kAXChildrenAttribute] = [ghost]
    monkeypatch.setattr(
        dc,
        "_click_element_nonsilent",
        lambda el, info, app, dry_run=False: dc._json_dump(
            {"ok": True, "clicked": "GhostBtn", "id": info["id"], "app": app["name"], "method": "cg_click"}
        ),
    )
    out = dc._desktop_control("click_element", title="GhostBtn", silent=True, activate=True)
    assert '"method":"activated_fallback"' in out
    assert 42 in rec.activated


@needs_frameworks
def test_type_into_element_silent_ax_set_value(tree, rec, monkeypatch):
    tree["name"].attrs[dc.kAXValueAttribute] = "hi"
    out = dc._desktop_control("type_into_element", title="Name", text="hi", silent=True)
    assert '"method":"ax_set_value"' in out
    assert tree["name"].sets
    assert rec.unicode == []
    assert rec.keys == []
    assert rec.activated == []


@needs_frameworks
def test_type_into_element_silent_unsupported_when_set_fails(tree, rec, monkeypatch):
    monkeypatch.setattr(dc, "_ax_set", lambda el, attr, value: dc.kAXErrorAttributeUnsupported)
    out = dc._desktop_control("type_into_element", title="Name", text="hi", silent=True)
    assert out.startswith("unsupported: silent typing")
    assert rec.activated == []


# ------------------------------------------------------------- apps


def test_activate_running_app_case_insensitive(rec):
    out = dc._desktop_control("activate_app", app_name="FINDER")
    assert '"action":"activated"' in out and '"pid":7' in out
    assert rec.activated == [7] and rec.launched == []


def test_activate_app_launches_when_not_running(rec, monkeypatch):
    calls = {"n": 0}
    base = [{"name": "Finder", "pid": 7, "bundle_id": "com.apple.finder"}]

    def apps():
        calls["n"] += 1
        return base + ([{"name": "TextEdit", "pid": 99, "bundle_id": "com.apple.TextEdit"}] if calls["n"] > 1 else [])

    monkeypatch.setattr(dc, "_running_apps", apps)
    monkeypatch.setattr(dc.time, "monotonic", lambda: 0.0)
    out = dc._desktop_control("launch_app", app_name="TextEdit")
    assert '"action":"launched"' in out and '"pid":99' in out
    assert rec.launched == ["TextEdit"]


def test_launch_failure_is_clear_error(rec, monkeypatch):
    monkeypatch.setattr(dc, "_launch_app", lambda name: False)
    out = dc._desktop_control("launch_app", app_name="NoSuchApp")
    assert out.startswith("error: could not launch 'NoSuchApp'")
    assert dc._desktop_control("activate_app").startswith("error: app_name is required")


def test_resolve_app_ambiguous(rec, monkeypatch):
    monkeypatch.setattr(dc, "_running_apps", lambda: [
        {"name": "Google Chrome", "pid": 1, "bundle_id": "a"},
        {"name": "Google Chrome Canary", "pid": 2, "bundle_id": "b"},
    ])
    assert dc._desktop_control("activate_app", app_name="chrome").startswith("error: app name 'chrome' is ambiguous")
    assert dc._desktop_control("activate_app", app_name="google chrome") .count('"pid":1') == 1


# ------------------------------------------------------------- vision


def test_fraction_to_points_mapping():
    assert dc._fraction_to_points(0.5, 0.5, (0, 0, 1470, 956)) == (735.0, 478.0)
    assert dc._fraction_to_points(0.0, 1.0, (0, 0, 1470, 956)) == (0.0, 956.0)
    # clamped, and honours a non-zero origin
    assert dc._fraction_to_points(1.7, -0.2, (100, 50, 200, 100)) == (300.0, 50.0)


def test_extract_json_robust():
    assert dc._extract_json('Sure: {"x": 0.42, "y": 0.63, "note": "Send"} — done') == {"x": 0.42, "y": 0.63, "note": "Send"}
    assert dc._extract_json("no json here") is None
    assert dc._extract_json("") is None
    assert dc._extract_json('```json\n{"error": "not visible"}\n```') == {"error": "not visible"}


def test_look_at_screen_reuses_capture_and_analyze(monkeypatch, rec):
    seen = {}
    monkeypatch.setattr(dc, "_is_trusted", lambda: False)  # vision needs no AX trust
    import orchestrator.vision as vision

    monkeypatch.setattr(vision, "capture_screen", lambda region="full": (_PNG_B64, None))
    monkeypatch.setattr(vision, "on_screen_context", lambda: "Frontmost app: Notes")
    monkeypatch.setattr(vision, "analyze", lambda img, q, ctx=None: seen.update(img=img, q=q, ctx=ctx) or "A notes window with a draft")
    out = dc._desktop_control("look_at_screen", question="what is on my screen")
    assert out == "A notes window with a draft"
    assert seen["img"] == _PNG_B64 and seen["q"] == "what is on my screen"


def test_look_at_region_only_pops_selector_on_explicit_intent(monkeypatch, rec):
    regions = []
    monkeypatch.setattr(dc, "capture_screen", lambda region="full": (regions.append(region), (_PNG_B64, None))[1])
    monkeypatch.setattr(dc, "on_screen_context", lambda: "ctx")
    monkeypatch.setattr(dc, "analyze", lambda img, q, ctx=None: f"answer to {q}")
    assert dc._desktop_control("look_at_region", question="what does this error mean", region="region") == "answer to what does this error mean"
    assert dc._desktop_control("look_at_region", question="let me select the part I mean", region="region").startswith("answer to")
    assert regions == ["full", "region"]


def test_look_at_region_passes_capture_error(monkeypatch, rec):
    monkeypatch.setattr(dc, "capture_screen", lambda region="full": (None, "error: couldn't capture the screen — macOS needs Screen Recording permission."))
    out = dc._desktop_control("look_at_region", question="hi")
    assert out.startswith("error: couldn't capture the screen")


def test_click_where_vision_says_maps_normalized_to_points_and_clicks(monkeypatch, rec):
    seen = {}
    monkeypatch.setattr(dc, "capture_screen", lambda region="full": (_PNG_B64, None))
    monkeypatch.setattr(dc, "on_screen_context", lambda: "Frontmost app: Notes")

    def fake_analyze(img, question, ctx=None):
        seen["q"] = question
        return 'Here you go: {"x": 0.5, "y": 0.25, "note": "the blue Send button"}'

    monkeypatch.setattr(dc, "analyze", fake_analyze)
    out = dc._desktop_control("click_where_vision_says", description="the Send button")
    assert "NORMALIZED" in seen["q"] and "0 and 1" in seen["q"] and "the Send button" in seen["q"]
    assert '"clicked_at":[735.0,239.0]' in out and '"normalized":[0.5,0.25]' in out
    assert '"vision_note":"the blue Send button"' in out
    kinds = [m[2] for m in rec.mouse]
    assert kinds == [dc.kCGEventMouseMoved, dc.kCGEventLeftMouseDown, dc.kCGEventLeftMouseUp]
    assert all((m[0], m[1]) == (735.0, 239.0) for m in rec.mouse)


def test_click_where_vision_says_does_not_click_when_not_found(monkeypatch, rec):
    monkeypatch.setattr(dc, "capture_screen", lambda region="full": (_PNG_B64, None))
    monkeypatch.setattr(dc, "on_screen_context", lambda: "ctx")
    monkeypatch.setattr(dc, "analyze", lambda img, q, ctx=None: '{"error": "no Send button is visible"}')
    out = dc._desktop_control("click_where_vision_says", description="the Send button")
    assert out.startswith("error: vision could not locate")
    assert "Nothing was clicked" in out
    assert rec.total == 0
    monkeypatch.setattr(dc, "analyze", lambda img, q, ctx=None: '{"x": 640, "y": 300}')
    assert "non-normalized" in dc._desktop_control("click_where_vision_says", description="x")
    monkeypatch.setattr(dc, "analyze", lambda img, q, ctx=None: "I think it is near the top")
    assert dc._desktop_control("click_where_vision_says", description="x").startswith("error: vision did not return coordinates")
    assert rec.total == 0


def test_click_where_vision_says_dry_run_and_capture_error(monkeypatch, rec):
    monkeypatch.setattr(dc, "capture_screen", lambda region="full": (_PNG_B64, None))
    monkeypatch.setattr(dc, "on_screen_context", lambda: "ctx")
    monkeypatch.setattr(dc, "analyze", lambda img, q, ctx=None: '{"x": 0.1, "y": 0.1}')
    out = dc._desktop_control("click_where_vision_says", description="thing", dry_run=True)
    assert "dry run" in out and "(147.0, 95.6)" in out
    assert rec.total == 0
    monkeypatch.setattr(dc, "capture_screen", lambda region="full": (None, "error: screen capture produced no image."))
    assert dc._desktop_control("click_where_vision_says", description="thing") == "error: screen capture produced no image."
    assert dc._desktop_control("click_where_vision_says").startswith("error: description is required")


# ------------------------------------------------------------- misc helpers


def test_handler_exceptions_become_error_strings(rec, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(dc, "_click_points", boom)
    assert dc._desktop_control("click_at", x=1, y=1) == "error: click_at failed: kaboom"


def test_unpack_ax_value_variants():
    assert dc._unpack_ax_value((3, 4)) == (3.0, 4.0)
    assert dc._unpack_ax_value(None) is None

    class P:
        x, y = 5.5, 6.5

    assert dc._unpack_ax_value(P()) == (5.5, 6.5)

    class R:
        def __repr__(self):
            return "<AXValue 0x1 {value = x:10.000000 y:20.000000 type = kAXValueCGPointType}>"

    assert dc._unpack_ax_value(R()) == (10.0, 20.0)


def test_secure_input_probe_never_raises(monkeypatch):
    monkeypatch.setattr(dc, "_SECURE_INPUT_LIBS", ("/nonexistent/lib",))
    assert dc._secure_input_active() is False


# ---- AX reliability: role-relaxed fallback + a11y-enable caching -------------

def test_find_element_relaxes_wrong_role(monkeypatch):
    import orchestrator.tools.desktop_control as dc
    app = {"name": "TestApp", "pid": 1, "bundle_id": "x"}
    monkeypatch.setattr(dc, "_resolve_app", lambda n=None: app)
    monkeypatch.setattr(dc, "_app_element", lambda pid: object())
    monkeypatch.setattr(dc, "_ensure_ax_enabled", lambda pid, el: None)
    monkeypatch.setattr(dc, "_root_window", lambda el, window_title=None, app=None: object())
    # a control whose real role is AXStaticText, not the AXButton the caller guessed
    node = {"id": "0.2", "role": "AXStaticText", "title": "New meeting"}
    monkeypatch.setattr(dc, "_walk_tree", lambda root, d, i: ([node], {"0.2": object()}))
    got = dc._locate_element(role="AXButton", title="New meeting")
    assert not isinstance(got, str), got  # found via relaxed match, not an error
    _el, info, _app = got
    assert info["role"] == "AXStaticText" and "note" in info


def test_ensure_ax_enabled_is_one_time(monkeypatch):
    import orchestrator.tools.desktop_control as dc
    dc._ax_enabled_pids.discard(4242)
    calls = []
    monkeypatch.setattr(dc, "_ax_set", lambda el, attr, val: calls.append(attr) or dc.kAXErrorSuccess)
    monkeypatch.setattr(dc.time, "sleep", lambda s: None)
    dc._ensure_ax_enabled(4242, object())
    first = len(calls)
    dc._ensure_ax_enabled(4242, object())  # cached — no more sets
    assert first >= 1 and len(calls) == first
    dc._ax_enabled_pids.discard(4242)


# ---- OCR-precise text clicking -------------------------------------------

_FAKE_BOXES = [
    {"text": "Start", "x": 1130, "y": 1080, "w": 100, "h": 30, "cx": 1180, "cy": 1095, "conf": 0.98},
    {"text": "Audio", "x": 690, "y": 850, "w": 60, "h": 20, "cx": 720, "cy": 860, "conf": 0.97},
    {"text": "Audio", "x": 690, "y": 500, "w": 60, "h": 20, "cx": 720, "cy": 510, "conf": 0.9},
]


def test_find_text_and_click_text(monkeypatch):
    import orchestrator.tools.desktop_control as dc
    monkeypatch.setattr(dc._ocr, "ocr_screen", lambda region=None: (list(_FAKE_BOXES), None))
    monkeypatch.setattr(dc, "_input_guards", lambda: None)
    clicked = []
    monkeypatch.setattr(dc, "_click_points", lambda x, y, b="left", n=1: clicked.append((x, y, b, n)))

    import json
    r = json.loads(dc._act_find_text(text="start"))
    assert r["count"] == 1 and r["matches"][0]["center"] == [1180, 1095]

    # precise click at the OCR box centre (not an LLM guess)
    out = dc._act_click_text(text="Start")
    assert "1180, 1095" in out and clicked == [(1180, 1095, "left", 1)]

    # occurrence picks the Nth of duplicate labels
    clicked.clear()
    dc._act_click_text(text="Audio", occurrence=1)
    assert clicked == [(720, 510, "left", 1)]

    # dry run never clicks
    clicked.clear()
    assert "dry run" in dc._act_click_text(text="Start", dry_run=True) and clicked == []

    # no match -> helpful error, no click
    clicked.clear()
    assert dc._act_click_text(text="Nope").startswith("error:") and clicked == []


def test_ocr_degrades_when_unavailable(monkeypatch):
    from orchestrator import ocr
    monkeypatch.setattr(ocr, "_OCR_AVAILABLE", False, raising=False)
    monkeypatch.setattr(ocr, "_OCR_ERROR", "no framework", raising=False)
    boxes, err = ocr.ocr_screen()
    assert boxes == [] and err and "unavailable" in err


# ---- activate fallback + element-ids pinned to the tree they came from --------

def test_activate_falls_back_to_applescript(monkeypatch):
    import orchestrator.tools.desktop_control as dc
    app = {"name": "zoom.us", "pid": 7, "bundle_id": "us.zoom.xos"}
    monkeypatch.setattr(dc, "_require_frameworks", lambda: None)
    monkeypatch.setattr(dc, "_resolve_app", lambda n: app)
    monkeypatch.setattr(dc, "_activate_pid", lambda pid: False)  # AppKit refuses (Zoom)
    calls = []
    monkeypatch.setattr(dc, "_activate_via_applescript", lambda n, b=None: calls.append((n, b)) or True)
    import json
    out = json.loads(dc._activate_or_launch("zoom.us", dry_run=False))
    assert out["ok"] is True and out["action"] == "activated" and calls == [("zoom.us", "us.zoom.xos")]
    # both refuse -> honest error, no crash
    monkeypatch.setattr(dc, "_activate_via_applescript", lambda n, b=None: False)
    assert dc._activate_or_launch("zoom.us", dry_run=False).startswith("error:")


def test_element_id_resolves_against_the_tree_it_came_from(monkeypatch):
    import orchestrator.tools.desktop_control as dc
    app = {"name": "zoom.us", "pid": 9, "bundle_id": "x"}
    read_window, click_window = object(), object()   # focus moved between read and click
    sentinel = object()                                # the real element from the read
    monkeypatch.setattr(dc, "_require_frameworks", lambda: None)
    monkeypatch.setattr(dc, "_require_trusted", lambda: None)
    monkeypatch.setattr(dc, "_resolve_app", lambda n=None: app)
    monkeypatch.setattr(dc, "_app_element", lambda pid: object())
    monkeypatch.setattr(dc, "_ensure_ax_enabled", lambda pid, el: None)
    windows = iter([read_window, click_window])
    monkeypatch.setattr(dc, "_root_window", lambda el, window_title=None, app=None: next(windows))
    node = {"id": "0.7", "role": "AXButton", "title": "Participants"}
    monkeypatch.setattr(dc, "_walk_tree", lambda root, d, i: ([node], {"0.7": sentinel}))
    monkeypatch.setattr(dc, "_ax_attr", lambda el, name, default=None: "AXButton" if el is sentinel else default)
    monkeypatch.setattr(dc, "_element_info", lambda el, nid: dict(node) if el is sentinel else None)
    # the OLD path (re-walk from the focused window) must NOT be used when the cache has it
    monkeypatch.setattr(dc, "_resolve_element_id", lambda root, eid: "error: should not re-walk")
    dc._last_tree.pop(9, None)
    dc._act_read_ui_tree(app_name="zoom.us")          # populates the cache from read_window
    got = dc._locate_element(app_name="zoom.us", element_id="0.7")
    assert not isinstance(got, str), got
    el, info, _ = got
    assert el is sentinel and info["title"] == "Participants"
    dc._last_tree.pop(9, None)
