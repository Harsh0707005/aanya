"""Node-level checks for the PWA thought-panel console layout fix.

The inline "Working… N steps" thought panel renders tool-call / execution
text in dark console blocks (pre.ts-args-block / pre.ts-output) inside a
2-column grid step (details.thought-step). If those rows rely on implicit
grid auto-placement, an engine can drop them into the 18px icon column and
the console text stacks one character per line (reported on iOS Safari).
These cases model both known `summary`-in-grid placement behaviors and
assert the CSS pins the summary and the detail row to the full width.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "pwa_thought_layout_cases.js"
STYLES_CSS = ROOT / "web" / "src" / "app" / "globals.css"


def _node() -> str:
    exe = shutil.which("node")
    assert exe, "node is required to test the PWA thought layout"
    return exe


def test_pwa_styles_css_has_balanced_braces():
    text = STYLES_CSS.read_text()
    assert text.count("{") == text.count("}"), "unbalanced braces in styles.css"


def test_pwa_thought_console_layout_is_horizontal():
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
    assert "all thought-layout checks passed" in result.stdout
