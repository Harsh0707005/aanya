"""Keep the user's app in front while aanya works in the background.

Playwright brings Chrome forward when it opens or selects a tab, and launching
an app normally activates it. Either pulls the user out of whatever they were
doing. `user_keeps_focus()` notes the frontmost app before an action and, if
the action took focus, hands it straight back.

Both halves need no permission prompt: `lsappinfo` reads the frontmost app, and
the app is re-activated by pid through the AppKit bridge in `osascript -l
JavaScript` (no Apple Events, so no Automation consent). The desktop app's
browser bridge does the same (desktop/lib/device-browser.js).

AANYA_BROWSER_FOREGROUND=1 turns it off. Off macOS it does nothing.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
from typing import Iterator


def _enabled() -> bool:
    return sys.platform == "darwin" and os.environ.get("AANYA_BROWSER_FOREGROUND", "").strip() != "1"


def _run(argv: list[str]) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=3).stdout or ""
    except Exception:
        return ""


def frontmost_pid() -> int | None:
    asn = _run(["lsappinfo", "front"]).strip()
    if not asn:
        return None
    m = re.search(r"=\s*(\d+)", _run(["lsappinfo", "info", "-only", "pid", asn]))
    return int(m.group(1)) if m else None


def activate_pid(pid: int) -> None:
    try:
        n = int(pid)
    except (TypeError, ValueError):
        return
    if n <= 0:
        return
    _run([
        "osascript", "-l", "JavaScript", "-e",
        f"ObjC.import('AppKit'); var a = $.NSRunningApplication.runningApplicationWithProcessIdentifier({n}); "
        "if (a) a.activateWithOptions($.NSApplicationActivateIgnoringOtherApps); 'ok'",
    ])


@contextlib.contextmanager
def user_keeps_focus() -> Iterator[None]:
    """Run the body; if it changed the frontmost app, give focus back."""
    if not _enabled():
        yield
        return
    before = frontmost_pid()
    try:
        yield
    finally:
        if before:
            now = frontmost_pid()
            if now and now != before:
                activate_pid(before)
