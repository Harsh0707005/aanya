"""Node-level checks for PWA attachment reload persistence (stable URLs)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "pwa_file_url_cases.js"


def _node() -> str:
    exe = shutil.which("node")
    assert exe, "node is required to test PWA attachment reload URLs"
    return exe


def test_pwa_attachment_reload_urls():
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
    assert "all attachment reload-url checks passed" in result.stdout
