"""Tests for the three built-in watcher source plugins:
web_page (plain HTTP diff), browser_dom (MutationObserver relay over
browser_mcp), and gmail_imap (IMAP IDLE + its own OAuth token handling).
"""

import json
import threading
import time
from types import SimpleNamespace

import pytest

from orchestrator.watchers.sources import browser_dom, gmail_imap, web_page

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


# --------------------------------------------------------------------------
# gmail_imap
# --------------------------------------------------------------------------


def _fake_id_token(email_addr: str) -> str:
    import base64

    def b64(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    header = b64({"alg": "none"})
    payload = b64({"email": email_addr})
    return f"{header}.{payload}.sig"


def test_email_from_id_token_decodes_payload():
    token = _fake_id_token("someone@gmail.com")
    assert gmail_imap._email_from_id_token(token) == "someone@gmail.com"


def test_email_from_id_token_returns_none_on_garbage():
    assert gmail_imap._email_from_id_token("not-a-jwt") is None


def test_xoauth2_string_format():
    s = gmail_imap._xoauth2_string("a@b.com", "TOKEN123")
    assert s == "user=a@b.com\x01auth=Bearer TOKEN123\x01\x01"


def test_token_save_load_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail_imap, "_TOKEN_DIR", tmp_path)
    gmail_imap._save_imap_token("acct", {"access_token": "abc", "email": "a@b.com"})
    loaded = gmail_imap._load_imap_token("acct")
    assert loaded == {"access_token": "abc", "email": "a@b.com"}
    assert gmail_imap._load_imap_token("missing") is None


def test_store_imap_token_preserves_prior_refresh_token_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail_imap, "_TOKEN_DIR", tmp_path)
    gmail_imap._save_imap_token("acct", {"access_token": "old", "refresh_token": "R1", "email": "a@b.com"})
    entry = gmail_imap._store_imap_token("acct", {"access_token": "new", "expires_in": 3600})
    assert entry["refresh_token"] == "R1"
    assert entry["access_token"] == "new"
    assert entry["email"] == "a@b.com"


def test_store_imap_token_captures_email_from_id_token(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail_imap, "_TOKEN_DIR", tmp_path)
    payload = {
        "access_token": "new",
        "expires_in": 3600,
        "refresh_token": "R1",
        "id_token": _fake_id_token("fresh@gmail.com"),
    }
    entry = gmail_imap._store_imap_token("acct", payload)
    assert entry["email"] == "fresh@gmail.com"


def test_get_imap_token_returns_cached_when_still_valid(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail_imap, "_TOKEN_DIR", tmp_path)
    gmail_imap._save_imap_token(
        "acct", {"access_token": "cached", "email": "a@b.com", "expires_at": time.time() + 3600}
    )
    token = gmail_imap._get_imap_token("acct", {"client_id": "x"}, interactive=False)
    assert token["access_token"] == "cached"


def test_get_imap_token_noninteractive_without_cache_raises_not_authenticated(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail_imap, "_TOKEN_DIR", tmp_path)
    with pytest.raises(RuntimeError, match="not_authenticated"):
        gmail_imap._get_imap_token("acct", {"client_id": "x"}, interactive=False)


def test_get_imap_token_refreshes_expired_token_using_refresh_token(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail_imap, "_TOKEN_DIR", tmp_path)
    gmail_imap._save_imap_token(
        "acct",
        {"access_token": "stale", "refresh_token": "R1", "email": "a@b.com", "expires_at": time.time() - 10},
    )
    monkeypatch.setattr(
        gmail_imap,
        "_request_refresh_token",
        lambda creds, refresh_token: {"access_token": "refreshed", "expires_in": 3600},
    )
    token = gmail_imap._get_imap_token("acct", {"client_id": "x"}, interactive=False)
    assert token["access_token"] == "refreshed"
    assert token["email"] == "a@b.com"  # carried over from the prior cached entry


class _FakeSock:
    def __init__(self):
        self.timeout_calls = []

    def settimeout(self, t):
        # _idle_once must never set a timeout on the SSL socket directly —
        # see the regression test below.
        self.timeout_calls.append(t)


class _FakeImap:
    """Enough of imaplib.IMAP4_SSL's surface for _idle_once."""

    def __init__(self, lines_after_idle):
        self.sock = _FakeSock()
        self._lines = list(lines_after_idle)
        self.sent = []

    def send(self, data):
        self.sent.append(data)

    def readline(self):
        if not self._lines:
            return b""
        return self._lines.pop(0)


class _FakeSelect:
    """Drop-in replacement for the `select` module, implementing only the
    `.select()` call `_idle_once` makes. `script` is a list of bools
    (readable or not), one consumed per call — extra calls fall back to
    "not readable" so a test doesn't have to predict every poll tick."""

    def __init__(self, script):
        self._script = list(script)
        self.calls = []

    def select(self, rlist, wlist, xlist, timeout):
        self.calls.append(timeout)
        readable = self._script.pop(0) if self._script else False
        return (list(rlist) if readable else [], [], [])


def test_idle_once_detects_exists(monkeypatch):
    imap = _FakeImap([b"+ idling\r\n", b"* 5 EXISTS\r\n", b"IA1 OK IDLE terminated\r\n"])
    monkeypatch.setattr(gmail_imap, "select", _FakeSelect([True]))
    stop = threading.Event()
    result = gmail_imap._idle_once(imap, deadline=time.monotonic() + 5, stop_event=stop)
    assert result == "exists"
    assert imap.sent[-1] == b"DONE\r\n"


def test_idle_once_never_sets_a_socket_timeout(monkeypatch):
    """Regression guard: setting a timeout on the SSL socket makes every
    read after the FIRST timeout raise `OSError: cannot read from timed out
    object` instead of `socket.timeout`, which killed the IDLE loop
    permanently (root cause of the original bug). `_idle_once` must poll via
    `select.select` and leave the socket in blocking mode."""
    imap = _FakeImap([b"+ idling\r\n", b"* 1 EXISTS\r\n", b"IA1 OK IDLE terminated\r\n"])
    monkeypatch.setattr(gmail_imap, "select", _FakeSelect([True]))
    stop = threading.Event()
    result = gmail_imap._idle_once(imap, deadline=time.monotonic() + 5, stop_event=stop)
    assert result == "exists"
    assert imap.sock.timeout_calls == []


def test_idle_once_polls_with_a_bounded_interval(monkeypatch):
    """Each select() wait is capped (~1s), so stop_event/deadline are
    honored promptly instead of blocking for the whole IDLE window."""
    imap = _FakeImap([b"+ idling\r\n", b"* 2 EXISTS\r\n", b"IA1 OK IDLE terminated\r\n"])
    fake_select = _FakeSelect([False, False, True])
    monkeypatch.setattr(gmail_imap, "select", fake_select)
    stop = threading.Event()
    result = gmail_imap._idle_once(imap, deadline=time.monotonic() + 5, stop_event=stop)
    assert result == "exists"
    assert len(fake_select.calls) == 3
    assert all(0 < t <= 1.0 for t in fake_select.calls)


def test_idle_once_times_out_when_deadline_passes(monkeypatch):
    imap = _FakeImap([b"+ idling\r\n"])
    # Never readable -> the loop just keeps polling select() until the
    # deadline passes on its own.
    monkeypatch.setattr(gmail_imap, "select", _FakeSelect([]))
    stop = threading.Event()
    result = gmail_imap._idle_once(imap, deadline=time.monotonic() + 0.2, stop_event=stop)
    assert result == "timeout"


def test_idle_once_honors_stop_event(monkeypatch):
    imap = _FakeImap([b"+ idling\r\n"])
    monkeypatch.setattr(gmail_imap, "select", _FakeSelect([]))
    stop = threading.Event()
    stop.set()
    result = gmail_imap._idle_once(imap, deadline=time.monotonic() + 5, stop_event=stop)
    assert result == "stopped"


def test_idle_once_raises_if_idle_not_accepted():
    imap = _FakeImap([b"BAD command unknown\r\n"])
    stop = threading.Event()
    with pytest.raises(RuntimeError, match="IDLE not accepted"):
        gmail_imap._idle_once(imap, deadline=time.monotonic() + 5, stop_event=stop)


class _FakeFetchImap:
    def fetch(self, uid, spec):
        return "OK", [(b"1 (BODY[HEADER])", b"From: a@b.com\r\nSubject: hi there\r\nDate: today\r\n\r\n")]


def test_fetch_summary_parses_headers():
    summary = gmail_imap._fetch_summary(_FakeFetchImap(), b"1", "acct", "INBOX")
    assert summary["from"] == "a@b.com"
    assert summary["subject"] == "hi there"
    assert summary["account"] == "acct"
    assert summary["folder"] == "INBOX"
    assert summary["source"] == "gmail_imap"


def test_config_schema_requires_account_name():
    assert gmail_imap.GmailImapWatcher.validate_config({}) is not None
    assert gmail_imap.GmailImapWatcher.validate_config({"account_name": "primary"}) is None


def test_preflight_reports_missing_credentials(monkeypatch):
    monkeypatch.setattr(gmail_imap, "_load_credentials", lambda: "error: Google credentials missing.")
    err = gmail_imap.GmailImapWatcher.preflight({"account_name": "primary"})
    assert err == "error: Google credentials missing."
