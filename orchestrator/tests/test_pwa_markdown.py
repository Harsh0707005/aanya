"""Node-level checks for the React PWA markdown-lite renderer."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "pwa_markdown_cases.js"
MARKDOWN_JS = ROOT / "web" / "lib-cjs" / "markdown.js"


def _node() -> str:
    exe = shutil.which("node")
    assert exe, "node is required to test the PWA markdown renderer"
    return exe


def test_pwa_markdown_commonjs_syntax():
    result = subprocess.run(
        [_node(), "--check", str(MARKDOWN_JS)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_pwa_markdown_renderer_tables_mermaid_and_hydrate():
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
    assert "all markdown cases passed" in result.stdout
