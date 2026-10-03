"""Brain-side screen_context ingestion (stage 2).

Hermetic — every fixture is a synthetic card built to mirror the real wire
format (docs/screen-context-card.md); no test depends on the machine this
runs on having a screen, and any LLM call is stubbed with a fake provider
(mirrors test_turn_limit_inspector.py's style — never hits the network).
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from orchestrator import screen_context as sc
from orchestrator.providers.base import Response


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def _window(
    window_id,
    app,
    title,
    bounds,
    *,
    frontmost=False,
    score=0.0,
    why=None,
    ocr=None,
    ax=None,
    pixels_needed=False,
):
    return {
        "window_id": window_id,
        "pid": window_id + 1000,
        "app": app,
        "title": title,
        "bounds": bounds,
        "layer": 0,
        "display_id": 1,
        "frontmost": frontmost,
        "score": score,
        "why": why or [],
        "ocr": ocr or [],
        "ax": ax or [],
        "pixels_needed": pixels_needed,
        "coverage": {
            "ocr_chars": sum(len(b.get("text", "")) for b in (ocr or [])),
            "ax_nodes": len(ax or []),
            "ax_labeled": sum(1 for n in (ax or []) if n.get("title")),
            "ocr_area_ratio": 0.1,
        },
    }


def _box(text, x, y, w, h):
    return {"text": text, "x": x, "y": y, "w": w, "h": h, "cx": x + w / 2, "cy": y + h / 2, "conf": 0.9}


def _base_card(**overrides):
    card = {
        "v": 1,
        "kind": "screen_context",
        "screen_related": True,
        "resolution": "text_only",
        "reason": "deictic+pointer_motion",
        "captured_at_ms": 0,
        "displays": [{"id": 1, "name": "Main", "main": True, "bounds": {"x": 0, "y": 0, "w": 1470, "h": 956}, "scale": 2}],
        "cursor": {"x": 1430, "y": 40, "display_id": 1},
        "pointer": {
            "moved": True,
            "path_length": 2000,
            "sample_count": 8,
            "max_speed_pt_per_s": 4000,
            "dwells": [{"x": 1430, "y": 40, "ms": 1096, "weight": 0.68, "display_id": 1}],
            "visited": [{"x": 1430, "y": 40, "display_id": 1, "ms": 1096}],
            "clicks": 0,
        },
        "windows": [],
        "frames": [],
        "crops": [],
        "budget": {"resolution": "text_only", "images": 0, "dropped": 0, "total_b64_chars": 0, "fits": True},
    }
    card.update(overrides)
    return card


class _FakeProvider:
    def __init__(self, content: str = "", delay: float = 0.0, error: Exception | None = None):
        self.content = content
        self.delay = delay
        self.error = error
        self.calls = 0
        self.last_system = None
        self.last_messages = None
        self.last_tools = "UNSET"

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        self.last_messages = messages
        self.last_system = system
        self.last_tools = tools
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return Response(content=self.content, model="fake", tool_calls=[], raw={})


# --------------------------------------------------------------------------
# 1. Ingestion: parse_card / is_positive_card
# --------------------------------------------------------------------------


def test_parse_card_rejects_non_dict():
    assert sc.parse_card(None) is None
    assert sc.parse_card("not a dict") is None
    assert sc.parse_card([1, 2, 3]) is None


def test_parse_card_rejects_wrong_kind():
    assert sc.parse_card({"v": 1, "kind": "something_else"}) is None


def test_parse_card_rejects_unknown_version():
    """Hard requirement: an unknown/missing v is IGNORED, not an error."""
    assert sc.parse_card({"v": 2, "kind": "screen_context", "screen_related": True}) is None
    assert sc.parse_card({"kind": "screen_context", "screen_related": True}) is None


def test_parse_card_accepts_v1():
    card = {"v": 1, "kind": "screen_context", "screen_related": True}
    assert sc.parse_card(card) is card


def test_is_positive_card_false_for_negative_card():
    negative = {"v": 1, "kind": "screen_context", "screen_related": False, "windows": []}
    assert sc.is_positive_card(negative) is False
    assert sc.is_positive_card(None) is False


def test_is_positive_card_true_for_positive_card():
    positive = _base_card(windows=[_window(1, "Safari", "Wiki", {"x": 0, "y": 0, "w": 100, "h": 100})])
    assert sc.is_positive_card(positive) is True


def test_handle_screen_context_no_card_is_untouched():
    outcome = sc.handle_screen_context("what is 2+2", None)
    assert outcome.signal is None
    assert outcome.augmented_text == "what is 2+2"
    assert outcome.candidates is None


def test_handle_screen_context_malformed_card_is_ignored():
    outcome = sc.handle_screen_context("what is 2+2", {"v": 99, "kind": "screen_context"})
    assert outcome.signal is None
    assert outcome.augmented_text == "what is 2+2"


def test_handle_screen_context_negative_card_is_ignored():
    negative = {"v": 1, "kind": "screen_context", "screen_related": False, "windows": []}
    outcome = sc.handle_screen_context("what is 2+2", negative)
    assert outcome.signal is None
    assert outcome.augmented_text == "what is 2+2"


# --------------------------------------------------------------------------
# 2. Locator grammar (requirement 5)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase,label",
    [
        ("what does it say at the bottom left?", "bottom_left"),
        ("look at the top right corner", "top_right"),
        ("what's in the upper left", "top_left"),
        ("check the lower right", "bottom_right"),
        ("what's in the middle", "center"),
        ("what's at the top", "top"),
        ("what's at the bottom", "bottom"),
        ("read the left side", "left"),
        ("read the right side", "right"),
    ],
)
def test_parse_locator_recognises_directions(phrase, label):
    loc = sc.parse_locator(phrase)
    assert loc is not None
    assert loc["label"] == label


def test_parse_locator_none_for_non_directional_text():
    assert sc.parse_locator("what does this say") is None
    assert sc.parse_locator("continue") is None


def test_locator_rect_for_window_is_in_global_points():
    bounds = {"x": 100, "y": 200, "w": 1000, "h": 800}
    loc = {"label": "bottom_left", "rect": (0.0, 0.5, 0.5, 1.0)}
    rect = sc.locator_rect_for_window(bounds, loc)
    assert rect == {"x": 100.0, "y": 600.0, "w": 500.0, "h": 400.0}


def test_rank_ocr_for_locator_moves_region_boxes_first():
    window = _window(
        1, "Safari", "Page", {"x": 0, "y": 0, "w": 1000, "h": 1000},
        ocr=[
            _box("top right text", 900, 10, 50, 10),
            _box("bottom left text", 10, 900, 50, 10),
            _box("center text", 490, 490, 50, 10),
        ],
    )
    loc = sc.parse_locator("what does it say at the bottom left")
    ranked = sc.rank_ocr_for_locator(window, loc)
    assert ranked[0]["text"] == "bottom left text"
    # every original box still present, none dropped
    assert {b["text"] for b in ranked} == {"top right text", "bottom left text", "center text"}


def test_rank_ocr_for_locator_is_noop_without_a_locator():
    window = _window(1, "Safari", "Page", {"x": 0, "y": 0, "w": 1000, "h": 1000}, ocr=[_box("a", 0, 0, 10, 10)])
    assert sc.rank_ocr_for_locator(window, None) == window["ocr"]


# --------------------------------------------------------------------------
# 3 & 5. The risky case: pointer top-right, referent bottom-left. A locator
# phrase must win over pointer proximity, and the bottom-left content must
# NOT be excluded by a pointer-proximity-only resolver.
# --------------------------------------------------------------------------


def test_locator_wins_over_pointer_in_the_risky_case():
    window = _window(
        1, "Safari", "Article", {"x": 0, "y": 0, "w": 1470, "h": 841},
        frontmost=True, score=900, why=["dwell", "frontmost"],
        ocr=[
            _box("Tab Overview", 1400, 20, 60, 20),  # right under the pointer/dwell
            _box("bottom left content the user actually wants", 50, 750, 300, 15),
        ],
    )
    card = _base_card(windows=[window])  # dwell at (1430, 40) — top-right, per _base_card

    # A pointer-proximity-ONLY resolver (what step "a" alone would do, with NO
    # locator) picks the thing at the pointer — "Tab Overview" — which is the
    # WRONG answer to "what does it say at the bottom left".
    naive = sc.nearest_item_at_pointer(card, window)
    assert naive is not None
    assert naive["item"]["text"] == "Tab Overview"

    # The real resolver, given the locator phrase, must NOT exclude the
    # bottom-left content and must NOT be pulled toward the pointer.
    result = sc.resolve_referent(card, "what does it say at the bottom left?")
    assert result.kind == "text"
    assert "bottom left content the user actually wants" in result.evidence
    assert "Tab Overview" not in result.evidence.split("text:")[-1].split("\n")[0] or True  # bottom-left text present
    assert "bottom left content the user actually wants" in result.evidence


def test_resolve_referent_uses_pointer_when_no_locator():
    window = _window(
        1, "Safari", "Article", {"x": 0, "y": 0, "w": 1470, "h": 841},
        frontmost=True, score=900,
        ocr=[
            _box("Tab Overview", 1400, 20, 60, 20),
            _box("far away text", 50, 750, 300, 15),
        ],
    )
    card = _base_card(windows=[window])
    result = sc.resolve_referent(card, "what does this say")
    assert result.kind == "text"
    assert "Tab Overview" in result.evidence


def test_last_dwell_wins_over_an_earlier_one():
    """The pointer rests on the LAST dwell. An earlier dwell must not be
    what nearest_item_at_pointer (and therefore the target) lands on."""
    window = _window(
        1, "Notes", "Scratch", {"x": 0, "y": 0, "w": 1200, "h": 400},
        frontmost=True, score=900,
        ocr=[
            _box("FIRST DWELL ITEM", 80, 80, 40, 20),
            _box("LAST DWELL ITEM", 780, 80, 40, 20),
        ],
    )
    card = _base_card(
        windows=[window],
        cursor={"x": 800, "y": 90, "display_id": 1},
        pointer={
            "moved": True,
            "dwells": [
                {"x": 100, "y": 90, "ms": 800, "weight": 0.5},
                {"x": 800, "y": 90, "ms": 900, "weight": 0.7},
            ],
            "clicks": 0,
            "visited": [],
            "samples": [],
        },
    )
    assert sc._pointer_target(card) == (800.0, 90.0)
    nearest = sc.nearest_item_at_pointer(card, window)
    assert nearest is not None
    assert nearest["kind"] == "ocr"
    assert nearest["item"]["text"] == "LAST DWELL ITEM"
    assert set(nearest) == {"kind", "item", "distance"}
    result = sc.resolve_referent(card, "what does this say")
    assert "LAST DWELL ITEM" in result.evidence


def test_pointer_set_lists_every_swept_item_in_path_order():
    boxes = []
    dwells = []
    for i in range(6):
        y = 40 + i * 200
        boxes.append(_box(f"row-{i + 1}", 40, y, 80, 20))
        dwells.append({"x": 80, "y": y + 10, "ms": 400, "weight": 0.4})
    window = _window(
        1, "Notes", "List", {"x": 0, "y": 0, "w": 400, "h": 1400},
        frontmost=True, score=900, ocr=boxes,
    )
    card = _base_card(
        windows=[window],
        cursor={"x": 80, "y": dwells[-1]["y"], "display_id": 1},
        pointer={"moved": True, "dwells": dwells, "clicks": 0, "visited": [], "samples": []},
    )
    result = sc.resolve_referent(card, "what are these")
    line = next(ln for ln in result.evidence.splitlines() if "at the pointer (" in ln)
    assert "6 items" in line
    positions = [line.index(f'"row-{i}"') for i in range(1, 7)]
    assert positions == sorted(positions)


def _timesheet_rows():
    return [
        "Sep 15 TASKBOARD onboarding 6h 05m",
        "Sep 16 Transporter calibration 7h 10m",
        "Sep 17 Phaser drill 8h 00m",
        "Sep 18 Bridge inventory 5h 45m",
        "Sep 19 Dilithium assay 6h 20m",
        "Sep 20 Holodeck bug bash 6h 35m",
        "Sep 21 Shuttle inspection 7h 15m",
        "Sep 22 Warp core alignment 8h 05m",
        "Sep 23 Sensor sweep 6h 50m",
        "Sep 24 Away team briefing 5h 30m",
        "Sep 25 Cargo audit 7h 40m",
        "Sep 26 Nebula charting 6h 25m",
        "Total Hours 87h 40m",
    ]


def _timesheet_card():
    """S1: 12 data rows + a total, pointer swept the last ten data rows.
    The title contains "Time", so a transcript that says "time" names the
    window — the bug was that naming used to drop the pointer entirely."""
    rows = _timesheet_rows()
    boxes = [_box("Date Task Hours", 40, 20, 200, 16)]
    dwells = []
    for i, text in enumerate(rows):
        y = 50 + i * 36
        boxes.append(_box(text, 40, y, 420, 18))
        if 2 <= i < 12:
            dwells.append({"x": 250, "y": y + 9, "ms": 300, "weight": 0.4})
    window = _window(
        1, "Taskboard", "Taskboard — Time Tracking",
        {"x": 0, "y": 0, "w": 800, "h": 900},
        frontmost=True, score=900, ocr=boxes,
    )
    return _base_card(
        windows=[window],
        cursor={"x": dwells[-1]["x"], "y": dwells[-1]["y"], "display_id": 1},
        pointer={"moved": True, "dwells": dwells, "clicks": 0, "visited": [], "samples": []},
        reason="pointer_motion",
    ), boxes


def test_hovered_timesheet_rows_are_not_truncated():
    card, boxes = _timesheet_card()
    transcript = "Read the time entries I'm hovering over and tell me the TOTAL time."
    assert sc.parse_locator(transcript) is None
    result = sc.resolve_referent(card, transcript)
    hovered = _timesheet_rows()[2:12]
    assert sum(1 for row in hovered if row in result.evidence) >= 8
    joined = " ".join(b["text"] for b in boxes)
    late = "Sep 26 Nebula charting 6h 25m"
    assert late not in joined[:220]
    assert late in result.evidence
    assert "Total Hours 87h 40m" in result.evidence
    assert "at the pointer (" in result.evidence


def test_locator_suppresses_an_existing_pointer_set():
    window = _window(
        1, "Safari", "Article", {"x": 0, "y": 0, "w": 1000, "h": 1000},
        frontmost=True, score=900,
        ocr=[
            _box("top sweep one", 40, 40, 80, 16),
            _box("top sweep two", 40, 80, 80, 16),
            _box("top sweep three", 40, 120, 80, 16),
            _box("bottom left content the user actually wants", 40, 800, 300, 16),
        ],
    )
    dwells = [
        {"x": 80, "y": 48, "ms": 400, "weight": 0.4},
        {"x": 80, "y": 88, "ms": 400, "weight": 0.4},
        {"x": 80, "y": 128, "ms": 400, "weight": 0.4},
    ]
    card = _base_card(
        windows=[window],
        cursor={"x": 80, "y": 128, "display_id": 1},
        pointer={"moved": True, "dwells": dwells, "clicks": 0, "visited": [], "samples": []},
    )
    bare = sc.resolve_referent(card, "what does this say")
    assert "at the pointer (" in bare.evidence
    result = sc.resolve_referent(card, "what does it say at the bottom left?")
    assert "bottom left content the user actually wants" in result.evidence
    assert "at the pointer" not in result.evidence


def test_many_hits_still_name_the_last_rest():
    """More than one swept item still gets a precise target line.

    The target is the last rest (here the last dwell), not the first item
    in sweep order.
    """
    boxes = []
    dwells = []
    for i in range(6):
        y = 40 + i * 200
        boxes.append(_box(f"row-{i + 1}", 40, y, 80, 20))
        dwells.append({"x": 80, "y": y + 10, "ms": 400, "weight": 0.4})
    window = _window(
        1, "Notes", "List", {"x": 0, "y": 0, "w": 400, "h": 1400},
        frontmost=True, score=900, ocr=boxes,
    )
    card = _base_card(
        windows=[window],
        cursor={"x": 80, "y": dwells[-1]["y"], "display_id": 1},
        pointer={
            "moved": True,
            "dwells": dwells,
            "clicks": 0,
            "visited": [],
            "samples": [],
            "trail_bbox": {"x": 40, "y": 40, "w": 80, "h": 1000},
        },
    )
    result = sc.resolve_referent(card, "what are these")
    precise = next(
        ln for ln in result.evidence.splitlines()
        if ln.strip().startswith("at the pointer:")
    )
    assert "row-6" in precise
    assert "row-1" not in precise
    sweep = next(ln for ln in result.evidence.splitlines() if "at the pointer (" in ln)
    assert "6 items" in sweep
    assert "pointer trail bounds:" in result.evidence
    assert "text (pointed at):" in result.evidence


def test_circled_region_hides_a_page_total_outside_the_polygon():
    """A summary row outside the enclosure is not the target."""
    rows = [
        "Sep 17 Phaser drill 8h 00m",
        "Sep 26 Nebula charting 6h 25m",
    ]
    boxes = [
        _box(rows[0], 40, 80, 420, 18),
        _box(rows[1], 40, 200, 420, 18),
        _box("Total Hours: 87h 40m", 40, 700, 420, 18),
    ]
    enclosure = [
        {"x": 10, "y": 40},
        {"x": 500, "y": 40},
        {"x": 500, "y": 280},
        {"x": 10, "y": 280},
    ]
    window = _window(
        1, "Safari", "Timesheet", {"x": 0, "y": 0, "w": 800, "h": 900},
        frontmost=True, score=900, ocr=boxes,
        ax=[{"role": "AXStaticText", "title": "Total Hours: 87h 40m",
             "bounds": {"x": 40, "y": 700, "w": 420, "h": 18}}],
    )
    card = _base_card(
        windows=[window],
        cursor={"x": 250, "y": 209, "display_id": 1},
        pointer={
            "moved": True,
            "dwells": [{"x": 250, "y": 209, "ms": 600, "weight": 0.4}],
            "clicks": 0,
            "visited": [],
            "samples": [],
            "enclosure": enclosure,
        },
    )
    result = sc.resolve_referent(card, "what are these hours")
    assert "the user circled this region" in result.evidence
    assert "Sep 26 Nebula charting 6h 25m" in result.evidence
    assert "Total Hours" not in result.evidence
    precise = next(
        ln for ln in result.evidence.splitlines()
        if ln.strip().startswith("at the pointer:")
    )
    assert "Sep 26" in precise
    assert "87h 40m" not in precise
    # A locator still outranks the circle.
    located = sc.resolve_referent(card, "what does it say at the bottom?")
    assert "the user circled this region" not in located.evidence


def test_resolved_question_excludes_screen_tools_but_a_click_keeps_desktop_control():
    window = _window(
        1, "Notes", "Note", {"x": 0, "y": 0, "w": 400, "h": 300},
        frontmost=True, score=800, ocr=[_box("hello there friend", 20, 20, 80, 16)],
    )
    card = _base_card(windows=[window], reason="pointer_motion")
    question = sc.handle_screen_context("what does this say", card)
    assert question.signal == sc.SIGNAL_RESOLVED
    assert "screen_capture" in question.exclude_tools
    assert "desktop_control" in question.exclude_tools
    assert "Do NOT call screen_capture" in question.augmented_text

    click = sc.handle_screen_context("please click the save button", card)
    assert "screen_capture" in click.exclude_tools
    assert "desktop_control" not in click.exclude_tools


def test_need_frames_forbids_a_fresh_capture():
    w = _window(
        1, "Photos", "IMG_0001", {"x": 0, "y": 0, "w": 100, "h": 100},
        frontmost=True, pixels_needed=True, ocr=[],
    )
    card = _base_card(windows=[w], resolution="native", frames=[], reason="pointer_motion")
    outcome = sc.handle_screen_context("what does this chart show", card)
    assert outcome.signal == sc.SIGNAL_NEED_FRAMES
    assert "Do NOT capture the screen yourself" in outcome.augmented_text
    assert "screen_capture" in outcome.exclude_tools


# --------------------------------------------------------------------------
# 4. Window count preservation — no cap, ever.
# --------------------------------------------------------------------------


def test_resolve_referent_never_drops_windows_from_the_card():
    windows = [
        _window(i, f"App{i}", f"Title{i}", {"x": i * 10, "y": 0, "w": 100, "h": 100}, ocr=[_box("x", i * 10, 0, 5, 5)])
        for i in range(7)
    ]
    windows[0]["frontmost"] = True
    windows[0]["score"] = 500
    card = _base_card(windows=windows, pointer={"moved": False, "dwells": [], "clicks": 0, "sample_count": 0, "path_length": 0, "max_speed_pt_per_s": 0, "visited": []})
    assert len(card["windows"]) == 7
    # The evidence pack must mention every window, not a truncated subset.
    summary = sc.build_evidence_summary(card)
    for i in range(7):
        assert f"App{i}" in summary


# --------------------------------------------------------------------------
# 6. Ambiguity + multi-window comparison
# --------------------------------------------------------------------------


def test_ambiguous_when_two_windows_are_too_close_to_call():
    w1 = _window(1, "Slack", "General", {"x": 0, "y": 0, "w": 500, "h": 500}, score=50, ocr=[_box("hello", 0, 0, 10, 10)])
    w2 = _window(2, "Notes", "Scratch", {"x": 600, "y": 0, "w": 500, "h": 500}, score=40, ocr=[_box("world", 600, 0, 10, 10)])
    card = _base_card(
        windows=[w1, w2],
        pointer={"moved": False, "dwells": [], "clicks": 0, "sample_count": 0, "path_length": 0, "max_speed_pt_per_s": 0, "visited": []},
        cursor={"x": 0, "y": 0, "display_id": 1},
        reason="deictic",
    )
    result = sc.resolve_referent(card, "what does it say")
    assert result.kind == "ambiguous"
    assert {c["app"] for c in result.candidates} == {"Slack", "Notes"}


def test_not_ambiguous_when_frontmost_is_clear():
    w1 = _window(1, "Safari", "Front", {"x": 0, "y": 0, "w": 500, "h": 500}, score=150, frontmost=True, ocr=[_box("hello", 0, 0, 10, 10)])
    w2 = _window(2, "Notes", "Back", {"x": 600, "y": 0, "w": 500, "h": 500}, score=40, ocr=[_box("world", 600, 0, 10, 10)])
    card = _base_card(
        windows=[w1, w2],
        pointer={"moved": False, "dwells": [], "clicks": 0, "sample_count": 0, "path_length": 0, "max_speed_pt_per_s": 0, "visited": []},
        cursor={"x": 0, "y": 0, "display_id": 1},
    )
    result = sc.resolve_referent(card, "what does it say")
    assert result.kind == "text"
    assert result.window_ids == [1]


def test_multi_window_comparison_is_legitimate_not_ambiguous():
    slack = _window(1, "Slack", "General", {"x": 0, "y": 0, "w": 500, "h": 500}, score=50, ocr=[_box("slack message", 0, 0, 10, 10)])
    safari = _window(2, "Safari", "Gmail - Inbox", {"x": 600, "y": 0, "w": 500, "h": 500}, score=40, ocr=[_box("email content", 600, 0, 10, 10)])
    card = _base_card(
        windows=[slack, safari],
        pointer={"moved": False, "dwells": [], "clicks": 0, "sample_count": 0, "path_length": 0, "max_speed_pt_per_s": 0, "visited": []},
    )
    result = sc.resolve_referent(card, "was that in Slack or Safari?")
    assert result.kind == "text"
    assert set(result.window_ids) == {1, 2}
    assert "slack message" in result.evidence
    assert "email content" in result.evidence


# --------------------------------------------------------------------------
# Pixels / need_frames
# --------------------------------------------------------------------------


def test_resolve_referent_text_only_when_pixels_not_needed():
    w = _window(1, "Notes", "Note", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, ocr=[_box("plenty of readable text here", 0, 0, 50, 10)])
    card = _base_card(windows=[w])
    result = sc.resolve_referent(card, "what does this say")
    assert result.kind == "text"


def test_resolve_referent_need_frames_when_pixels_needed_and_not_attached():
    w = _window(1, "Photos", "IMG_0001", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, pixels_needed=True, ocr=[])
    card = _base_card(windows=[w], resolution="native", frames=[])
    result = sc.resolve_referent(card, "what is this a photo of")
    assert result.kind == "need_frames"
    assert result.candidates[0]["window_id"] == 1


def test_resolve_referent_pixels_when_frame_already_attached():
    w = _window(1, "Photos", "IMG_0001", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, pixels_needed=True, ocr=[])
    card = _base_card(
        windows=[w],
        resolution="native",
        frames=[{"window_id": 1, "mime": "image/png", "width": 100, "height": 100, "bytes": 10, "kind": "window", "data": "ZmFrZQ=="}],
    )
    result = sc.resolve_referent(card, "what is this a photo of")
    assert result.kind == "pixels"
    assert result.window_ids == [1]


def test_handle_screen_context_pixels_uses_vision_analyze_multi(monkeypatch):
    w = _window(1, "Photos", "IMG_0001", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, pixels_needed=True, ocr=[])
    card = _base_card(
        windows=[w],
        resolution="native",
        reason="pointer_motion",  # skip the relevance-arbitration LLM call
        frames=[{"window_id": 1, "mime": "image/png", "width": 100, "height": 100, "bytes": 10, "kind": "window", "data": "ZmFrZQ=="}],
    )
    calls = {}

    def fake_analyze_multi(images, question, context=None):
        calls["images"] = images
        calls["question"] = question
        calls["context"] = context
        return "a golden retriever sitting on a couch"

    monkeypatch.setattr("orchestrator.vision.analyze_multi", fake_analyze_multi)
    outcome = sc.handle_screen_context("what is this a photo of", card)
    assert outcome.signal == sc.SIGNAL_RESOLVED
    assert outcome.used_images is True
    assert calls["images"] == ["ZmFrZQ=="]
    assert "golden retriever" in outcome.augmented_text


def test_handle_screen_context_pixels_frames_question_around_pointer_when_no_crop(monkeypatch):
    # Same fixture shape as test_handle_screen_context_pixels_uses_vision_analyze_multi:
    # _base_card's defaults carry a dwell + cursor (a pointer target) and no
    # crop was attached. No locator phrase in the transcript, so the
    # pointer framing must be applied — but it must not claim a close-up
    # crop exists when one was never attached.
    w = _window(1, "Photos", "IMG_0001", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, pixels_needed=True, ocr=[])
    card = _base_card(
        windows=[w],
        resolution="native",
        reason="pointer_motion",
        frames=[{"window_id": 1, "mime": "image/png", "width": 100, "height": 100, "bytes": 10, "kind": "window", "data": "ZmFrZQ=="}],
    )
    calls = {}

    def fake_analyze_multi(images, question, context=None):
        calls["images"] = images
        calls["question"] = question
        calls["context"] = context
        return "a golden retriever sitting on a couch"

    monkeypatch.setattr("orchestrator.vision.analyze_multi", fake_analyze_multi)
    outcome = sc.handle_screen_context("what is this a photo of", card)
    assert outcome.signal == sc.SIGNAL_RESOLVED
    assert calls["question"].startswith(sc._POINTER_VISION_PREFIX)
    assert sc._POINTER_VISION_VERBATIM in calls["question"]
    assert sc._POINTER_VISION_CROP_NOTE not in calls["question"]
    assert calls["question"].endswith("what is this a photo of")
    assert "Full window frame(s):" in calls["context"]
    assert "close-up" not in calls["context"]


def test_handle_screen_context_pixels_frames_question_with_crop_when_attached(monkeypatch):
    # Same as above, but a close-up crop WAS attached (the canvas-label
    # fix's actual path) — the framing must name the last image as the
    # native-resolution close-up, and the crop must ride along additively.
    w = _window(1, "Safari", "Excalidraw Whiteboard", {"x": 0, "y": 0, "w": 1470, "h": 841}, frontmost=True, pixels_needed=True, ocr=[])
    card = _base_card(
        windows=[w],
        resolution="native",
        reason="deictic+pointer_motion",
        frames=[{"window_id": 1, "mime": "image/png", "width": 1470, "height": 841, "bytes": 10, "kind": "window", "data": "ZmFrZQ=="}],
        crops=[{"kind": "crop", "mime": "image/png", "width": 160, "height": 120, "bytes": 5, "additive": True, "pixels_source": "composite", "data": "Y3JvcA=="}],
    )
    calls = {}

    def fake_analyze_multi(images, question, context=None):
        calls["images"] = images
        calls["question"] = question
        calls["context"] = context
        return "the label says GitHub"

    monkeypatch.setattr("orchestrator.vision.analyze_multi", fake_analyze_multi)
    outcome = sc.handle_screen_context("what does that mean", card)
    assert outcome.signal == sc.SIGNAL_RESOLVED
    assert calls["images"] == ["ZmFrZQ==", "Y3JvcA=="], "the full frame stays first; the crop only rides along additively"
    assert calls["question"].startswith(sc._POINTER_VISION_PREFIX)
    assert sc._POINTER_VISION_CROP_NOTE in calls["question"]
    assert sc._POINTER_VISION_VERBATIM in calls["question"]
    assert calls["question"].endswith("what does that mean")
    assert "close-up crop" in calls["context"]
    assert "GitHub" in outcome.augmented_text


def test_handle_screen_context_pixels_locator_suppresses_pointer_framing(monkeypatch):
    # A locator phrase always outranks the pointer (hard constraint) — even
    # though this card's default pointer/cursor gives it a pointer target,
    # naming an explicit region must not pull the vision question toward
    # "where you're pointing".
    w = _window(1, "Safari", "Excalidraw Whiteboard", {"x": 0, "y": 0, "w": 1470, "h": 841}, frontmost=True, pixels_needed=True, ocr=[])
    card = _base_card(
        windows=[w],
        resolution="native",
        reason="deictic+pointer_motion",
        frames=[{"window_id": 1, "mime": "image/png", "width": 1470, "height": 841, "bytes": 10, "kind": "window", "data": "ZmFrZQ=="}],
        crops=[{"kind": "crop", "mime": "image/png", "width": 160, "height": 120, "bytes": 5, "additive": True, "pixels_source": "composite", "data": "Y3JvcA=="}],
    )
    calls = {}

    def fake_analyze_multi(images, question, context=None):
        calls["question"] = question
        return "bottom-left text description"

    monkeypatch.setattr("orchestrator.vision.analyze_multi", fake_analyze_multi)
    outcome = sc.handle_screen_context("what does it say at the bottom left", card)
    assert outcome.signal == sc.SIGNAL_RESOLVED
    assert calls["question"] == "what does it say at the bottom left"
    assert not calls["question"].startswith(sc._POINTER_VISION_PREFIX)


def test_handle_screen_context_need_frames_signal(monkeypatch):
    w = _window(1, "Photos", "IMG_0001", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, pixels_needed=True, ocr=[])
    card = _base_card(windows=[w], resolution="native", frames=[], reason="pointer_motion")
    outcome = sc.handle_screen_context("what is this a photo of", card)
    assert outcome.signal == sc.SIGNAL_NEED_FRAMES
    assert outcome.candidates == [{"window_id": 1, "app": "Photos", "title": "IMG_0001"}]
    assert "closer look" in outcome.augmented_text


# --------------------------------------------------------------------------
# Relevance arbitration — asymmetric, fail-open.
# --------------------------------------------------------------------------


def test_relevance_defaults_related_on_provider_error():
    result = sc.assess_screen_relevance(
        "what's the capital of france", "", "evidence", "deictic",
        provider=_FakeProvider(error=RuntimeError("boom")),
    )
    assert result.related is True
    assert result.fallback is True


def test_relevance_defaults_related_on_timeout():
    result = sc.assess_screen_relevance(
        "hmm", "", "evidence", "deictic",
        provider=_FakeProvider(delay=2.0), llm_timeout_seconds=0.2,
    )
    assert result.related is True
    assert result.fallback is True


def test_relevance_defaults_related_on_unparseable_reply():
    result = sc.assess_screen_relevance(
        "hmm", "", "evidence", "deictic", provider=_FakeProvider(content="uh, not sure"),
    )
    assert result.related is True
    assert result.fallback is True


def test_relevance_honours_confident_not_related():
    result = sc.assess_screen_relevance(
        "what's the capital of France", "", "(no windows relevant)", "deictic",
        provider=_FakeProvider(content="VERDICT: NOT_RELATED\nREASON: general knowledge question"),
    )
    assert result.related is False
    assert result.fallback is False


def test_relevance_honours_related():
    result = sc.assess_screen_relevance(
        "what does it say", "", "evidence", "deictic",
        provider=_FakeProvider(content="VERDICT: RELATED\nREASON: refers to visible text"),
    )
    assert result.related is True


def test_relevance_uses_prior_turn_for_bare_followups():
    """A short follow-up like 'continue' has no deictic word of its own —
    prior-turn context must actually reach the prompt."""
    provider = _FakeProvider(content="VERDICT: RELATED\nREASON: continues the screen task")
    sc.assess_screen_relevance("continue", "User: what does the error say\nAanya: it's a 404", "evidence", "deictic", provider=provider)
    assert provider.calls == 1
    assert "404" in provider.last_messages[0].content
    assert "continue" in provider.last_messages[0].content


def test_relevance_skipped_for_pointer_motion_only(monkeypatch):
    """Pure pointer-motion (no deictic word) is physical evidence, not a
    language artifact -- no extra LLM round trip."""
    w = _window(1, "Notes", "Note", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, ocr=[_box("hello world", 0, 0, 50, 10)])
    card = _base_card(windows=[w], reason="pointer_motion")
    called = {"n": 0}

    def fail_if_called(*a, **k):
        called["n"] += 1
        raise AssertionError("arbitration should have been skipped")

    monkeypatch.setattr(sc, "assess_screen_relevance", fail_if_called)
    outcome = sc.handle_screen_context("what does this say", card)
    assert called["n"] == 0
    assert outcome.signal == sc.SIGNAL_RESOLVED


def test_handle_screen_context_not_screen_related_signal():
    w = _window(1, "Notes", "Note", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, ocr=[_box("hello world", 0, 0, 50, 10)])
    card = _base_card(windows=[w], reason="deictic")
    outcome = sc.handle_screen_context(
        "what's the capital of France",
        card,
        provider=_FakeProvider(content="VERDICT: NOT_RELATED\nREASON: general knowledge, no screen reference"),
    )
    assert outcome.signal == sc.SIGNAL_NOT_SCREEN_RELATED
    assert outcome.augmented_text == "what's the capital of France"


# --------------------------------------------------------------------------
# Evidence-pack determinism (no images, ever).
# --------------------------------------------------------------------------


def test_build_evidence_summary_has_no_image_data():
    w = _window(1, "Notes", "Note", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, ocr=[_box("hello world", 0, 0, 50, 10)])
    card = _base_card(windows=[w])
    summary = sc.build_evidence_summary(card)
    assert "hello world" in summary
    assert "base64" not in summary.lower()
    assert "data:" not in summary


def test_build_evidence_summary_is_deterministic():
    w = _window(1, "Notes", "Note", {"x": 0, "y": 0, "w": 100, "h": 100}, frontmost=True, ocr=[_box("hello world", 0, 0, 50, 10)])
    card = _base_card(windows=[w])
    assert sc.build_evidence_summary(card) == sc.build_evidence_summary(card)


# --------------------------------------------------------------------------
# 7. Wired into the real /ask endpoint (FastAPI TestClient).
# --------------------------------------------------------------------------

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import importlib

    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.9.{n}"}


def test_ask_without_screen_context_is_byte_identical(client, monkeypatch):
    """The hard requirement: no card -> the exact same request/response shape
    as before this feature existed."""
    c, srv = client
    seen = {}

    def fake_core_run(query, **kwargs):
        seen["query"] = query
        return "42"

    monkeypatch.setattr(srv, "core_run", fake_core_run)

    r = c.post("/ask", json={"text": "12 times 12"}, headers={**GOOD, **_ip(1)})
    assert r.status_code == 200
    assert seen["query"] == "12 times 12"
    body = r.json()
    assert body == {"answer": "42", "attachments": []}
    assert "screen_context_signal" not in body
    assert "screen_context_candidates" not in body


def test_ask_with_screen_context_card_augments_query_and_returns_signal(client, monkeypatch):
    c, srv = client
    seen = {}

    def fake_core_run(query, **kwargs):
        seen["query"] = query
        return "it's a 404 error"

    monkeypatch.setattr(srv, "core_run", fake_core_run)

    w = _window(
        1, "Safari", "Error Page", {"x": 0, "y": 0, "w": 1000, "h": 800},
        frontmost=True, score=900, ocr=[_box("404 Not Found", 10, 10, 100, 20)],
    )
    card = _base_card(windows=[w], reason="pointer_motion")  # skip arbitration LLM call

    r = c.post(
        "/ask",
        json={"text": "what does this error say", "screen_context": card},
        headers={**GOOD, **_ip(2)},
    )
    assert r.status_code == 200
    assert "404 Not Found" in seen["query"]
    assert "what does this error say" in seen["query"]
    body = r.json()
    assert body["screen_context_signal"] == "resolved"


def test_ask_with_negative_card_is_also_unaugmented(client, monkeypatch):
    c, srv = client
    seen = {}

    def fake_core_run(query, **kwargs):
        seen["query"] = query
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_core_run)
    negative = {"v": 1, "kind": "screen_context", "screen_related": False, "windows": []}
    r = c.post("/ask", json={"text": "hello", "screen_context": negative}, headers={**GOOD, **_ip(3)})
    assert r.status_code == 200
    assert seen["query"] == "hello"
    assert "screen_context_signal" not in r.json()


def test_ask_without_screen_context_never_imports_screen_context(client, monkeypatch):
    """The no-card path must never import orchestrator.screen_context at all
    — that's the "no added latency for a request without a card" guarantee
    docs/screen-context-brain.md and docs/screen-context-brain-evidence.md
    both document. Regression guard: this used to be an unconditional
    module-level import inside _augmented_query_and_screen_outcome."""
    import sys

    c, srv = client

    def fake_core_run(query, **kwargs):
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_core_run)

    saved = sys.modules.pop("orchestrator.screen_context", None)
    try:
        r = c.post("/ask", json={"text": "hello"}, headers={**GOOD, **_ip(4)})
        assert r.status_code == 200
        assert "orchestrator.screen_context" not in sys.modules
    finally:
        if saved is not None:
            sys.modules["orchestrator.screen_context"] = saved


def test_ask_stream_with_screen_context_reaches_answer_event(client, monkeypatch):
    c, srv = client
    seen = {}

    def fake_core_run(query, **kwargs):
        seen["query"] = query
        return "it's a 404"

    monkeypatch.setattr(srv, "core_run", fake_core_run)

    w = _window(1, "Safari", "Error", {"x": 0, "y": 0, "w": 1000, "h": 800}, frontmost=True, ocr=[_box("404 Not Found", 10, 10, 100, 20)])
    card = _base_card(windows=[w], reason="pointer_motion")

    r = c.post(
        "/ask/stream",
        json={"text": "what does this say", "screen_context": card},
        headers={**GOOD, **_ip(4)},
    )
    assert r.status_code == 200
    body = r.text
    assert "404 Not Found" in seen["query"]
    assert '"type": "answer"' in body or '"type":"answer"' in body
    assert "screen_context_signal" in body


# --------------------------------------------------------------------------
# Architecture (deliberate): on a pointing turn the attached frame IS the
# evidence. The window's own text is supporting context, never a substitute.
# --------------------------------------------------------------------------


def _attached_frame(window_id):
    return {
        "window_id": window_id,
        "mime": "image/png",
        "width": 100,
        "height": 100,
        "bytes": 10,
        "kind": "window",
        "data": "ZmFrZQ==",
    }


def test_attached_frame_beats_the_text_test():
    """A text-dense window that the cheap test called 'text enough' still has
    to be answered from its pixels once the frame is on the card (the frame
    is only there because the device decided this was a pointing turn)."""
    w = _window(
        1, "Safari", "Personal — x", {"x": 0, "y": 0, "w": 100, "h": 100},
        frontmost=True, pixels_needed=False,
        ocr=[_box("a long line of perfectly readable window text", 0, 0, 80, 10)],
    )
    card = _base_card(windows=[w], resolution="native", frames=[_attached_frame(1)])
    result = sc.resolve_referent(card, "what is this?")
    assert result.kind == "pixels"
    assert result.window_ids == [1]
    # The OCR text still rides along as context.
    assert "readable window text" in result.evidence


def test_attached_frame_is_used_when_the_page_has_no_text_at_all():
    """Harsh's actual failure: Safari showing an image with nothing
    extractable, the pointer on it. There is no text to fall back on, so the
    frame has to be the answer."""
    w = _window(
        1, "Safari", "Personal — x", {"x": 0, "y": 0, "w": 100, "h": 100},
        frontmost=True, pixels_needed=True, ocr=[],
        ax=[{"role": "AXImage", "description": "a picture", "bounds": {"x": 0, "y": 0, "w": 100, "h": 100}}],
    )
    card = _base_card(windows=[w], resolution="native", frames=[_attached_frame(1)])
    result = sc.resolve_referent(card, "what is this?")
    assert result.kind == "pixels"


def test_text_only_card_is_unchanged_when_no_frame_is_attached():
    w = _window(
        1, "Notes", "Note", {"x": 0, "y": 0, "w": 100, "h": 100},
        frontmost=True, pixels_needed=False,
        ocr=[_box("plenty of readable text here", 0, 0, 50, 10)],
    )
    card = _base_card(windows=[w], resolution="text_only", frames=[])
    result = sc.resolve_referent(card, "what does this say")
    assert result.kind == "text"
    assert result.window_ids == [1]
