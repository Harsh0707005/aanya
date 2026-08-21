"""Node-level checks for the iOS-suspend / background-pending PWA fix."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "pwa_ios_suspend_cases.js"


def _node() -> str:
    exe = shutil.which("node")
    assert exe, "node is required to test the iOS-suspend PWA fix"
    return exe


def test_pwa_ios_suspend_background_pending():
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
    assert "all iOS-suspend checks passed" in result.stdout
