"""notify.send_email(bcc=…) hands Resend a `bcc` list; blanks are dropped and
the field is absent when no bcc is given. Uses the sender sink — no network."""

from orchestrator import notify


def _capture(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key")
    seen: dict = {}
    notify.set_sender(lambda api_key, payload: (seen.update(payload), {"id": "msg_1"})[1])
    return seen


def test_send_email_passes_bcc_to_resend(monkeypatch):
    seen = _capture(monkeypatch)
    try:
        res = notify.send_email("to@example.test", "hi", "<p>h</p>", text="t",
                                bcc=["operator@example.test", "  ", None, " second@example.test "])
    finally:
        notify.reset_sender()
    assert res["ok"] and res["id"] == "msg_1"
    assert seen["to"] == ["to@example.test"]
    assert seen["bcc"] == ["operator@example.test", "second@example.test"]  # blanks/None dropped, whitespace trimmed


def test_send_email_omits_bcc_when_not_given(monkeypatch):
    seen = _capture(monkeypatch)
    try:
        res = notify.send_email("to@example.test", "hi", "<p>h</p>")
    finally:
        notify.reset_sender()
    assert res["ok"]
    assert "bcc" not in seen


def test_send_email_passes_cc_to_resend_and_omits_it_when_not_given(monkeypatch):
    seen = _capture(monkeypatch)
    try:
        res = notify.send_email("to@example.test", "hi", "<p>h</p>", cc=[" copy@example.test ", "", None])
        assert res["ok"] and seen["cc"] == ["copy@example.test"] and "bcc" not in seen
        seen.clear()
        notify.send_email("to@example.test", "hi", "<p>h</p>")
        assert "cc" not in seen
    finally:
        notify.reset_sender()
