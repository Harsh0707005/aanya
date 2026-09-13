"""Tests for mac_notification — argv safety, backends, failures.

Never posts a real banner: every delivery path stubs subprocess.run.
"""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock

import pytest

from orchestrator.tools import load_tools
from orchestrator.tools.mac_notification import (
    _MESSAGE_MAX,
    _TITLE_MAX,
    _mac_notification,
)
from orchestrator.tools.registry import get_schemas, registered_names

# Nasty payload covering every injection/edge character the brief requires.
_NASTY = (
    'double "quotes" and \'single\' quotes, '
    r"backslash \ here, "
    "line1\nline2, "
    "tab\there, "
    "backticks `whoami`, "
    "$(whoami), ${HOME}, "
    "; rm -rf /, | cat, && echo, "
    "emoji 🎉🚀, "
    "café — naïve ✓ こんにちは"
)


def _ok_result() -> MagicMock:
    r = MagicMock()
    r.returncode = 0
    r.stdout = ""
    r.stderr = ""
    return r


# ---------------------------------------------------------------------------
# 1. Nasty-input safety (structural)
# ---------------------------------------------------------------------------


def test_nasty_input_arrives_as_own_argv_element(monkeypatch):
    """Quotes / $(...) / backticks / etc. are one intact argv element — never shell-joined."""
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["kwargs"] = kwargs
        return _ok_result()

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "terminal-notifier")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_terminal_notifier",
        lambda: "/fake/terminal-notifier",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    result = _mac_notification(title="Safe title", message=_NASTY)
    assert result.startswith("Notification delivered:")
    assert captured["kwargs"].get("shell") is not True
    assert "shell" not in captured["kwargs"] or captured["kwargs"]["shell"] is False

    argv = captured["argv"]
    # Message must appear as its own element, byte-for-byte identical.
    assert _NASTY in argv
    assert argv.count(_NASTY) == 1
    # No single joined shell string containing the whole command.
    assert not any(";" in a and "terminal-notifier" in a for a in argv)
    # Flag + value are separate entries.
    msg_idx = argv.index(_NASTY)
    assert argv[msg_idx - 1] == "-message"


def test_nasty_title_round_trips_as_own_element(monkeypatch):
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["kwargs"] = kwargs
        return _ok_result()

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "terminal-notifier")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_terminal_notifier",
        lambda: "/fake/terminal-notifier",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    result = _mac_notification(title=_NASTY, message="body ok")
    assert result.startswith("Notification delivered:")
    assert captured["kwargs"].get("shell") is not True
    assert _NASTY in captured["argv"]
    assert captured["argv"].count(_NASTY) == 1
    assert captured["argv"][captured["argv"].index(_NASTY) - 1] == "-title"


# ---------------------------------------------------------------------------
# 2. osascript path — values AFTER `--`, not in -e text
# ---------------------------------------------------------------------------


def test_osascript_passes_text_after_separator(monkeypatch):
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["kwargs"] = kwargs
        return _ok_result()

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "osascript")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_osascript",
        lambda: "/usr/bin/osascript",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    title = 'He said "hi" and $(rm -rf /)'
    message = "line1\nline2 with `backticks` and 'quotes'"
    subtitle = "sub $(whoami)"
    result = _mac_notification(title=title, message=message, subtitle=subtitle, sound="Glass")
    assert result.startswith("Notification delivered:")
    assert "via osascript" in result
    assert captured["kwargs"].get("shell") is not True

    argv = captured["argv"]
    assert "--" in argv
    sep = argv.index("--")
    after = argv[sep + 1 :]
    assert title in after
    assert message in after
    assert subtitle in after
    assert "Glass" in after

    # User text must NOT appear inside any -e AppleScript fragment.
    e_fragments = [argv[i + 1] for i, a in enumerate(argv) if a == "-e" and i + 1 < sep]
    for frag in e_fragments:
        assert title not in frag
        assert message not in frag
        assert "$(rm -rf /)" not in frag
        assert "`backticks`" not in frag


# ---------------------------------------------------------------------------
# 3. terminal-notifier path — separate -title/-message pairs
# ---------------------------------------------------------------------------


def test_terminal_notifier_argv_pairs(monkeypatch):
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        return _ok_result()

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "terminal-notifier")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_terminal_notifier",
        lambda: "/opt/homebrew/bin/terminal-notifier",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    result = _mac_notification(
        title="T",
        message="M",
        subtitle="S",
        sound="Ping",
        group="aanya-jobs",
    )
    assert result.startswith("Notification delivered:")
    assert "via terminal-notifier" in result
    argv = captured["argv"]
    assert argv[0] == "/opt/homebrew/bin/terminal-notifier"
    assert argv[argv.index("-title") + 1] == "T"
    assert argv[argv.index("-message") + 1] == "M"
    assert argv[argv.index("-subtitle") + 1] == "S"
    assert argv[argv.index("-sound") + 1] == "Ping"
    assert argv[argv.index("-group") + 1] == "aanya-jobs"


# ---------------------------------------------------------------------------
# 4. Empty / whitespace inputs — error, no subprocess
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title,message",
    [
        ("", "hello"),
        ("hello", ""),
        ("   ", "hello"),
        ("hello", "   \n\t  "),
        ("", ""),
    ],
)
def test_empty_inputs_error_without_subprocess(monkeypatch, title, message):
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("subprocess.run must not be called")

    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", boom)
    result = _mac_notification(title=title, message=message)
    assert result.startswith("error:")
    assert "required" in result.lower()
    assert called["n"] == 0


# ---------------------------------------------------------------------------
# 5. Very long input — truncate, bound argv length
# ---------------------------------------------------------------------------


def test_very_long_message_is_truncated(monkeypatch):
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        return _ok_result()

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "terminal-notifier")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_terminal_notifier",
        lambda: "/fake/tn",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    huge = "x" * 50_000
    result = _mac_notification(title="ok", message=huge)
    assert result.startswith("Notification delivered:")
    assert "truncated" in result.lower()
    msg = captured["argv"][captured["argv"].index("-message") + 1]
    assert len(msg) <= _MESSAGE_MAX
    assert len(msg) < 50_000
    assert msg.endswith("…")


def test_very_long_title_is_truncated(monkeypatch):
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        return _ok_result()

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "osascript")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_osascript",
        lambda: "/usr/bin/osascript",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    huge = "T" * 50_000
    result = _mac_notification(title=huge, message="body")
    assert result.startswith("Notification delivered:")
    assert "truncated" in result.lower()
    sep = captured["argv"].index("--")
    title_arg = captured["argv"][sep + 1]
    assert len(title_arg) <= _TITLE_MAX


# ---------------------------------------------------------------------------
# 6. Failure reporting
# ---------------------------------------------------------------------------


def test_nonzero_exit_reports_failure(monkeypatch):
    def fake_run(*_a, **_k):
        r = MagicMock()
        r.returncode = 1
        r.stdout = ""
        r.stderr = "something went wrong"
        return r

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "terminal-notifier")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_terminal_notifier",
        lambda: "/fake/tn",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    result = _mac_notification(title="t", message="m")
    assert not result.startswith("Notification delivered:")
    assert "error:" in result.lower() or "couldn't" in result.lower()
    assert "failed" in result.lower() or "couldn't" in result.lower()


def test_permission_style_stderr_is_plain(monkeypatch):
    def fake_run(*_a, **_k):
        r = MagicMock()
        r.returncode = 1
        r.stdout = ""
        r.stderr = "Error: not authorized to send notifications"
        return r

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "osascript")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_osascript",
        lambda: "/usr/bin/osascript",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    result = _mac_notification(title="t", message="m")
    assert not result.startswith("Notification delivered:")
    assert "couldn't post the notification" in result
    assert "System Settings" in result


def test_timeout_reports_clearly(monkeypatch):
    def fake_run(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="tn", timeout=10)

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "terminal-notifier")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_terminal_notifier",
        lambda: "/fake/tn",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    result = _mac_notification(title="t", message="m")
    assert not result.startswith("Notification delivered:")
    assert "timed out" in result.lower()


def test_file_not_found_reports_clearly(monkeypatch):
    def fake_run(*_a, **_k):
        raise FileNotFoundError("no such file")

    monkeypatch.setenv("AANYA_NOTIFY_BACKEND", "terminal-notifier")
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_terminal_notifier",
        lambda: "/fake/tn",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    result = _mac_notification(title="t", message="m")
    assert not result.startswith("Notification delivered:")
    assert "error:" in result.lower()
    assert "disappeared" in result.lower() or "not found" in result.lower() or "failed" in result.lower()


# ---------------------------------------------------------------------------
# 7. Missing binary fallback
# ---------------------------------------------------------------------------


def test_falls_back_to_osascript_when_tn_missing(monkeypatch):
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        return _ok_result()

    monkeypatch.delenv("AANYA_NOTIFY_BACKEND", raising=False)
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_terminal_notifier",
        lambda: None,
    )
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_osascript",
        lambda: "/usr/bin/osascript",
    )
    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", fake_run)

    result = _mac_notification(title="t", message="m")
    assert result.startswith("Notification delivered:")
    assert "via osascript" in result
    assert captured["argv"][0] == "/usr/bin/osascript"
    assert "--" in captured["argv"]


def test_both_backends_missing_clear_error(monkeypatch):
    monkeypatch.delenv("AANYA_NOTIFY_BACKEND", raising=False)
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_terminal_notifier",
        lambda: None,
    )
    monkeypatch.setattr(
        "orchestrator.tools.mac_notification._find_osascript",
        lambda: None,
    )

    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("should not run")

    monkeypatch.setattr("orchestrator.tools.mac_notification.subprocess.run", boom)
    result = _mac_notification(title="t", message="m")
    assert result.startswith("error:")
    assert "no notification backend" in result.lower()
    assert called["n"] == 0


# ---------------------------------------------------------------------------
# 8. Register / auto-discovery + schema
# ---------------------------------------------------------------------------


def test_tool_registered_with_required_fields():
    load_tools()
    assert "mac_notification" in registered_names()
    schemas = get_schemas(["mac_notification"])
    assert len(schemas) == 1
    schema = schemas[0]
    assert schema["name"] == "mac_notification"
    required = schema["parameters"].get("required") or []
    assert "title" in required
    assert "message" in required
    props = schema["parameters"]["properties"]
    assert "title" in props
    assert "message" in props
