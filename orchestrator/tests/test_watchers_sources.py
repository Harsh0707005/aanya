"""Tests for the three built-in watcher source plugins:
web_page (plain HTTP diff), browser_dom (MutationObserver relay over
browser_mcp).
"""

import json
import threading
import time
from types import SimpleNamespace

import pytest

from orchestrator.watchers.sources import browser_dom, web_page

# --------------------------------------------------------------------------
# web_page
# --------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def test_web_page_first_fetch_is_baseline_no_event(monkeypatch):
    monkeypatch.setattr(web_page.requests, "get", lambda *a, **k: _FakeResponse("<html>hello</html>"))
    events = []
    inst = web_page.WebPageWatcher(1, "w", {"url": "https://x", "interval_seconds": 60}, "", emit=events.append)
    inst._stop_event = threading.Event()
    # Run one manual iteration by calling _run in a thread and stopping fast.
    t = threading.Thread(target=inst._run, daemon=True)
    t.start()
    time.sleep(0.2)
    inst._stop_event.set()
    t.join(timeout=2)
    assert events == []


def test_web_page_emits_on_change(monkeypatch):
    bodies = iter(["<html>one</html>", "<html>two</html>"])
    monkeypatch.setattr(web_page.requests, "get", lambda *a, **k: _FakeResponse(next(bodies)))
    monkeypatch.setattr(web_page, "_MIN_INTERVAL_SECONDS", 0)
    events = []
    inst = web_page.WebPageWatcher(1, "w", {"url": "https://x", "interval_seconds": 1}, "", emit=events.append)
    t = threading.Thread(target=inst._run, daemon=True)
    t.start()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not events:
        time.sleep(0.02)
    inst._stop_event.set()
    t.join(timeout=2)
    assert len(events) == 1
    assert events[0]["source"] == "web_page"
    assert "two" in events[0]["snippet"]


def test_web_page_keyword_filter_suppresses_non_matching_change(monkeypatch):
    bodies = iter(["<html>one</html>", "<html>two</html>", "<html>three keyword</html>"])
    monkeypatch.setattr(web_page.requests, "get", lambda *a, **k: _FakeResponse(next(bodies)))
    monkeypatch.setattr(web_page, "_MIN_INTERVAL_SECONDS", 0)
    events = []
    inst = web_page.WebPageWatcher(
        1, "w", {"url": "https://x", "interval_seconds": 1, "keyword": "keyword"}, "", emit=events.append
    )
    t = threading.Thread(target=inst._run, daemon=True)
    t.start()
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline and not events:
        time.sleep(0.02)
    inst._stop_event.set()
    t.join(timeout=2)
    assert len(events) == 1
    assert "three keyword" in events[0]["snippet"]


def test_web_page_fetch_error_sets_last_error_and_keeps_looping(monkeypatch):
    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        raise RuntimeError("network down")

    monkeypatch.setattr(web_page.requests, "get", boom)
    monkeypatch.setattr(web_page, "_MIN_INTERVAL_SECONDS", 0)
    inst = web_page.WebPageWatcher(1, "w", {"url": "https://x", "interval_seconds": 1}, "", emit=lambda p: None)
    t = threading.Thread(target=inst._run, daemon=True)
    t.start()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and calls["n"] < 2:
        time.sleep(0.02)
    inst._stop_event.set()
    t.join(timeout=2)
    assert calls["n"] >= 2
    assert "network down" in inst.last_error


# --------------------------------------------------------------------------
# browser_dom
# --------------------------------------------------------------------------


def test_install_script_embeds_watcher_id_and_selectors():
    script = browser_dom._install_script(42, ".container", ".item")
    assert "__aanyaWatch_42" in script
    assert json.dumps(".container") in script
    assert json.dumps(".item") in script


def test_install_script_handles_no_item_selector():
    script = browser_dom._install_script(1, ".container", "")
    assert "null" in script


def test_drain_script_embeds_watcher_id():
    script = browser_dom._drain_script(7)
    assert "__aanyaWatch_7" in script


def test_parse_eval_json_plain():
    assert browser_dom._parse_eval_json('{"installed": true, "events": []}') == {
        "installed": True,
        "events": [],
    }


def test_parse_eval_json_salvages_from_surrounding_text():
    text = 'Result:\n```json\n{"installed": true, "events": [{"text": "hi"}]}\n```'
    parsed = browser_dom._parse_eval_json(text)
    assert parsed["installed"] is True
    assert parsed["events"] == [{"text": "hi"}]


def test_parse_eval_json_gives_up_gracefully_on_garbage():
    parsed = browser_dom._parse_eval_json("not json at all")
    assert parsed == {"installed": False, "events": [], "raw": "not json at all"}


def test_normalize_config_applies_x_dm_preset():
    cfg = browser_dom.BrowserDomWatcher.normalize_config({"preset": "x_dm"})
    assert cfg["url"] == "https://x.com/messages"
    assert "container_selector" in cfg
    assert "item_selector" in cfg
    assert "preset" not in cfg


def test_normalize_config_preset_can_be_overridden():
    cfg = browser_dom.BrowserDomWatcher.normalize_config({"preset": "x_dm", "item_selector": ".custom"})
    assert cfg["item_selector"] == ".custom"


def test_normalize_config_without_preset_is_passthrough():
    cfg = browser_dom.BrowserDomWatcher.normalize_config({"url": "https://a", "container_selector": "#c"})
    assert cfg == {"url": "https://a", "container_selector": "#c"}


def test_validate_config_requires_url_and_selector():
    assert browser_dom.BrowserDomWatcher.validate_config({}) is not None
    assert browser_dom.BrowserDomWatcher.validate_config({"url": "https://a"}) is not None
    assert browser_dom.BrowserDomWatcher.validate_config({"url": "https://a", "container_selector": "#c"}) is None


class _FakeOutcome:
    def __init__(self, text, is_error=False):
        self.text = text
        self.is_error = is_error


class _FakeBrowserServer:
    def __init__(self, script_responses):
        # script_responses: list of (matcher_substring, outcome) checked in order
        self.script_responses = script_responses
        self.calls = []

    def call(self, name, arguments):
        self.calls.append((name, arguments))
        func = arguments.get("function", "") if name == "browser_evaluate" else arguments.get("url", "")
        for needle, outcome in self.script_responses:
            if needle in func or needle in str(arguments):
                return outcome
        return _FakeOutcome('{"installed": true, "events": []}')


def test_browser_dom_run_installs_then_emits_events(monkeypatch):
    fake_server = _FakeBrowserServer(
        [
            ("location.href", _FakeOutcome("https://x.com/messages")),
            ("MutationObserver", _FakeOutcome('{"installed": true, "already": false}')),
            ("splice", _FakeOutcome('{"installed": true, "events": [{"text": "new dm"}]}')),
        ]
    )
    fake_browser_mcp = SimpleNamespace(
        ensure_browser_reachable=lambda: None,
        _server=lambda: fake_server,
    )
    monkeypatch.setattr("orchestrator.tools.browser_mcp", fake_browser_mcp)
    monkeypatch.setattr(browser_dom, "_MIN_POLL_SECONDS", 0)

    events = []
    inst = browser_dom.BrowserDomWatcher(
        1, "w", {"url": "https://x.com/messages", "container_selector": ".c", "poll_interval_seconds": 1},
        "", emit=events.append,
    )
    t = threading.Thread(target=inst._run, daemon=True)
    t.start()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not events:
        time.sleep(0.02)
    inst._stop_event.set()
    t.join(timeout=2)
    assert len(events) >= 1
    assert events[0]["text"] == "new dm"
    assert events[0]["source"] == "browser_dom"


def test_browser_dom_reports_error_when_browser_unreachable(monkeypatch):
    fake_browser_mcp = SimpleNamespace(
        ensure_browser_reachable=lambda: "error: browser not reachable",
        _server=lambda: None,
    )
    monkeypatch.setattr("orchestrator.tools.browser_mcp", fake_browser_mcp)
    monkeypatch.setattr(browser_dom, "_MIN_POLL_SECONDS", 0)

    inst = browser_dom.BrowserDomWatcher(
        1, "w", {"url": "https://x", "container_selector": ".c", "poll_interval_seconds": 0}, "",
        emit=lambda p: None,
    )
    t = threading.Thread(target=inst._run, daemon=True)
    t.start()
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and inst.last_error is None:
        time.sleep(0.02)
    inst._stop_event.set()
    t.join(timeout=2)
    assert inst.last_error is not None
    assert "not reachable" in inst.last_error
