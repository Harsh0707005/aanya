"""The relay keeps aanya's Chrome from coming to the front (see cdp_relay.py)."""
import json

from orchestrator import cdp_relay


def test_bring_forward_commands_are_answered_without_reaching_chrome():
    for method in ("Page.bringToFront", "Target.activateTarget"):
        forward, reply = cdp_relay.rewrite_client_message(json.dumps({"id": 7, "method": method, "sessionId": "S"}))
        assert forward is None
        assert json.loads(reply) == {"id": 7, "result": {}, "sessionId": "S"}


def test_new_tabs_open_as_background_windows():
    forward, reply = cdp_relay.rewrite_client_message(
        json.dumps({"id": 3, "method": "Target.createTarget", "params": {"url": "about:blank"}}))
    assert reply is None
    assert json.loads(forward)["params"] == {"url": "about:blank", "background": True, "newWindow": True}


def test_everything_else_passes_through_unchanged():
    raw = json.dumps({"id": 1, "method": "Page.navigate", "params": {"url": "https://example.com"}, "sessionId": "S"})
    assert cdp_relay.rewrite_client_message(raw) == (raw, None)
    assert cdp_relay.rewrite_client_message("not json") == ("not json", None)


def test_switched_off_means_chrome_directly(monkeypatch):
    monkeypatch.setenv("AANYA_BROWSER_FOREGROUND", "1")
    assert cdp_relay.endpoint_for("http://127.0.0.1:9222/") == "http://127.0.0.1:9222"
