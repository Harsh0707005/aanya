"""Screenshot aanya's automation browser and analyze it with a vision model.

Gives the orchestrator eyes on what is ACTUALLY RENDERED in the Playwright-
driven Chrome instance (layout, dialogs, toasts, images, popups) — visual
truth the accessibility snapshot / HTML may miss.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from pathlib import Path

from .. import mcp_client
from ..vision import analyze
from . import browser_mcp
from .base import Tool
from .registry import register

_DEFAULT_QUESTION = (
    "Describe in detail what is currently rendered on this web page — the layout, "
    "all visible text, buttons, form fields, dialogs, images, and anything visually "
    "notable that may not be in the HTML."
)

_FALLBACK_CONTEXT = (
    "Screenshot of the current page in aanya's automation browser."
)

# Paths that look like absolute or home-relative image files in MCP text.
_PATH_IN_TEXT = re.compile(
    r"(?:^|[\s\"'`=])(/[^\s\"'`]+?\.(?:png|jpe?g|webp)|~/[^\s\"'`]+?\.(?:png|jpe?g|webp))",
    re.IGNORECASE,
)
# Playwright MCP often prints a cwd-relative path in markdown links, e.g.
# "[Screenshot of viewport](../../../.aanya/browser/foo.png)".
_REL_PATH_IN_TEXT = re.compile(
    r"(?:^|[\s\"'`=(])((?:\.\.?/)[^\s\"'`)]+?\.(?:png|jpe?g|webp))",
    re.IGNORECASE,
)


def _resolve_question(question: str = "") -> str:
    q = (question or "").strip()
    return q if q else _DEFAULT_QUESTION


def screenshot_name() -> str:
    """Bare, unique screenshot file name (no directory)."""
    return f"browser_vision_{int(time.time())}.png"


def _screenshot_filename() -> str:
    # Absolute path — Playwright MCP 0.0.79 writes relative filenames relative to
    # the MCP process cwd, not --output-dir. Absolute paths land where we ask.
    return str(browser_mcp._OUTPUT_DIR / screenshot_name())


# Remote (brain on the server, browser on the user's Mac): the server's
# ~/.aanya/browser is the WRONG machine's home, so an absolute server path
# cannot be sent. The Mac's Playwright MCP runs with cwd=$HOME and
# --output-dir ~/.aanya/browser, so this cwd-relative path lands the file in
# the Mac's ~/.aanya/browser — the only directory `browser_read_file` may read.
REMOTE_SCREENSHOT_DIR = ".aanya/browser"


def remote_screenshot_filename() -> str:
    return f"{REMOTE_SCREENSHOT_DIR}/{screenshot_name()}"


def _screenshot_args(filename: str, full_page: bool = False) -> dict:
    args: dict = {"filename": filename, "scale": "css"}
    if full_page:
        args["fullPage"] = True
    return args


def _paths_from_text(text: str) -> list[Path]:
    """Absolute/~ matches first, then cwd-resolved relative matches from MCP text."""
    found: list[Path] = []
    seen: set[str] = set()
    for match in _PATH_IN_TEXT.finditer(text or ""):
        p = Path(match.group(1)).expanduser()
        key = str(p)
        if key not in seen:
            seen.add(key)
            found.append(p)
    for match in _REL_PATH_IN_TEXT.finditer(text or ""):
        raw = match.group(1)
        if os.path.isabs(raw) or raw.startswith("~"):
            continue
        p = Path(raw).resolve()
        key = str(p)
        if key not in seen:
            seen.add(key)
            found.append(p)
    return found


def _find_screenshot(
    filename: str,
    outcome: mcp_client.CallOutcome,
) -> Path | None:
    """Locate the PNG Playwright wrote — primary path first, then outcome.files / text."""
    primary = browser_mcp._OUTPUT_DIR / filename
    if primary.is_file():
        return primary

    checked: list[Path] = [primary]
    for f in outcome.files or []:
        p = Path(f).expanduser()
        checked.append(p)
        if p.is_file():
            return p

    for p in _paths_from_text(outcome.text or ""):
        if p not in checked:
            checked.append(p)
        if p.is_file():
            return p

    return None


def _checked_paths_message(filename: str, outcome: mcp_client.CallOutcome) -> str:
    paths = [str(browser_mcp._OUTPUT_DIR / filename)]
    for f in outcome.files or []:
        paths.append(str(Path(f).expanduser()))
    for p in _paths_from_text(outcome.text or ""):
        paths.append(str(p))
    # Dedup while preserving order
    seen: set[str] = set()
    unique = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return (
        "error: screenshot file missing after browser_take_screenshot; "
        f"checked: {', '.join(unique)}"
    )


def _parse_page_meta(text: str) -> tuple[str | None, str | None]:
    """Best-effort extract url/title from browser_evaluate output."""
    raw = (text or "").strip()
    if not raw:
        return None, None
    # Prefer a JSON object substring if the MCP wraps the result in prose.
    start = raw.find("{")
    end = raw.rfind("}")
    candidates = []
    if start != -1 and end != -1 and end > start:
        candidates.append(raw[start : end + 1])
    candidates.append(raw)
    for cand in candidates:
        try:
            data = json.loads(cand)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(data, dict):
            url = data.get("url") or data.get("href")
            title = data.get("title")
            return (
                str(url).strip() if url else None,
                str(title).strip() if title else None,
            )
    return None, None


# Read-only and tiny: the one expression both the local and the remote path
# run to learn which page the screenshot is of.
PAGE_CONTEXT_ARGS = {"function": "() => ({url: location.href, title: document.title})"}


def context_from_evaluate(text: str, is_error: bool = False) -> str:
    """The vision context string for the result of PAGE_CONTEXT_ARGS."""
    if is_error:
        return _FALLBACK_CONTEXT
    url, title = _parse_page_meta(text or "")
    if not url and not title:
        return _FALLBACK_CONTEXT
    parts = ["Screenshot of aanya's automation browser."]
    if url:
        parts.append(f"Page URL: {url}")
    if title:
        parts.append(f"Page title: {title}")
    return " ".join(parts)


def _page_context() -> str:
    """Best-effort URL + title of the active automation-browser page."""
    try:
        outcome = browser_mcp._server().call("browser_evaluate", PAGE_CONTEXT_ARGS)
    except mcp_client.MCPServerError:
        return _FALLBACK_CONTEXT
    return context_from_evaluate(outcome.text or "", outcome.is_error)


def vision_answer(image_b64: str, question: str, context: str) -> str:
    """Prompt/answer assembly shared by the local handler and the device
    executor: resolve the question default, ask the vision model, tidy."""
    answer = analyze(image_b64, _resolve_question(question), context)
    return (answer or "").strip()


def _unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _browser_vision(question: str = "", full_page: bool = False) -> str:
    problem = browser_mcp.ensure_browser_reachable()
    if problem:
        return problem

    browser_mcp._OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    filename = _screenshot_filename()
    args = _screenshot_args(filename, full_page=bool(full_page))
    try:
        outcome = browser_mcp._server().call("browser_take_screenshot", args)
    except mcp_client.MCPServerError as exc:
        return f"error: browser automation unavailable: {exc}"
    if outcome.is_error:
        return outcome.text or "error: browser_take_screenshot failed"

    path = _find_screenshot(filename, outcome)
    if path is None:
        return _checked_paths_message(filename, outcome)

    try:
        image_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError as exc:
        _unlink(path)
        return f"error: could not read screenshot file {path}: {exc}"

    context = _page_context()
    try:
        return vision_answer(image_b64, question, context)
    finally:
        _unlink(path)


register(
    Tool(
        name="browser_vision",
        description=(
            "Give aanya eyes on the automation browser: capture a screenshot of whatever "
            "page/tab is currently active in aanya's own automation Chrome (the same one the "
            "browser_* tools drive) and send it to a vision-capable model, returning a "
            "plain-language analysis of what is ACTUALLY RENDERED on screen — visual state "
            "that may not be visible in the HTML or accessibility snapshot (rendered layout, "
            "colors/icons, dialogs, error toasts, images, popups, fonts, broken rendering, "
            "visual polish issues). Use whenever the user asks what something in the browser "
            "looks like, when the accessibility tree is missing visual truth, or to "
            "double-check what a page truly shows before/after an action. Returns the vision "
            "model's text answer only. If the automation browser isn't running, returns a "
            "clear error telling the caller to start/connect it (browser_connect)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": (
                        "Natural-language prompt for the vision model (e.g. 'describe exactly "
                        "what this UI shows including all visible buttons and fields', 'where "
                        "should I click to submit this form?', 'what does this error dialog "
                        "say and what should I do?'). When omitted or blank, asks for a detailed "
                        "description of everything currently rendered."
                    ),
                },
                "full_page": {
                    "type": "boolean",
                    "description": (
                        "If true, screenshot the entire scrollable page instead of only the "
                        "visible viewport. Default false. Tall full-page images cost more "
                        "tokens — only set when you need content below the fold."
                    ),
                },
            },
            "required": [],
        },
        handler=_browser_vision,
        parallel_safe=False,
        family="browser",
        # Screenshots the USER'S Mac's automation Chrome. With a remote brain
        # the Mac takes the shot and ships the pixels up; the vision analysis
        # runs here — see device_exec.execute_browser_vision.
        runs_on="device",
        bridgeable=False,
    )
)
