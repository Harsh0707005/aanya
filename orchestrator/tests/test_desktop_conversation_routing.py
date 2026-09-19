"""Node-level checks for the desktop Electron client's conversation/task
routing helpers (desktop/renderer/app.js) — see the bug this guards against
in the commit that added it: a background task's dispatch ack / live
activity / final result migrating to whatever conversation the user
switches to mid-task, instead of staying pinned to the one it was
dispatched from.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "desktop_conversation_routing_cases.js"


def _node() -> str:
    exe = shutil.which("node")
    assert exe, "node is required to test desktop conversation routing"
    return exe


def test_desktop_conversation_routing():
    result = subprocess.run(
        [_node(), str(HARNESS)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=20,
    )
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "all desktop conversation-routing checks passed" in result.stdout
