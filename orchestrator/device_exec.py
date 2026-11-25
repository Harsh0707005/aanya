"""Per-tool "run it on the Mac, finish it on the brain" executors.

When aanya's brain runs on aanya-server (Linux), the Mac-purposed tools — the
screen, image files on the user's disk, the automation browser, desktop
control — cannot run there. ``device_routing.execute_on_device`` hands each of
them to one function here. Each does the same two-part job:

  1. HANDS (the user's Mac, over the app-native device link): capture / read /
     browse. Only BYTES and DATA travel up — a PNG, a network-log text, a
     cookie dict, an HTTP status+body.
  2. BRAIN (this process): everything that needs the LLM or aanya's own logic
     — the vision analysis, parsing/ranking, response classification, site
     memory, truncation.

Every executor REUSES the real tool logic by importing the tool modules (their
prompts, cropping notes, parsers, classifiers). Nothing is re-implemented
here, so a call made through the device link and the same call made on a local
Mac produce the same text for the model.

Contract for every executor: ``(device, arguments) -> str``. A failed wire call
({"ok": false, "error": ...}) becomes an "error: ..." string, and NOTHING here
ever raises out of a tool call (see ``_never_raise``). Nothing here ever falls
back to running the Mac-purposed work on the server.

Wire tools the Mac implements (see docs/device_link.md):
  screen_capture, view_image, image_locate, browser_read_file  -> IMAGE payload
  browser_mcp, browser_ensure, local_tool                      -> TEXT payload
  browser_cookies                                              -> COOKIE payload
  http_request                                                 -> HTTP payload
"""

from __future__ import annotations

import base64
import binascii
import json
import functools
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from .device_routing import wire_call

# Neutral vision context when the Mac did not send one. Deliberately NOT
# vision.on_screen_context(): that shells out to osascript to ask "what is
# frontmost?" — on the server that would describe the WRONG machine.
_NEUTRAL_SCREEN_CONTEXT = "Screenshot of the user's Mac screen."

_NEUTRAL_FILE_CONTEXT = "An image file from the user's Mac."

_BROWSER_MCP_TIMEOUT_S = 120.0
_ENSURE_TIMEOUT_S = 150.0
# How long a successful browser_ensure is trusted before asking the Mac again.
# The local path probes localhost CDP on every call (free); over the link each
# probe is a round trip, so a short cache keeps the browser tools snappy while
# still relaunching a Chrome the user closed within about a minute.
_ENSURE_TTL_S = 45.0

_ensured: dict[tuple[str, str], float] = {}
_ensured_lock = threading.Lock()


# --------------------------------------------------------------------- plumbing


def _never_raise(fn):
    """An executor must return a string, whatever goes wrong inside it."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — the contract IS "never raise"
            return f"error: {fn.__name__.removeprefix('execute_')} failed on the device path: {exc}"

    return wrapper


def _err_text(err) -> str:
    text = str(err or "device link call failed").strip() or "device link call failed"
    low = text.lower()
    if low.startswith(("error:", "cancelled:")):
        return text
    return f"error: {text}"


def _call(device, wire_tool: str, wire_args: dict, timeout_s: float = 60.0):
    """One wire call. Returns ``(payload, None)`` or ``(None, "error: ...")``."""
    from . import device_link

    try:
        result = device_link.hub.call(
            device.user_id,
            device.device_id,
            wire_tool,
            wire_args,
            timeout_s=timeout_s,
        )
    except Exception as exc:  # noqa: BLE001 — hub.call is documented not to raise
        return None, f"error: device call failed: {exc}"
    if not isinstance(result, dict):
        return None, f"error: device returned an unexpected result: {result!r}"
    if not result.get("ok"):
        return None, _err_text(result.get("error"))
    payload = result.get("payload")
    if not isinstance(payload, dict):
        return None, f"error: device returned unexpected payload: {payload!r}"
    return payload, None


def _call_tool(device, tool_name: str, args: dict, timeout_s: float = 60.0):
    """Wire call for a brain tool name, through the one mapping table."""
    wire_tool, wire_args = wire_call(tool_name, args)
    return _call(device, wire_tool, wire_args, timeout_s)


def _images(payload: dict) -> list[dict]:
    return [
        i for i in (payload.get("images") or [])
        if isinstance(i, dict) and isinstance(i.get("data"), str) and i["data"]
    ]


def _meta(payload: dict) -> dict:
    m = payload.get("meta")
    return m if isinstance(m, dict) else {}


def _no_image(payload: dict, what: str) -> str:
    """The device answered but sent no pixels — surface its own text if it has
    one, otherwise say plainly that nothing came back."""
    text = str(payload.get("text") or "").strip()
    if not text:
        return f"error: the device returned no image for {what}."
    if payload.get("is_error") and not text.lower().startswith("error"):
        return f"error: {text}"
    return text


def _mcp_text(payload: dict) -> tuple[str, bool]:
    return str(payload.get("text") or ""), bool(payload.get("is_error"))


def _clip(text: str, n: int = 300) -> str:
    return text if len(text) <= n else text[:n] + "…"


# ------------------------------------------------------------------ screen / image


@_never_raise
def execute_screen_capture(device, args: dict) -> str:
    """Mac captures its screen; the brain looks at it."""
    from . import vision
    from .tools import screen_capture

    args = dict(args or {})
    question = args.get("question") or ""
    region = screen_capture.effective_region(question, args.get("region") or "full")
    wire_args: dict = {"region": region}
    if question:
        wire_args["question"] = question
    # A drag-to-select crosshair waits on a human; a full capture is instant.
    payload, err = _call_tool(device, "screen_capture", wire_args, 180.0 if region != "full" else 60.0)
    if err:
        return err
    images = _images(payload)
    if not images:
        return _no_image(payload, "screen_capture")
    context = str(_meta(payload).get("context") or "").strip() or _NEUTRAL_SCREEN_CONTEXT
    return vision.analyze(images[0]["data"], question, context)


_FRAME_LABEL = re.compile(r"frame at ([0-9]+(?:\.[0-9]+)?)s", re.IGNORECASE)
_NOT_EXTRACTED = re.compile(r"frame at ([0-9]+(?:\.[0-9]+)?)s:\s*(.+)", re.IGNORECASE)
_VIDEO_NAME = re.compile(r"video file (.+?) \(")


@_never_raise
def execute_view_image(device, args: dict) -> str:
    """Mac reads/crops the file or extracts the frames; the brain looks."""
    from .tools import view_image

    args = dict(args or {})
    wire_args: dict = {"path": args.get("path")}
    for key in ("at_seconds", "region"):
        if args.get(key) is not None:
            wire_args[key] = args[key]
    payload, err = _call_tool(device, "view_image", wire_args, 180.0)
    if err:
        if "no such file" in err.lower() or "not found" in err.lower():
            name = getattr(device, "name", "") or "the person's computer"
            err += (f" (looked on {name}. A file made in the server workspace is given by its "
                    "path there, such as out/page.png; workspace_shell `ls` shows what exists)")
        return err
    images = _images(payload)
    if not images:
        return _no_image(payload, "view_image")

    question = view_image.resolve_question(args.get("question") or "")
    meta = _meta(payload)
    context = str(meta.get("context") or "").strip()
    text = str(payload.get("text") or "").strip()
    labels = [str(i.get("label") or "") for i in images]
    is_video = args.get("at_seconds") is not None or any(_FRAME_LABEL.search(l) for l in labels)

    if not is_video:
        img = images[0]
        # Never pass None: vision.analyze would then ask THIS machine what is
        # frontmost, which is the wrong machine.
        answer = view_image._analyze_with_fallback(
            img["data"], question, context=context or _NEUTRAL_FILE_CONTEXT
        )
        # A crop (or the Mac's own "could not crop" note) is announced up front,
        # exactly as the local handler does.
        if args.get("region") is not None and text:
            return view_image.crop_prefix(text) + answer
        return answer

    name_match = _VIDEO_NAME.search(context)
    parts: list[str] = []
    for index, img in enumerate(images):
        label = str(img.get("label") or "")
        m = _FRAME_LABEL.search(label)
        t = float(m.group(1)) if m else float(index)
        name = (
            name_match.group(1)
            if name_match
            else os.path.basename(str(img.get("path") or "")) or "the video"
        )
        parts.append(
            view_image.frame_prefix(t)
            + view_image._analyze_with_fallback(
                img["data"], question, context=view_image.frame_context(t, name)
            )
        )
    # Frames the Mac could not extract are reported per frame, like the local
    # handler's per-frame error lines.
    if "Not extracted:" in text:
        for note in text.split("Not extracted:", 1)[1].rstrip(". ").split("; "):
            m = _NOT_EXTRACTED.match(note.strip())
            if m:
                parts.append(view_image.frame_error(float(m.group(1)), m.group(2).strip().rstrip(".")))
    return view_image.join_answers(parts)


@_never_raise
def execute_image_locate(device, args: dict) -> str:
    """Mac ships the full-resolution pixels; the coarse-to-fine locate runs
    HERE on a temp copy (its crops are saved under ~/.aanya/locate on the
    server, which is where the analysis happened)."""
    from .tools import image_locate

    args = dict(args or {})
    target = args.get("target") or ""
    if not target.strip():
        return "error: target is required (what to look for, e.g. 'a white van with a Union Jack on the bonnet')"
    # A Street View pano is fetched over the network and needs no Mac at all.
    if args.get("pano_id"):
        return image_locate._image_locate(
            target,
            path=None,
            pano_id=args.get("pano_id"),
            zoom=int(args.get("zoom") or 4),
            question=args.get("question"),
            max_rounds=int(args.get("max_rounds") or 2),
        )
    path = args.get("path")
    if not path:
        return "error: give either path (image/video file) or pano_id (Street View panorama)"

    at = args.get("at_seconds")
    if at is not None:
        # image_locate on the Mac takes stills only; a video frame comes from
        # view_image (which extracts it there) and is located here.
        t = float(at[0] if isinstance(at, (list, tuple)) else at)
        payload, err = _call_tool(device, "view_image", {"path": path, "at_seconds": [t]}, 180.0)
        origin = f"frame at {t:.2f}s of {path}"
    else:
        payload, err = _call_tool(device, "image_locate", {"path": path}, 120.0)
        origin = f"file {os.path.basename(str(path))}"
    if err:
        return err
    images = _images(payload)
    if not images:
        return _no_image(payload, "image_locate")
    img = images[0]
    try:
        raw = base64.b64decode(img["data"], validate=False)
    except (binascii.Error, ValueError):
        return "error: the device returned an unreadable image."
    suffix = ".jpg" if "jpeg" in str(img.get("mime") or "").lower() else ".png"
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        tmp.write(raw)
        tmp.close()
        max_rounds = int(args.get("max_rounds") or 2)
        return image_locate.locate_file(
            target, Path(tmp.name), origin=origin,
            question=args.get("question"), max_rounds=max_rounds,
        )
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


# ------------------------------------------------------------------ desktop control


@_never_raise
def execute_desktop_control(device, args: dict) -> str:
    """The device runs the desktop action itself and returns text.

    macOS: Accessibility work in the Mac's own Python; the payload is just
    ``{text}``. Windows: the desktop helper has no vision model, so a look_at_*
    action returns the SCREENSHOT (``images``) and click_where_vision_says
    returns a ``vision_request`` — the brain finishes those here, the same way
    screen_capture already works: vision analysis on the pixels, and for a
    click, vision's normalized point → pixel coordinates → one more device
    call (click_at). A payload without those keys is passed through unchanged,
    so the Mac path is byte-identical."""
    args = dict(args or {})
    payload, err = _call_tool(device, "desktop_control", args, 120.0)
    if err:
        return err
    if _images(payload):
        return _finish_desktop_vision(device, args, payload)
    text = payload.get("text")
    if text is None:
        return f"error: device payload missing 'text': {payload!r}"
    return str(text)


def _finish_desktop_vision(device, args: dict, payload: dict) -> str:
    """Brain-side half of a Windows look_at_* / click_where_vision_says."""
    from . import vision
    from .tools import desktop_control as dc

    img = _images(payload)[0]
    meta = _meta(payload)
    req = payload.get("vision_request") if isinstance(payload.get("vision_request"), dict) else None
    context = str(meta.get("context") or "").strip() or _NEUTRAL_SCREEN_CONTEXT
    note = str(meta.get("note") or "").strip()

    if req is None or req.get("kind") != "click":
        # look_at_screen / look_at_window / look_at_region: describe the pixels.
        question = str(args.get("question") or meta.get("question") or "").strip()
        answer = vision.analyze(img["data"], question, context)
        return f"{note}{answer}" if note and not str(answer).startswith("error") else answer

    # click_where_vision_says: locate on the screenshot, then click there.
    description = str(req.get("description") or args.get("description") or "").strip()
    if not description:
        return "error: description is required for click_where_vision_says."
    prompt = dc._VISION_CLICK_PROMPT.format(description=description).replace("the user's Mac screen", "the user's screen")
    answer = vision.analyze(img["data"], prompt, context)
    if (answer or "").startswith("error:"):
        return answer
    data = dc._extract_json(answer)
    if data is None:
        return f"error: vision did not return coordinates for {description!r}; it said: {_clip(answer)}"
    if "error" in data and ("x" not in data or "y" not in data):
        return f"error: vision could not locate {description!r}: {data.get('error')}. Nothing was clicked."
    try:
        fx, fy = float(data["x"]), float(data["y"])
    except (KeyError, TypeError, ValueError):
        return f"error: vision returned unusable coordinates for {description!r}: {_clip(answer)}. Nothing was clicked."
    if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
        return f"error: vision returned non-normalized coordinates ({fx}, {fy}) — expected 0..1 fractions. Nothing was clicked."
    # The screenshot covers `captured` (or the whole virtual screen); map the
    # fraction back onto those physical pixels — origin top-left, DPI-aware.
    area = meta.get("captured") or meta.get("screen") or {}
    try:
        bx, by = float(area.get("x", 0)), float(area.get("y", 0))
        bw, bh = float(area.get("width") or img.get("width") or 0), float(area.get("height") or img.get("height") or 0)
    except (TypeError, ValueError):
        bx, by, bw, bh = 0.0, 0.0, float(img.get("width") or 0), float(img.get("height") or 0)
    if bw <= 0 or bh <= 0:
        return "error: the device did not report the screen size, so the click position cannot be computed."
    px, py = dc._fraction_to_points(fx, fy, (bx, by, bw, bh))
    px, py = int(round(px)), int(round(py))
    vision_note = str(data.get("note") or "")
    if req.get("dry_run"):
        return f"dry run: would click at ({px}, {py}) for {description!r} (vision: {vision_note or 'located'}); nothing was done."
    click_args = {"action": "click_at", "x": px, "y": py, "button": req.get("button") or "left", "clicks": int(req.get("clicks") or 1)}
    payload2, err2 = _call_tool(device, "desktop_control", click_args, 60.0)
    if err2:
        return err2
    if payload2.get("is_error"):
        return str(payload2.get("text") or "error: the click failed on the device.")
    return json.dumps(
        {"ok": True, "clicked_at": [px, py], "normalized": [fx, fy], "target": description, "vision_note": vision_note},
        ensure_ascii=False,
    )


# ------------------------------------------------------------------ browser


def _clear_ensured(device) -> None:
    with _ensured_lock:
        _ensured.pop((str(device.user_id), str(device.device_id)), None)


def _ensure_browser(device) -> str | None:
    """None once the Mac's automation Chrome + MCP bridge are up; otherwise a
    loud "error: ..." — the local path's ``ensure_browser_reachable`` over the
    link. A recent success is trusted for a short while (see _ENSURE_TTL_S)."""
    key = (str(device.user_id), str(device.device_id))
    with _ensured_lock:
        last = _ensured.get(key)
    if last is not None and time.monotonic() - last < _ENSURE_TTL_S:
        return None
    payload, err = _call(device, "browser_ensure", {}, _ENSURE_TIMEOUT_S)
    if err:
        return err
    text, is_error = _mcp_text(payload)
    if is_error or text.lower().startswith("error"):
        return text if text.lower().startswith("error") else f"error: {text}"
    with _ensured_lock:
        _ensured[key] = time.monotonic()
    return None


def _browser_timeout(args: dict) -> float:
    base = _BROWSER_MCP_TIMEOUT_S
    try:
        # browser_wait_for(time=N) legitimately blocks for N seconds.
        return max(base, float(args.get("time") or 0) + 30.0)
    except (TypeError, ValueError):
        return base


def _browser_call(device, tool_name: str, args: dict, timeout_s: float | None = None):
    """One Playwright-MCP tool run on the Mac (browser ensured first).
    Returns ``(text, is_error, None)`` or ``(None, False, "error: ...")``."""
    problem = _ensure_browser(device)
    if problem:
        return None, False, problem
    payload, err = _call_tool(device, tool_name, args, timeout_s or _browser_timeout(args))
    if err:
        # The bridge/browser may have died — make the next call re-ensure it.
        _clear_ensured(device)
        return None, False, err
    text, is_error = _mcp_text(payload)
    return text, is_error, None


@_never_raise
def execute_browser_mcp_tool(device, tool_name: str, args: dict) -> str:
    """One Playwright-MCP tool against the Mac's Chrome, then the SAME
    post-processing the local handler applies (site memory, 30k truncation)."""
    from .tools import browser_mcp

    args = dict(args or {})
    text, is_error, err = _browser_call(device, tool_name, args)
    if err:
        return err
    return browser_mcp.decorate_result(tool_name, args, text, is_error)


@_never_raise
def execute_browser_connect(device, args: dict) -> str:
    args = dict(args or {})
    payload, err = _call_tool(device, "browser_connect", args, _ENSURE_TIMEOUT_S)
    if err:
        _clear_ensured(device)
        return err
    text, _is_error = _mcp_text(payload)
    if not text.lower().startswith("error"):
        with _ensured_lock:
            _ensured[(str(device.user_id), str(device.device_id))] = time.monotonic()
    return text or "(no output)"


def _screenshot_read_candidates(name: str, text: str) -> list[str]:
    """File names (relative to the Mac's ~/.aanya/browser, the only place
    ``browser_read_file`` may read) worth trying for a screenshot, most likely
    first. Playwright reports where it wrote the file in its result text — as
    an absolute path or a cwd-relative markdown link — so take everything after
    ``.aanya/browser/`` (or the basename), then fall back to the name we asked
    for."""
    from .tools import browser_vision

    raws = [m.group(1) for m in browser_vision._PATH_IN_TEXT.finditer(text or "")]
    raws += [m.group(1) for m in browser_vision._REL_PATH_IN_TEXT.finditer(text or "")]
    out: list[str] = []
    for raw in raws:
        marker = ".aanya/browser/"
        cand = raw.split(marker, 1)[1] if marker in raw else os.path.basename(raw)
        if cand and cand not in out:
            out.append(cand)
    if name not in out:
        out.append(name)
    return out


def _delete_remote_screenshot(device, name: str) -> None:
    """Best-effort: the local path unlinks its temp screenshot, so remove the
    one we asked the Mac to write. Only the file WE named (digits only), only
    when the Mac advertises a shell — otherwise it is left for the user."""
    if "run_shell" not in tuple(getattr(device, "capabilities", ()) or ()):
        return
    if not re.fullmatch(r"browser_vision_\d+\.png", name):
        return
    from .tools import browser_vision

    cmd = f'rm -f -- "$HOME/{browser_vision.REMOTE_SCREENSHOT_DIR}/{name}"'
    try:
        _call(device, "run_shell", {"command": cmd, "timeout": 15}, 20.0)
    except Exception:  # noqa: BLE001
        pass


@_never_raise
def execute_browser_vision(device, args: dict) -> str:
    """Mac screenshots its automation Chrome and ships the file up; the brain
    looks at it."""
    from .tools import browser_vision

    args = dict(args or {})
    name = browser_vision.screenshot_name()
    shot_args = browser_vision._screenshot_args(
        f"{browser_vision.REMOTE_SCREENSHOT_DIR}/{name}",
        full_page=bool(args.get("full_page")),
    )
    text, is_error, err = _browser_call(device, "browser_take_screenshot", shot_args)
    if err:
        return err
    if is_error:
        return text or "error: browser_take_screenshot failed"

    try:
        image = None
        tried: list[str] = []
        for candidate in _screenshot_read_candidates(name, text):
            tried.append(candidate)
            payload, read_err = _call(device, "browser_read_file", {"filename": candidate}, 60.0)
            if read_err:
                continue
            found = _images(payload)
            if found:
                image = found[0]
                break
        if image is None:
            return (
                "error: screenshot file missing after browser_take_screenshot; "
                f"tried under the Mac's ~/.aanya/browser: {', '.join(tried)}"
            )

        # One tiny read-only evaluate for the page URL/title, exactly what the
        # local path asks; any failure just degrades to the generic context.
        ctx_text, ctx_is_error, ctx_err = _browser_call(
            device, "browser_evaluate", dict(browser_vision.PAGE_CONTEXT_ARGS), 30.0
        )
        if ctx_err:
            context = browser_vision._FALLBACK_CONTEXT
        else:
            context = browser_vision.context_from_evaluate(ctx_text or "", ctx_is_error)
        return browser_vision.vision_answer(image["data"], args.get("question") or "", context)
    finally:
        _delete_remote_screenshot(device, name)


@_never_raise
def execute_web_api_probe(device, args: dict) -> str:
    """The browser's network log is read on the Mac; ranking, masking and
    formatting happen here on the exact same pure functions."""
    from .tools import web_api_probe

    args = dict(args or {})

    def fetch(name: str, call_args: dict) -> tuple[str, bool]:
        text, is_error, err = _browser_call(device, name, call_args)
        if err:
            return err, True
        return text or "", is_error

    top = args.get("top")
    return web_api_probe.probe(
        fetch,
        filter=args.get("filter") or "",
        index=args.get("index"),
        top=int(top) if top is not None else 8,
    )


@_never_raise
def execute_web_api_call(device, args: dict) -> str:
    """Replay a captured API with the user's live session — the request is made
    FROM THE MAC (never replaying their session from the server's IP). Cookie
    VALUES pass through this function to build the request but are never
    returned or echoed; only their count is mentioned."""
    from . import site_memory
    from .tools import web_api_call as wac

    args = dict(args or {})
    u, m, bad = wac.validate_request(args.get("url") or "", args.get("method") or "GET")
    if bad:
        return bad
    host = args.get("host") or ""
    target_host = site_memory.host_of(host) if host else site_memory.host_of(u)

    payload, err = _call(device, "browser_cookies", {"host": target_host}, 30.0)
    if err:
        return err
    raw = payload.get("cookies")
    cookies = (
        {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    )
    if not cookies and not args.get("allow_no_session"):
        return wac.no_session_error(target_host)

    req_headers = wac.build_request_headers(
        cookies, args.get("csrf_from_cookie") or "", args.get("headers") or None
    )
    data = wac.request_body(args.get("body") or "", m)
    payload, err = _call(
        device,
        "http_request",
        {
            "method": m,
            "url": u,
            "headers": req_headers,
            "body": data.decode("utf-8") if data else "",
            "timeout": wac._TIMEOUT,
        },
        float(wac._TIMEOUT) + 10.0,
    )
    if err:
        low = err.lower()
        if "timed out" in low or "timeout" in low:
            return wac.timeout_error(target_host)
        return f"error: request failed: {_clip(err.removeprefix('error:').strip())}"
    try:
        status = int(payload.get("status"))
    except (TypeError, ValueError):
        return f"error: device returned an HTTP result without a status: {_clip(repr(payload))}"
    headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
    return wac.classify_response(
        m, u, target_host, status, headers, str(payload.get("body") or ""), len(cookies)
    )


# ---------------------------------------------------------------- file transfer
# fetch_from_device / save_to_device (tools/device_files.py). The device reads
# or writes the file on the person's computer; the bytes travel over the link
# (inline base64 up to INLINE_LIMIT_BYTES, else through the app's own
# authenticated POST /upload) and the brain finishes the call inside the
# user's workspace. The user's own bytes only ever land in THEIR folder.
_FILE_LINK_TIMEOUT_S = 600.0


def _human_size(n: int) -> str:
    n = int(n or 0)
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


_CHUNK_BYTES = 3 * 1024 * 1024


def _pull_chunks(device, remote_path: str, dest: Path, size: int) -> str | None:
    """Copy a file off an agent machine piece by piece. Returns an error or None."""
    offset = 0
    with open(dest, "wb") as fh:
        while True:
            payload, err = _call(device, "read_chunk",
                                 {"path": remote_path, "offset": offset, "length": _CHUNK_BYTES}, 120.0)
            if err:
                break
            data = base64.b64decode(str(payload.get("b64") or ""), validate=False)
            fh.write(data)
            offset += len(data)
            if payload.get("eof") or not data:
                return None
            if size and offset > size + _CHUNK_BYTES:
                err = "error: the file kept growing while it was being copied."
                break
    try:
        dest.unlink()
    except OSError:
        pass
    return err


def _push_chunks(device, src: Path, filename: str, destination: str) -> tuple[str, str | None]:
    """Write a workspace file onto an agent machine piece by piece."""
    payload, err = _call(device, "save_begin", {"filename": filename, "destination": destination}, 60.0)
    if err:
        return "", err
    target = str(payload.get("path") or "")
    with open(src, "rb") as fh:
        while True:
            data = fh.read(_CHUNK_BYTES)
            if not data:
                break
            _, err = _call(device, "write_chunk",
                           {"path": target, "b64": base64.b64encode(data).decode()}, 120.0)
            if err:
                return "", err
    payload, err = _call(device, "save_end", {"path": target}, 60.0)
    if err:
        return "", err
    return str(payload.get("saved_path") or target), None


@_never_raise
def execute_fetch_from_device(device, args: dict) -> str:
    from . import attachments, user_workspace
    from .tools import device_files as _df

    path = str((args or {}).get("path") or "").strip()
    if not path:
        return "error: 'path' (the file on the person's computer) is required."
    payload, err = _call(
        device, "fetch_file",
        {"path": path, "inline_limit": _df.INLINE_LIMIT_BYTES, "max_bytes": _df.MAX_FETCH_BYTES},
        _FILE_LINK_TIMEOUT_S,
    )
    if err:
        return err
    name = user_workspace.safe_filename(str(payload.get("name") or Path(path).name))
    folder = user_workspace.subdir("files")
    dest = user_workspace.unique_destination(folder, name)
    b64 = payload.get("b64")
    upload_id = str(payload.get("upload_id") or "").strip()
    try:
        if b64:
            dest.write_bytes(base64.b64decode(b64, validate=False))
        elif upload_id:
            src = attachments.resolve_upload(upload_id)
            if src is None:
                return "error: the device uploaded the file but it could not be found on the server (upload not owned by this user?)."
            os.link(src, dest) if not dest.exists() else None
            if not dest.exists():
                import shutil

                shutil.copyfile(src, dest)
        elif payload.get("chunked"):
            # A machine running aanya's agent has no upload route: a large
            # file comes over the link in pieces.
            err = _pull_chunks(device, str(payload.get("path") or path), dest, int(payload.get("size") or 0))
            if err:
                return err
        else:
            return f"error: the device returned no file data for {path!r}: {_clip(json.dumps(payload))}"
    except (binascii.Error, OSError) as exc:
        return f"error: could not store the fetched file: {exc}"
    size = dest.stat().st_size
    return (
        f"Fetched {name} ({_human_size(size)}) from {getattr(device, 'name', None) or 'the device'} into your working folder: "
        f"{dest}. Work on that copy (coding agents and file tools see it there); the original on "
        "their computer is untouched. When you are done, send_file attaches the result to the chat "
        "and save_to_device writes it back onto their computer."
    )


@_never_raise
def execute_save_to_device(device, args: dict) -> str:
    from . import outbound_files, user_workspace

    path = str((args or {}).get("path") or "").strip()
    if not path:
        return "error: 'path' (a file in your working folder) is required."
    src, err = user_workspace.confine(path)
    if err:
        return err
    if src is None or not src.is_file():
        return f"error: no such file: {path}"
    try:
        meta = outbound_files.save_outbound(str(src))
    except outbound_files.OutboundFileError as exc:
        return f"error: {exc}"
    destination = str((args or {}).get("destination") or "").strip()
    if "write_chunk" in tuple(getattr(device, "capabilities", ()) or ()):
        saved, err = _push_chunks(device, src, meta["filename"], destination)
        if err:
            return err + " (The file is still attached to this chat message.)"
        return (
            f"Saved {meta['filename']} ({_human_size(meta['size'])}) on {getattr(device, 'name', 'the machine')} "
            f"at {saved}, and attached it to this message as well."
        )
    payload, err = _call(
        device, "save_file",
        {"file_id": meta["id"], "filename": meta["filename"], "size": meta["size"], "destination": destination},
        _FILE_LINK_TIMEOUT_S,
    )
    if err:
        return err + " (The file is still attached to this chat message.)"
    saved = str(payload.get("saved_path") or payload.get("text") or "").strip()
    return (
        f"Saved {meta['filename']} ({_human_size(meta['size'])}) onto the person's computer"
        + (f" at {saved}" if saved else "")
        + ", and attached it to this message as well. Tell them where it is in plain words "
        "(e.g. 'in your Downloads folder')."
    )
