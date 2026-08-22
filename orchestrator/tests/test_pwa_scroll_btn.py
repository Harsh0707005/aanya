"""Node-level checks for the PWA scroll-to-bottom button."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "pwa_scroll_btn_cases.js"


def _node() -> str:
    exe = shutil.which("node")
    assert exe, "node is required to test the PWA scroll button"
    return exe


def test_pwa_scroll_to_bottom_button():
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
    assert "all scroll-button checks passed" in result.stdout
