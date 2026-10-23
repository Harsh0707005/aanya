"""Windows desktop_control, brain-side half.

The Windows device has no vision model, so a look_at_* action returns the
screenshot and click_where_vision_says returns a vision_request; the brain
finishes both in device_exec.execute_desktop_control. A plain {text} payload
(what the Mac sends) must pass through byte-identically."""

from __future__ import annotations

import json
import types

import pytest

from orchestrator import device_exec, device_routing
from orchestrator.device_registry import registry as device_registry
from orchestrator.user_scope import OWNER_USER_ID

PNG = "iVBORw0KGgo="
SCREEN = {"x": 0, "y": 0, "width": 1920, "height": 1080}
DEV = types.SimpleNamespace(user_id=str(OWNER_USER_ID), device_id="pc", name="PC", platform="win32")


@pytest.fixture
def calls(monkeypatch):
    """Scripted device: first call returns `first`; later calls are recorded
    and answer with a click result."""
    seen: list[tuple[str, dict]] = []
    state = {"first": None}

    def fake_call_tool(device, tool_name, args, timeout_s=60.0):
        seen.append((tool_name, dict(args)))
        if len(seen) == 1:
            return state["first"], None
        return {"text": json.dumps({"ok": True, "clicked_at": [args.get("x"), args.get("y")]}), "is_error": False}, None

    monkeypatch.setattr(device_exec, "_call_tool", fake_call_tool)
    return seen, state


@pytest.fixture
def vision(monkeypatch):
    out = {"answer": "It shows Notepad.", "prompts": []}

    def fake_analyze(image_b64, question, context=None):
        out["prompts"].append((image_b64, question, context))
        return out["answer"]

    monkeypatch.setattr("orchestrator.vision.analyze", fake_analyze)
    return out


def test_mac_text_payload_passes_through_unchanged(calls, vision):
    seen, state = calls
    state["first"] = {"text": '{"ok":true,"clicked":"Save"}', "is_error": False}
    out = device_exec.execute_desktop_control(DEV, {"action": "click_element", "title": "Save"})
    assert out == '{"ok":true,"clicked":"Save"}'
    assert len(seen) == 1 and vision["prompts"] == []


def test_look_at_screen_runs_vision_on_the_shipped_pixels(calls, vision):
    seen, state = calls
    state["first"] = {
        "text": "", "is_error": False,
        "images": [{"mime": "image/png", "data": PNG, "label": "full-screen", "width": 1568, "height": 882}],
        "meta": {"context": "Frontmost app: notepad", "question": "what is open?", "note": "", "screen": SCREEN},
    }
    out = device_exec.execute_desktop_control(DEV, {"action": "look_at_screen", "question": "what is open?"})
    assert out == "It shows Notepad."
    img, q, ctx = vision["prompts"][0]
    assert img == PNG and q == "what is open?" and ctx == "Frontmost app: notepad"
    assert len(seen) == 1  # no second device call for a plain look


def test_look_at_region_note_is_prefixed(calls, vision):
    seen, state = calls
    state["first"] = {
        "text": "", "is_error": False, "images": [{"mime": "image/png", "data": PNG}],
        "meta": {"question": "q", "note": "Windows has no drag-to-select capture; the full screen was captured. "},
    }
    out = device_exec.execute_desktop_control(DEV, {"action": "look_at_region", "region": "region", "question": "q"})
    assert out.startswith("Windows has no drag-to-select") and out.endswith("It shows Notepad.")


def test_click_where_vision_says_locates_then_clicks_in_pixels(calls, vision):
    seen, state = calls
    state["first"] = {
        "text": "", "is_error": False, "images": [{"mime": "image/png", "data": PNG, "width": 1568, "height": 882}],
        "vision_request": {"kind": "click", "description": "the Save button", "dry_run": False, "button": "left", "clicks": 1},
        "meta": {"context": "Frontmost app: notepad", "screen": SCREEN, "captured": SCREEN},
    }
    vision["answer"] = '{"x": 0.5, "y": 0.25, "note": "the Save button"}'
    out = device_exec.execute_desktop_control(DEV, {"action": "click_where_vision_says", "description": "the Save button"})
    data = json.loads(out)
    assert data["ok"] is True and data["clicked_at"] == [960, 270]  # 0.5*1920, 0.25*1080 — physical pixels, not image pixels
    assert data["normalized"] == [0.5, 0.25] and data["target"] == "the Save button"
    # The locate prompt is the Mac's proven one, de-Mac'd; then ONE click_at back on the device.
    _img, prompt, _ctx = vision["prompts"][0]
    assert "the Save button" in prompt and "NORMALIZED fractions" in prompt and "Mac" not in prompt
    assert seen[1][0] == "desktop_control"
    assert seen[1][1] == {"action": "click_at", "x": 960, "y": 270, "button": "left", "clicks": 1}


def test_click_where_vision_says_dry_run_clicks_nothing(calls, vision):
    seen, state = calls
    state["first"] = {
        "text": "", "is_error": False, "images": [{"mime": "image/png", "data": PNG}],
        "vision_request": {"kind": "click", "description": "x", "dry_run": True},
        "meta": {"screen": SCREEN},
    }
    vision["answer"] = '{"x": 0.1, "y": 0.1}'
    out = device_exec.execute_desktop_control(DEV, {"action": "click_where_vision_says", "description": "x", "dry_run": True})
    assert out.startswith("dry run: would click at (192, 108)") and len(seen) == 1


def test_click_where_vision_says_vision_cannot_locate(calls, vision):
    seen, state = calls
    state["first"] = {
        "text": "", "is_error": False, "images": [{"mime": "image/png", "data": PNG}],
        "vision_request": {"kind": "click", "description": "a unicorn"}, "meta": {"screen": SCREEN},
    }
    vision["answer"] = '{"error": "nothing like that is visible"}'
    out = device_exec.execute_desktop_control(DEV, {"action": "click_where_vision_says", "description": "a unicorn"})
    assert out.startswith("error: vision could not locate") and "Nothing was clicked" in out
    assert len(seen) == 1

    vision["answer"] = '{"x": 1900, "y": 20}'  # pixels, not fractions
    state["first"]["vision_request"] = {"kind": "click", "description": "y"}
    seen.clear()
    out = device_exec.execute_desktop_control(DEV, {"action": "click_where_vision_says", "description": "y"})
    assert "non-normalized" in out and len(seen) == 1


def test_prompt_block_carries_windows_notes_only_for_a_windows_device(monkeypatch):
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    device_registry.clear()
    try:
        device_registry.register(str(OWNER_USER_ID), "pc", 0, "PC", transport="ws",
                                 capabilities=["run_shell", "terminal", "desktop_control", "screen_capture"], platform="win32")
        block = device_routing.device_prompt_block(str(OWNER_USER_ID))
        assert "WINDOWS DEVICE NOTES" in block and "PowerShell" in block and "UI Automation" in block
        assert "'cmd' is sent as Ctrl" in block
        device_registry.clear()
        device_registry.register(str(OWNER_USER_ID), "mac", 0, "Mac", transport="ws",
                                 capabilities=["run_shell", "desktop_control"], platform="darwin")
        block = device_routing.device_prompt_block(str(OWNER_USER_ID))
        assert "WINDOWS DEVICE NOTES" not in block
    finally:
        device_registry.clear()
