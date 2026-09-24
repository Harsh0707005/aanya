"""Mac-side entry point for the device link's ``local_tool`` wire tool.

The desktop app spawns::

    python -m orchestrator.local_tool_exec

writes ONE JSON object to its STDIN::

    {"name": "<tool>", "arguments": {...}}

and reads ONE JSON object from STDOUT::

    {"text": "<the tool's result string>"}      # success
    {"error": "<why>"}                          # failure — exit code is still 0

(The device treats a non-zero exit or unparsable stdout as a failure of its
own, so every failure THIS module can describe is reported in-band as
``{"error": ...}`` with exit code 0.)

What it is for: running a Mac-purposed aanya tool (today desktop_control — the
macOS Accessibility / mouse / keyboard driver) with the Mac's own Python, on
the Mac, so the aanya brain running on aanya-server can drive it.

What it must never become: a way to run an arbitrary server tool on the user's
Mac. The tool is looked up in the tools registry and REFUSED unless it
declares ``runs_on="device"`` (or is desktop_control) — the same declaration
that already means "this tool's purpose is the user's own machine".

Loads ONLY the named tool's module. ``orchestrator.tools``' package
``__init__`` normally imports every tool, so a lightweight stand-in for the
package is installed first (only when the real one is not already loaded) —
otherwise "run one tool" would drag in ~80 tool modules, their optional
dependencies and their import-time side effects. Never imports server.py.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import re
import sys
import types
from pathlib import Path

_TOOLS_PKG = "orchestrator.tools"
_TOOLS_DIR = Path(__file__).resolve().parent / "tools"
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# Infrastructure modules in the tools package — never tools.
_NOT_TOOLS = {"base", "registry", "instagram_harvest_runner"}
# Tools allowed even if (somehow) not declared runs_on="device".
_ALWAYS_ALLOWED = {"desktop_control"}


def _install_lightweight_package() -> None:
    """Make ``import orchestrator.tools.<x>`` NOT run the package __init__
    (which auto-loads every tool). No-op if the real package is loaded."""
    if _TOOLS_PKG in sys.modules:
        return
    importlib.import_module("orchestrator")
    pkg = types.ModuleType(_TOOLS_PKG)
    pkg.__path__ = [str(_TOOLS_DIR)]  # type: ignore[attr-defined]
    pkg.__package__ = _TOOLS_PKG
    sys.modules[_TOOLS_PKG] = pkg


def run_request(request: object) -> dict:
    """Execute one ``{"name", "arguments"}`` request; always returns a
    ``{"text": ...}`` or ``{"error": ...}`` dict and never raises."""
    try:
        return _run_request(request)
    except Exception as exc:  # noqa: BLE001 — in-band failure is the contract
        return {"error": f"local_tool failed: {exc}"}


def _run_request(request: object) -> dict:
    if not isinstance(request, dict):
        return {"error": "request must be a JSON object {name, arguments}"}
    name = request.get("name")
    arguments = request.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(name, str) or not _NAME_RE.match(name) or name in _NOT_TOOLS:
        return {"error": f"invalid tool name: {name!r}"}
    if not isinstance(arguments, dict):
        return {"error": "'arguments' must be an object"}
    if not (_TOOLS_DIR / f"{name}.py").is_file():
        return {"error": f"unknown tool '{name}'"}

    # Whatever the tool's import / handler prints must not corrupt the one JSON
    # object the device reads from stdout.
    with contextlib.redirect_stdout(sys.stderr):
        _install_lightweight_package()
        importlib.import_module(f"{_TOOLS_PKG}.{name}")
        registry = importlib.import_module(f"{_TOOLS_PKG}.registry")
        tool = registry._REGISTRY.get(name)
        if tool is None:
            return {"error": f"tool '{name}' did not register (is it available on this platform?)"}

        runs_on = (getattr(tool, "runs_on", None) or "server").strip().lower()
        if runs_on != "device" and name not in _ALWAYS_ALLOWED:
            return {
                "error": (
                    f"refused: '{name}' is not a device tool (runs_on={runs_on!r}); "
                    "this entry point only runs tools whose purpose is the user's own machine."
                )
            }

        problem = registry._validate_arguments(name, tool, arguments)
        if problem is not None:
            return {"error": problem}
        result = tool.handler(**arguments)
    return {"text": "" if result is None else str(result)}


def main() -> int:
    try:
        raw = sys.stdin.read()
        request = json.loads(raw)
    except (ValueError, OSError) as exc:
        response = {"error": f"could not read a JSON request from stdin: {exc}"}
    else:
        response = run_request(request)
    sys.stdout.write(json.dumps(response))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
