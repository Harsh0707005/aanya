"""Unit tests for the CDP browser projector (no live Chrome required).

Covers target picking, latest-frame semantics (drop stale, never queue),
listener notification, and the short-url label helper. The live CDP path is
exercised separately with a real browser when one is available.
"""

from __future__ import annotations

import threading

import pytest

from orchestrator.browser.projector import (
    BrowserProjector,
    get_projector,
    list_targets,
    pick_page_target,
    short_url,
)


def test_pick_page_target_prefers_http_page_over_chrome_ui():
    targets = [
        {
            "type": "page",
            "url": "chrome://settings/",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/a",
        },
        {
            "type": "background_page",
            "url": "chrome-extension://abc/bg.html",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/b",
        },
        {
            "type": "page",
            "url": "about:blank",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/c",
        },
        {
            "type": "page",
            "url": "https://example.com/inbox",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/d",
        },
    ]
    picked = pick_page_target(targets)
    assert picked is not None
    assert picked["url"] == "https://example.com/inbox"


def test_pick_page_target_empty_or_no_pages():
    assert pick_page_target([]) is None
    assert pick_page_target([{"type": "browser", "url": "chrome://"}]) is None
    assert (
        pick_page_target(
            [{"type": "page", "url": "https://x.test", "webSocketDebuggerUrl": ""}]
        )
        is None
    )


def test_short_url_compacts_host_and_path():
    assert short_url(None) == ""
    assert short_url("") == ""
    assert short_url("https://www.example.com/") == "www.example.com"
    assert short_url("https://www.example.com/path/here?q=1") == "www.example.com/path/here…"
    long = "https://www.example.com/" + ("x" * 80)
    assert len(short_url(long, max_len=40)) <= 40
    assert short_url(long, max_len=40).endswith("…")


def test_latest_frame_keeps_only_newest_never_queues():
    """Frame storms must not build a queue — only the latest JPEG is retained."""
    proj = BrowserProjector(base_url="http://127.0.0.1:1")  # unreachable
    seen: list[bytes | None] = []
    proj.add_listener(lambda jpeg, _url: seen.append(jpeg))

    assert proj.latest_frame() is None
    assert not proj.is_active()

    proj._store_frame(b"JPEG-1", "http://a.test/")
    proj._store_frame(b"JPEG-2", "http://a.test/")
    proj._store_frame(b"JPEG-3", "http://b.test/x")

    assert proj.latest_frame() == b"JPEG-3"
    assert proj.current_url() == "http://b.test/x"
    assert proj.is_active()
    # Every frame notified, but storage holds only the last.
    assert seen == [b"JPEG-1", b"JPEG-2", b"JPEG-3"]

    proj._set_inactive()
    assert proj.latest_frame() is None
    assert not proj.is_active()
    assert seen[-1] is None


def test_listener_add_remove_and_broken_listener_ignored():
    proj = BrowserProjector(base_url="http://127.0.0.1:1")
    good: list[int] = []

    def boom(_j, _u):
        raise RuntimeError("listener exploded")

    def ok(j, _u):
        good.append(0 if j is None else len(j))

    proj.add_listener(boom)
    proj.add_listener(ok)
    proj.add_listener(ok)  # duplicate — only once
    proj._store_frame(b"abcd", "http://x.test/")
    assert good == [4]

    proj.remove_listener(ok)
    proj._store_frame(b"xyz", "http://x.test/")
    assert good == [4]  # removed — no further appends


def test_start_stop_idempotent_without_browser():
    """With no CDP endpoint, start/stop must not raise or hang."""
    proj = BrowserProjector(base_url="http://127.0.0.1:1")
    proj.start()
    proj.start()  # idempotent
    # Give the reconnect loop a tick against the dead endpoint.
    threading.Event().wait(0.3)
    assert proj.latest_frame() is None
    proj.stop()
    proj.stop()  # idempotent
    assert not proj.is_active()


def test_list_targets_returns_empty_when_unreachable():
    assert list_targets("http://127.0.0.1:1", timeout=0.2) == []


def test_get_projector_singleton():
    a = get_projector()
    b = get_projector()
    assert a is b


def test_hud_wires_projector_lifecycle():
    """HUD panel attaches/detaches the projector around its run loop.

    Reads panel.py as text on purpose — importing ``orchestrator.hud.panel``
    pulls AppKit into ``sys.modules``, which breaks the separate test that
    asserts the Linux server/cli never load the GUI.
    """
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "hud" / "panel.py").read_text()
    assert "class BrowserProjectionView" in src
    assert "def attach_browser_projection" in src
    assert "def detach_browser_projection" in src
    assert "get_projector" in src
    assert "add_listener" in src
    assert "attach_browser_projection()" in src
    assert "detach_browser_projection()" in src
    assert "_PROJ_BLOCK_H" in src
    # Must not touch audio/loop/core or the browser_* MCP tool path.
    assert "browser_mcp" not in src
    assert "from ..voice.loop" not in src
    assert "from ..core" not in src


@pytest.mark.skipif(
    list_targets() == [],
    reason="automation Chrome not listening on :9222",
)
def test_live_cdp_screencast_delivers_jpeg_frame():
    """Optional live check — only runs when the automation browser is up."""
    import time

    proj = BrowserProjector(every_nth_frame=1)
    try:
        proj.start()
        deadline = time.time() + 8
        while time.time() < deadline and not proj.latest_frame():
            time.sleep(0.2)
        frame = proj.latest_frame()
        assert frame is not None
        assert frame[:2] == b"\xff\xd8"  # JPEG SOI
        assert proj.is_active()
        assert proj.current_url()
    finally:
        proj.stop()
