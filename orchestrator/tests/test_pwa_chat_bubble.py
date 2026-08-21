"""Node-level checks for PWA chat-bubble attachment + pre/code layout."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "pwa_chat_bubble_cases.js"


def _node() -> str:
    exe = shutil.which("node")
    assert exe, "node is required to test the PWA chat bubble layout"
    return exe


def test_pwa_chat_bubble_attachment_and_pre_layout():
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
    assert "all chat-bubble checks passed" in result.stdout
