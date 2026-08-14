"""Tests for the post-capture camera flash.

The AppKit overlay itself isn't unit-tested here — it needs a window server —
so these cover the gating, the fire-and-forget contract, and that a broken
flash can never take the capture path down.
"""

from __future__ import annotations

import base64
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestrator import flash, vision

_FLASH_SRC = Path(__file__).resolve().parents[2] / "flash.py"


@pytest.fixture(autouse=True)
def _restore_flash_env(monkeypatch):
    """Each test starts from the default (flash enabled) unless it opts out."""
    monkeypatch.delenv("AANYA_CAPTURE_FLASH", raising=False)


def test_flash_wanted_defaults_on(monkeypatch):
    monkeypatch.delenv("AANYA_CAPTURE_FLASH", raising=False)
    assert flash.flash_wanted() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "OFF", "False", "No"])
def test_flash_wanted_opt_out(monkeypatch, value):
    monkeypatch.setenv("AANYA_CAPTURE_FLASH", value)
    assert flash.flash_wanted() is False


def test_trigger_is_noop_when_disabled(monkeypatch):
    monkeypatch.setenv("AANYA_CAPTURE_FLASH", "0")
    called = {"in_process": 0, "spawn": 0}

    def mark_in():
        called["in_process"] += 1
        return True

    def mark_spawn():
        called["spawn"] += 1

    monkeypatch.setattr(flash, "_try_schedule_in_process", mark_in)
    monkeypatch.setattr(flash, "_spawn_subprocess", mark_spawn)
    flash.trigger_capture_flash()
    assert called == {"in_process": 0, "spawn": 0}


def test_trigger_is_noop_off_macos(monkeypatch):
    monkeypatch.setattr(flash.sys, "platform", "linux")
    called = {"spawn": 0}
    monkeypatch.setattr(
        flash, "_spawn_subprocess", lambda: called.__setitem__("spawn", called["spawn"] + 1)
    )
    flash.trigger_capture_flash()
    assert called["spawn"] == 0


def test_trigger_prefers_in_process_when_available(monkeypatch):
    monkeypatch.setattr(flash.sys, "platform", "darwin")
    called = {"spawn": 0}
    monkeypatch.setattr(flash, "_try_schedule_in_process", lambda: True)
    monkeypatch.setattr(
        flash, "_spawn_subprocess", lambda: called.__setitem__("spawn", called["spawn"] + 1)
    )
    flash.trigger_capture_flash()
    assert called["spawn"] == 0


def test_trigger_falls_back_to_subprocess(monkeypatch):
    monkeypatch.setattr(flash.sys, "platform", "darwin")
    called = {"spawn": 0}
    monkeypatch.setattr(flash, "_try_schedule_in_process", lambda: False)
    monkeypatch.setattr(
        flash, "_spawn_subprocess", lambda: called.__setitem__("spawn", called["spawn"] + 1)
    )
    flash.trigger_capture_flash()
    assert called["spawn"] == 1


def test_trigger_swallows_internal_errors(monkeypatch):
    monkeypatch.setattr(flash.sys, "platform", "darwin")

    def boom():
        raise RuntimeError("no display")

    monkeypatch.setattr(flash, "_try_schedule_in_process", boom)
    flash.trigger_capture_flash()  # must not raise


def test_spawn_subprocess_invokes_module(monkeypatch):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return MagicMock()

    monkeypatch.setattr(flash.subprocess, "Popen", fake_popen)
    flash._spawn_subprocess()
    assert seen["argv"][:3] == [sys.executable, "-m", "orchestrator.flash"]
    assert seen["kwargs"]["start_new_session"] is True
    assert seen["kwargs"]["stdout"] is flash.subprocess.DEVNULL


def _mkstemp(tmp_path, suffix):
    path = tmp_path / f"cap{suffix}"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL)
    return fd, str(path)


def _fake_successful_capture(monkeypatch, tmp_path, *, on_flash=None):
    """Stub screencapture/sips so capture_screen succeeds without a real display."""
    payload = b"\x89PNG\r\n\x1a\nfake-pixels"
    flashes: list[bool] = []

    def fake_run(args, **kwargs):
        if args and args[0] == "screencapture":
            with open(args[-1], "wb") as f:
                f.write(payload)
            return MagicMock(returncode=0, stderr="")
        if args and args[0] == "sips":
            return MagicMock(returncode=0, stderr="")
        raise AssertionError(f"unexpected subprocess: {args}")

    def record_flash():
        flashes.append(True)
        if on_flash is not None:
            on_flash()

    monkeypatch.setattr(vision.subprocess, "run", fake_run)
    monkeypatch.setattr(
        vision.tempfile, "mkstemp", lambda suffix=".png": _mkstemp(tmp_path, suffix)
    )
    # capture_screen does `from .flash import trigger_capture_flash` at call
    # time, so patching the flash module attribute is what it binds.
    monkeypatch.setattr(flash, "trigger_capture_flash", record_flash)
    return flashes, payload


def test_successful_capture_triggers_flash(monkeypatch, tmp_path):
    flashes, payload = _fake_successful_capture(monkeypatch, tmp_path)
    image, err = vision.capture_screen("full")
    assert err is None
    assert image == base64.b64encode(payload).decode("ascii")
    assert flashes == [True]


def test_failed_flash_does_not_break_capture(monkeypatch, tmp_path):
    def boom():
        raise RuntimeError("AppKit exploded")

    flashes, payload = _fake_successful_capture(monkeypatch, tmp_path, on_flash=boom)
    image, err = vision.capture_screen("full")
    assert err is None
    assert image == base64.b64encode(payload).decode("ascii")
    assert flashes == [True]  # attempted; exception swallowed by vision


def test_opt_out_skips_flash_during_capture(monkeypatch, tmp_path):
    """AANYA_CAPTURE_FLASH=0: capture still works, no overlay is scheduled."""
    monkeypatch.setenv("AANYA_CAPTURE_FLASH", "0")
    monkeypatch.setattr(flash.sys, "platform", "darwin")
    called = {"spawn": 0, "in": 0}

    def mark_in():
        called["in"] += 1
        return True

    def mark_spawn():
        called["spawn"] += 1

    monkeypatch.setattr(flash, "_try_schedule_in_process", mark_in)
    monkeypatch.setattr(flash, "_spawn_subprocess", mark_spawn)

    payload = b"\x89PNG\r\n\x1a\nfake"

    def fake_run(args, **kwargs):
        if args and args[0] == "screencapture":
            with open(args[-1], "wb") as f:
                f.write(payload)
            return MagicMock(returncode=0, stderr="")
        if args and args[0] == "sips":
            return MagicMock(returncode=0, stderr="")
        raise AssertionError(args)

    monkeypatch.setattr(vision.subprocess, "run", fake_run)
    monkeypatch.setattr(
        vision.tempfile, "mkstemp", lambda suffix=".png": _mkstemp(tmp_path, suffix)
    )
    # Leave trigger_capture_flash as the real function — it must honour the flag.

    image, err = vision.capture_screen("full")
    assert err is None
    assert image == base64.b64encode(payload).decode("ascii")
    assert called == {"spawn": 0, "in": 0}


def test_failed_capture_does_not_flash(monkeypatch, tmp_path):
    flashes: list[bool] = []

    def fake_run(args, **kwargs):
        return MagicMock(returncode=1, stderr="could not create image: not authorized")

    monkeypatch.setattr(vision.subprocess, "run", fake_run)
    monkeypatch.setattr(
        vision.tempfile, "mkstemp", lambda suffix=".png": _mkstemp(tmp_path, suffix)
    )
    monkeypatch.setattr(flash, "trigger_capture_flash", lambda: flashes.append(True))

    image, err = vision.capture_screen("full")
    assert image is None
    assert err is not None and "Screen Recording" in err
    assert flashes == []


def test_appkit_only_imported_lazily_inside_functions():
    """Every AppKit import must be indented — never at module level — so the
    Linux server can import orchestrator.flash without pyobjc."""
    text = _FLASH_SRC.read_text()
    for i, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith(("from AppKit", "import AppKit")):
            assert line[:1] in " \t", f"AppKit imported at module level on line {i}"
