"""Pure geometry + the screen_probe CLI contract. No real display."""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time

from orchestrator import screen_probe as sp


MAIN = {
    "id": 1,
    "name": "Main",
    "main": True,
    "bounds": {"x": 0, "y": 0, "w": 1470, "h": 956},
    "scale": 2,
}
RIGHT = {
    "id": 2,
    "name": "Right",
    "main": False,
    "bounds": {"x": 1470, "y": 0, "w": 1920, "h": 1080},
    "scale": 2,
}
LEFT = {
    "id": 3,
    "name": "Left",
    "main": False,
    "bounds": {"x": -1920, "y": 0, "w": 1920, "h": 1080},
    "scale": 1,
}
DISPLAYS = [MAIN, RIGHT, LEFT]


def _raw(window_id, pid, app, title, layer, bounds):
    return {
        "window_id": window_id,
        "pid": pid,
        "app": app,
        "title": title,
        "layer": layer,
        "bounds": bounds,
    }


def test_normalise_bounds_cg_dict_and_zero_area():
    assert sp.normalise_bounds({"X": 10, "Y": -20, "Width": 30, "Height": 40}) == {
        "x": 10.0, "y": -20.0, "w": 30.0, "h": 40.0,
    }
    assert sp.normalise_bounds({"x": 1, "y": 2, "w": 3, "h": 4})["w"] == 3.0
    assert sp.normalise_bounds({"X": 0, "Y": 0, "Width": 0, "Height": 10}) is None
    assert sp.normalise_bounds({"x": 0, "y": 0, "w": 5, "h": 0}) is None
    assert sp.normalise_bounds(None) is None


def test_layer_and_chrome_filter():
    ok = {"x": 0, "y": 0, "w": 10, "h": 10}
    assert sp.is_layer0_window(0, ok, "Safari") is True
    assert sp.is_layer0_window(25, ok, "Window Server") is False
    assert sp.is_layer0_window(20, ok, "Dock") is False
    assert sp.is_layer0_window(0, ok, "Window Server") is False
    assert sp.is_layer0_window(0, ok, "Dock") is False
    assert sp.is_layer0_window(0, {"x": 0, "y": 0, "w": 0, "h": 10}, "Notes") is False
    assert sp.is_layer0_window(0, None, "Notes") is False


def test_display_assignment_secondary_and_negative():
    right_win = {"x": 1470, "y": 10, "w": 200, "h": 100}
    assert sp.display_id_for_centre(right_win, DISPLAYS) == 2
    left_win = {"x": -1800, "y": 10, "w": 200, "h": 100}
    assert sp.display_id_for_centre(left_win, DISPLAYS) == 3
    assert sp.display_id_for_centre({"x": 10, "y": 10, "w": 100, "h": 80}, DISPLAYS) == 1
    assert sp.display_id_for_centre({"x": 8000, "y": 10, "w": 50, "h": 50}, DISPLAYS) is None
    assert sp.display_id_for_point(1470, 10, DISPLAYS) == 2
    assert sp.display_id_for_point(-0.1, 10, DISPLAYS) == 3


def test_backing_scale_wins_when_cg_pixels_equal_points():
    # Measured on this Mac: CGDisplayPixelsWide == point width (1470),
    # while screencapture of that region is 2940 px (backingScaleFactor 2).
    geo = sp.display_pixel_geometry(1470, 956, 1470, 956, 2.0)
    assert geo["scale"] == 2.0
    assert geo["scale_from_cg_pixels"] == 1.0
    assert geo["pixels"] == {"w": 2940, "h": 1912}
    assert geo["cg_pixels"] == {"w": 1470, "h": 956}
    fallback = sp.display_pixel_geometry(1920, 1080, 1920, 1080, None)
    assert fallback["scale"] == 1.0
    assert fallback["pixels"]["w"] == 1920


def test_points_to_pixels_scale_and_negative_origin():
    local = {"x": 10, "y": 20, "w": 100, "h": 50}
    pix = sp.points_to_pixels(local, MAIN)
    assert pix == {"x": 20, "y": 40, "w": 200, "h": 100, "scale": 2.0}
    one = dict(MAIN, scale=1)
    assert sp.points_to_pixels(local, one) == {"x": 10, "y": 20, "w": 100, "h": 50, "scale": 1.0}
    at_origin = {"x": -1920, "y": 0, "w": 10, "h": 8}
    origin_px = sp.points_to_pixels(at_origin, LEFT)
    assert origin_px["x"] == 0
    assert origin_px["y"] == 0
    assert origin_px["w"] == 10
    assert origin_px["h"] == 8
    assert origin_px["scale"] == 1.0
    right_origin = sp.points_to_pixels({"x": 1470, "y": 0, "w": 10, "h": 10}, RIGHT)
    assert right_origin["x"] == 0 and right_origin["w"] == 20


def test_build_window_records_filters_and_does_not_cap():
    raw = [
        _raw(1, 10, "Safari", "Tab", 0, {"X": 0, "Y": 0, "Width": 800, "Height": 600}),
        _raw(2, 11, "Dock", "Dock", 0, {"X": 0, "Y": 900, "Width": 1470, "Height": 56}),
        _raw(3, 12, "Window Server", "Menubar", 25, {"X": 0, "Y": 0, "Width": 1470, "Height": 24}),
        _raw(4, 13, "Ghost", "", 0, {"X": 0, "Y": 0, "Width": 0, "Height": 10}),
        _raw(5, 14, "Slack", "general", 0, {"X": 1600, "Y": 40, "Width": 400, "Height": 300}),
    ]
    for i in range(30):
        raw.append(_raw(
            100 + i, 50, "Notes", f"n{i}", 0,
            {"x": 10, "y": 10, "w": 40, "h": 40},
        ))
    out = sp.build_window_records(raw, DISPLAYS, frontmost_pid=10, now_ms=5_000_000, focused_bounds=None)
    ids = [w["window_id"] for w in out]
    assert 2 not in ids and 3 not in ids and 4 not in ids
    assert 1 in ids and 5 in ids
    assert sum(1 for w in out if w["app"] == "Notes") == 30
    front = [w for w in out if w["frontmost"]]
    assert len(front) == 1 and front[0]["window_id"] == 1
    assert front[0]["focused_at"] == 5_000_000
    slack = next(w for w in out if w["window_id"] == 5)
    assert slack["display_id"] == 2
    assert slack["layer"] == 0
    assert out[0]["focused_at"] == 5_000_000
    assert out[1]["focused_at"] == 5_000_000 - 1000


def test_focused_at_ax_override():
    windows = sp.build_window_records(
        [
            _raw(1, 10, "Safari", "a", 0, {"x": 0, "y": 0, "w": 100, "h": 100}),
            _raw(2, 11, "Slack", "b", 0, {"x": 200, "y": 0, "w": 100, "h": 100}),
        ],
        [MAIN],
        frontmost_pid=10,
        now_ms=9_000,
        focused_bounds={"x": 200, "y": 0, "w": 100, "h": 100},
    )
    by_id = {w["window_id"]: w for w in windows}
    assert by_id[2]["focused_at"] == 9_000
    assert by_id[1]["focused_at"] == 8_000
    assert by_id[1]["frontmost"] is True


def test_run_request_contract(monkeypatch):
    monkeypatch.setattr(sp, "read_displays", lambda: [MAIN, LEFT])
    monkeypatch.setattr(sp, "read_cursor", lambda: {"x": -100.0, "y": 10.0, "display_id": 3})
    monkeypatch.setattr(sp, "read_raw_windows", lambda: [
        _raw(1, 10, "Safari", "Tab", 0, {"X": 0, "Y": 0, "Width": 200, "Height": 100}),
        _raw(9, 1, "Dock", "Dock", 20, {"X": 0, "Y": 0, "Width": 100, "Height": 40}),
    ])
    monkeypatch.setattr(sp, "read_frontmost_pid", lambda: 10)
    monkeypatch.setattr(sp, "read_focused_bounds", lambda pid: None)
    monkeypatch.setattr(sp.time, "time", lambda: 1000.0)

    displays = sp.run_request({"op": "displays"})
    assert displays[0]["id"] == 1
    assert displays[1]["bounds"]["x"] == -1920

    cursor = sp.run_request({"op": "cursor"})
    assert cursor["display_id"] == 3

    windows = sp.run_request({"op": "windows"})
    assert isinstance(windows, list)
    assert [w["window_id"] for w in windows] == [1]
    assert windows[0]["frontmost"] is True
    assert windows[0]["focused_at"] == 1_000_000
    assert "bounds" in windows[0] and set(windows[0]["bounds"]) == {"x", "y", "w", "h"}

    monkeypatch.setattr(sp, "read_ax", lambda pid, depth=4: {"trusted": False})
    assert sp.run_request({"op": "ax", "pid": 10, "depth": 3}) == {"trusted": False}

    monkeypatch.setattr(sp, "ocr_region", lambda region: [{"text": "Hi", "x": region["x"]}])
    boxes = sp.run_request({"op": "ocr", "region": {"x": 5, "y": 6, "w": 7, "h": 8}})
    assert boxes == [{"text": "Hi", "x": 5}]
    err = sp.run_request({"op": "ocr"})
    assert "error" in err

    monkeypatch.setattr(sp, "read_displays", lambda: [MAIN])
    info = sp.run_request({"op": "selftest"})
    assert info["scale"] == 2
    assert info["point_size"]["w"] == 1470
    assert info["display_count"] == 1
    assert "region" in info["ocr_fullscreen_note"]

    assert "error" in sp.run_request({"op": "nope"})
    assert "error" in sp.run_request(["not", "an", "object"])
    assert "error" in sp.run_request(None)


def test_batch_results_match_single_ops_and_isolate_failures(monkeypatch):
    monkeypatch.setattr(sp, "read_displays", lambda: [dict(MAIN)])
    monkeypatch.setattr(sp, "read_cursor", lambda: {"x": 1.0, "y": 2.0, "display_id": 1})
    alone_d = sp.run_request({"op": "displays"})
    alone_c = sp.run_request({"op": "cursor"})
    calls = {"n": 0}

    def displays_then_raise():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("display read failed")
        return [dict(MAIN)]

    monkeypatch.setattr(sp, "read_displays", displays_then_raise)
    out = sp.run_request({
        "op": "batch",
        "ops": [
            {"op": "displays"},
            {"op": "cursor"},
            {"op": "nope"},
            {"op": "displays"},
        ],
    })
    assert list(out) == ["results"]
    assert "display read failed" in out["results"][0]["error"]
    assert out["results"][1] == alone_c
    assert "unknown op" in out["results"][2]["error"]
    assert out["results"][3][0]["name"] == "Main"
    assert out["results"][3][0]["id"] == alone_d[0]["id"]
    assert "error" in sp.run_request({"op": "batch"})
    assert "error" in sp.run_request({"op": "batch", "ops": "nope"})
    assert sp.run_request({"op": "batch", "ops": []}) == {"results": []}


def test_oneshot_request_line_then_eof_is_one_response(monkeypatch, capsys):
    """A caller that writes one request and closes stdin gets one response
    and main() returns. No trailing second document, no idle wait."""
    monkeypatch.setattr(sp, "read_displays", lambda: [MAIN])
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b'{"op":"displays"}')  # no newline, matching the old client
    os.close(write_fd)
    monkeypatch.setattr(sys, "stdin", os.fdopen(read_fd, "r"))
    started = time.monotonic()
    assert sp.main(idle_seconds=5, absolute_seconds=5, watch_parent=False) == 0
    assert time.monotonic() - started < 2
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert len(lines) == 1
    assert json.loads(lines[0])[0]["name"] == "Main"


def test_persistent_lines_then_eof(monkeypatch, capsys):
    monkeypatch.setattr(sp, "read_cursor", lambda: {"x": 3.0, "y": 4.0, "display_id": 1})
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b'{"op":"cursor"}\n{"op":"nope"}\n')
    os.close(write_fd)
    monkeypatch.setattr(sys, "stdin", os.fdopen(read_fd, "r"))
    assert sp.main(idle_seconds=5, absolute_seconds=5, watch_parent=False) == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert len(lines) == 2
    assert json.loads(lines[0])["x"] == 3.0
    assert "unknown op" in json.loads(lines[1])["error"]


def test_idle_timeout_exits_without_a_request(monkeypatch):
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(sys, "stdin", os.fdopen(read_fd, "r"))
    started = time.monotonic()
    try:
        assert sp.main(idle_seconds=0.3, absolute_seconds=5, watch_parent=False) == 0
        assert time.monotonic() - started < 2
    finally:
        os.close(write_fd)


def test_parent_watch_exits_when_the_parent_is_gone(monkeypatch):
    assert sp._parent_gone(os.getppid()) is False
    exited = []
    stop = threading.Event()

    def fake_exit(code):
        exited.append(code)
        stop.set()

    def fake_kill(pid, _sig):
        raise OSError(f"dead {pid}")

    monkeypatch.setattr(sp.os, "getppid", lambda: 424242)
    monkeypatch.setattr(sp.os, "kill", fake_kill)
    monkeypatch.setattr(sp.os, "_exit", fake_exit)
    thread = threading.Thread(target=sp._watch_parent, args=(424242, stop))
    thread.start()
    thread.join(2)
    assert exited == [0]


def test_subprocess_oneshot_and_reuse_then_eof():
    """Real process: one compact request with stdin closed, then a second
    process that answers two lines and exits on EOF. No display required."""
    import subprocess

    cmd = [sys.executable, "-m", "orchestrator.screen_probe"]
    one = subprocess.run(
        cmd,
        input='{"op":"nope"}',
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert one.returncode == 0
    one_lines = [ln for ln in one.stdout.splitlines() if ln.strip()]
    assert len(one_lines) == 1
    assert "unknown op" in json.loads(one_lines[0])["error"]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write('{"op":"nope"}\n')
        proc.stdin.flush()
        first = proc.stdout.readline()
        proc.stdin.write(
            '{"op":"batch","ops":[{"op":"nope"},{"op":"also-nope"}]}\n'
        )
        proc.stdin.flush()
        second = proc.stdout.readline()
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    assert "unknown op" in json.loads(first)["error"]
    batch = json.loads(second)
    assert len(batch["results"]) == 2
    assert "error" in batch["results"][0]
    assert "error" in batch["results"][1]
    assert "error" not in batch or batch.get("error") is None
    assert "results" in batch


def test_ocr_png_is_pixel_space_and_does_not_invent_a_scale(monkeypatch, tmp_path):
    missing = sp.run_request({"op": "ocr_png"})
    assert "error" in missing
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    assert "error" in sp.ocr_png(str(empty))
    garbage = tmp_path / "nope.png"
    garbage.write_bytes(b"not a png")
    failed = sp.ocr_png(str(garbage))
    assert "error" in failed

    monkeypatch.setattr(sp, "ocr_png", lambda path: {
        "width_px": 200,
        "height_px": 100,
        "boxes": [{"text": "Slack", "x": 10.0, "y": 20.0, "w": 30.0, "h": 8.0}],
    })
    out = sp.run_request({"op": "ocr_png", "path": str(garbage)})
    assert out["width_px"] == 200
    assert out["boxes"][0]["x"] == 10.0
    assert "scale" not in out


def test_main_reports_bad_json_in_band(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert sp.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert "error" in payload


def test_windows_op_drops_only_the_probe_process(monkeypatch):
    me = os.getpid()
    monkeypatch.setattr(sp, "read_displays", lambda: [MAIN])
    monkeypatch.setattr(sp, "read_raw_windows", lambda: [
        _raw(1, 10, "Safari", "Tab", 0, {"X": 0, "Y": 0, "Width": 200, "Height": 100}),
        _raw(2, me, "Python", "trail", 0, {"X": 0, "Y": 0, "Width": 1470, "Height": 956}),
        _raw(3, 11, "Notes", "n", 0, {"X": 20, "Y": 20, "Width": 100, "Height": 80}),
    ])
    monkeypatch.setattr(sp, "read_frontmost_pid", lambda: me)
    focused = {"called": False}

    def _focused(pid):
        focused["called"] = True
        return {"x": 0, "y": 0, "w": 10, "h": 10}

    monkeypatch.setattr(sp, "read_focused_bounds", _focused)
    windows = sp.run_request({"op": "windows"})
    assert [w["window_id"] for w in windows] == [1, 3]
    assert all(w["frontmost"] is False for w in windows)
    assert focused["called"] is False
    assert sp.run_request({"op": "ax", "pid": me}) == []


def test_trail_overlay_is_hidden_until_wake_and_gone_after_end(monkeypatch):
    """The live overlay exists only between the wake and the end of listening."""
    created = []

    class FakeOverlay:
        def __init__(self, model):
            self.model = model
            self.redraws = 0
            self.fades = 0
            self.up = False

        def attach(self, model):
            self.model = model

        def ensure(self):
            self.up = True
            return True

        def redraw(self):
            self.redraws += 1

        def fade_out(self, *args, **kwargs):
            self.fades += 1

        def teardown(self):
            self.up = False

        @property
        def visible(self):
            return self.up

    def factory(model):
        ov = FakeOverlay(model)
        created.append(ov)
        return ov

    monkeypatch.setattr(sp, "_new_overlay", factory)
    monkeypatch.setattr(sp, "read_cursor", lambda: {"x": 12.0, "y": 34.0, "display_id": 1})
    monkeypatch.delenv("AANYA_SCREEN_TRAIL", raising=False)
    sp.reset_trail_session()
    try:
        # Armed, but nothing is on screen yet: aanya is not awake.
        begin = sp.run_request({"op": "trail_begin"})
        assert begin["armed"] is True
        assert begin["overlay"] is False
        assert created == [], "the overlay must not exist before the wake"
        assert sp.run_request({"op": "trail_status"})["overlay_visible"] is False

        # Sampling still happens before the wake — that path is the lineup.
        cur = sp.run_request({"op": "cursor"})
        assert cur["x"] == 12.0
        status = sp.run_request({"op": "trail_status"})
        assert status["samples"] == 1
        assert status["overlay_visible"] is False
        assert created == [], "no window, and so nothing is drawn, pre-wake"

        # The wake creates and shows it.
        woke = sp.run_request({"op": "trail_wake", "t0": 0})
        assert woke["visible"] is True
        assert created and created[0].up is True
        assert sp.run_request({"op": "trail_status"})["overlay_visible"] is True
        sp.run_request({"op": "cursor"})
        assert created[0].redraws == 2  # one at the wake, one on the new sample

        # Listening ends: it fades out and is torn down for good.
        ended = sp.run_request({"op": "trail_end"})
        assert ended["armed"] is False
        assert created[0].fades == 1
        assert created[0].up is False
        assert sp.run_request({"op": "trail_status"})["overlay_visible"] is False

        # A fresh arm while a stale overlay is somehow up still hides it.
        sp.run_request({"op": "trail_begin"})
        assert sp.run_request({"op": "trail_status"})["overlay_visible"] is False

        monkeypatch.setenv("AANYA_SCREEN_TRAIL", "off")
        sp.reset_trail_session()
        disabled = sp.run_request({"op": "trail_begin"})
        assert disabled["armed"] is False
        assert disabled["disabled"] is True
        sp.run_request({"op": "cursor"})
        assert sp.run_request({"op": "trail_status"})["samples"] == 0
    finally:
        monkeypatch.delenv("AANYA_SCREEN_TRAIL", raising=False)
        sp.reset_trail_session()


def test_main_round_trip(monkeypatch, capsys):
    monkeypatch.setattr(sp, "read_displays", lambda: [MAIN])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"op":"displays"}'))
    assert sp.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["name"] == "Main"
