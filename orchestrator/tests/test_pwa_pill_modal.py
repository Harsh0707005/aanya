"""Node-level checks for PWA shell v32 fixes: date pill scroll behavior
(show while scrolling, fade on stop) and attachment modal stacking
(portal to body, above the activity drawer)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "pwa_pill_modal_cases.js"


def _node() -> str:
    exe = shutil.which("node")
    assert exe, "node is required to test the PWA pill/modal fixes"
    return exe


def test_pwa_pill_and_modal():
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
    assert "all pill/modal checks passed" in result.stdout
