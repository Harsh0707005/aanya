"""End-to-end CAPTCHA solving: detect -> classify static vs animated ->
solve via the matching class -> verify via the real success token -> bounded
retries -> human-in-the-loop fallback.

Bounded by design: at most `_MAX_ATTEMPTS` solve attempts and an overall
`_WALL_CLOCK_BUDGET` wall-clock seconds per call, because hCaptcha challenges
time out quickly and this must never spin indefinitely. Every result string
leads with one of `solved:` / `failed:` / `needs_human:` so a caller (the
`captcha_solve` tool, an LLM) can react mechanically.

No paid CAPTCHA-solving service is used anywhere in this module — see
docs/captcha.md. Every image analysis call goes through
`orchestrator.vision.analyze()` (base64-encoded PNGs, composited into ONE
image per call since `analyze()` takes exactly one).

Scope: Harsh's own automation browser (tools/browser_mcp.py) and accounts.
"""
from __future__ import annotations

import asyncio
import base64
import io
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from .. import vision
from ..tools import browser_mcp
from . import capture, cdp, detect, imageops, vision_prompts

_DEFAULT_URL_SUBSTR = "hcaptcha"
_MAX_ATTEMPTS = 3
_WALL_CLOCK_BUDGET = 90.0
_GRID_OVERLAY_FACTOR = 2.5
_PREVIEW_BURST_MS = 1200
_PREVIEW_BURST_INTERVAL_MS = 120
_ANIMATED_BURST_MS = 2000
_ANIMATED_BURST_INTERVAL_MS = 90
_MIN_CONFIDENCE = 0.35
# The challenge frame's canvas has been measured live to render ~0.5-2s after
# the checkbox click; 12s leaves generous slack while still bounding a single
# canvas-wait round within the overall wall-clock budget. Was 6s — raised
# because the OLD bug (a stale, pre-render execution context polled forever —
# see `_wait_for_canvas`) made 6s look "not enough" when the real problem was
# never actually about time.
_CANVAS_WAIT_TIMEOUT = 12.0
_CANVAS_WAIT_POLL_INTERVAL = 0.6
# Fast, bounded re-resolution of the challenge frame's CURRENT execution
# context mid-attempt (after a capture call against a previously-resolved id
# fails). Short on purpose — by this point in an attempt the frame has
# already been found once, so this only needs to catch a *recreation*
# (an automatic refresh, a retry), not the initial cold discovery.
_CTX_RETRY_TIMEOUT = 1.5

# How many EXTRA times to retry a selection click if `.button-submit`'s own
# label shows nothing registered (see `interpret_submit_label`) — i.e. total
# click passes per page = 1 initial + `_MAX_CLICK_RETRIES` retries. Verified
# live: a click landing exactly on a grid seam, or one without a believable
# mouse-move lead-in, can silently fail to register with hCaptcha at all
# even though it looks like it landed. Bounded so a genuinely broken page
# can't spin here forever.
_MAX_CLICK_RETRIES = 2

# hCaptcha reuses the SAME challenge frame across pages of one multi-page
# challenge — its submit button reads "Next" between pages, not just
# "Verify"/similar on the final one. Re-clicking the checkbox for every page
# would be wrong (it's still the same challenge session); instead, after a
# submit that doesn't yet produce a token, wait briefly for a fresh
# canvas/prompt in the SAME frame and keep going, bounded to this many pages.
_MAX_PAGES = 3
_PAGE_TRANSITION_TIMEOUT = 8.0

# Registration-verified candidate search for Class 2 (animated) clicks — see
# `_solve_animated`. A live experiment showed a click can land on
# BACKGROUND (never registering) even when CV correctly ranked the right
# track first, if the animation has moved on by the time the click lands.
# Rather than only ever retrying the SAME point, try the next-best-ranked
# track's position too, bounded to this many distinct positions per
# challenge attempt.
_MAX_ANIMATED_CANDIDATES = 4
# Soft internal budget for the whole candidate search within one animated
# attempt (on top of, never instead of, the overall `_WALL_CLOCK_BUDGET`
# check one level up) — bounds worst case (4 candidates x up to 3 click
# attempts each) so one stubborn challenge can't eat the entire solve()
# budget by itself.
_ANIMATED_CANDIDATE_SEARCH_BUDGET = 30.0

_DEBUG_DIR = Path.home() / ".aanya" / "browser" / "captcha_debug"

# `.button-submit`'s own text, verified live to double as a live selection
# counter: "Skip" means literally zero selections have registered yet
# (hCaptcha's normal zero-selections state, NOT itself a failure signal);
# "Next" (between pages of a multi-page challenge) or "Verify" (the final
# page) mean at least one selection HAS registered.
_SUBMIT_NONE_REGISTERED_LABELS = frozenset({"skip"})
_SUBMIT_REGISTERED_LABELS = frozenset({"next", "verify"})


def interpret_submit_label(label: str | None) -> str:
    """Classify the challenge frame's `.button-submit` text into what it
    actually communicates about CLICK REGISTRATION, not just what it does
    when pressed. Returns one of:
      - `"none_registered"` — label is "Skip": nothing has registered as
        selected yet. NEVER click Submit while this is true — that's
        exactly what skips the challenge and burns the attempt.
      - `"registered"` — label is "Next"/"Verify": at least one selection
        has registered; safe to proceed toward submitting.
      - `"unknown"` — empty or unrecognized text (a locale variant, or no
        submit button read at all). Treated as "safe to proceed" by
        callers, same as "registered": refusing to ever submit on
        unrecognized text would get a solve permanently stuck on a label we
        simply haven't catalogued, and the real submit attempt (or the next
        bounded retry) will fail safely on its own if that guess was wrong.
    """
    text = (label or "").strip().lower()
    if not text:
        return "unknown"
    if text in _SUBMIT_NONE_REGISTERED_LABELS:
        return "none_registered"
    if text in _SUBMIT_REGISTERED_LABELS:
        return "registered"
    return "unknown"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64_image(img) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return _b64(buf.getvalue())


def _save_debug(img, tag: str) -> None:
    """Best-effort debug snapshot under ~/.aanya/browser/ — never allowed to
    break the actual solve."""
    try:
        _DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        img.save(_DEBUG_DIR / f"{tag}_{int(time.time() * 1000)}.png")
    except Exception:  # noqa: BLE001
        pass


def _debug_enabled() -> bool:
    """Re-read the env var each call (cheap, and lets a caller — e.g. the
    live test driver's --verbose flag — flip it on right before calling
    solve() without needing this module reloaded)."""
    return os.environ.get("AANYA_CAPTCHA_DEBUG", "").strip().lower() in ("1", "true", "yes", "on")


def _debug(msg: str, start: float | None = None) -> None:
    """Best-effort diagnostic line to stderr, gated on AANYA_CAPTCHA_DEBUG=1
    (or the CLI's --verbose flag setting that same env var). Never allowed to
    raise or otherwise affect the actual solve."""
    if not _debug_enabled():
        return
    try:
        t = f"{time.monotonic() - start:6.2f}s" if start is not None else "   n/a"
        print(f"[captcha-debug t={t}] {msg}", file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001
        pass


def _criterion_from_instruction(instruction: str) -> str:
    t = (instruction or "").lower()
    if any(w in t for w in ("high", "jump", "tall", "rise")):
        return "highest"
    if any(w in t for w in ("different", "odd", "unlike", "distinct")):
        return "different"
    return "fastest"  # default and the most common phrasing ("moves fastest")


def _pixel_to_viewport_scale(frame_png: bytes, canvas_rect: dict) -> tuple[float, float]:
    """Motion-analysis pixel coordinates (from `imageops.motion_analysis`)
    come from the RAW captured canvas image, whose pixel dimensions can be —
    and, per a live-captured real frame, commonly ARE — larger than
    `canvas_rect`'s CSS/viewport dimensions: `canvas.toDataURL()` captures
    the canvas's own device-pixel drawing buffer (observed live: 1000x940
    for a 500x470 CSS-rendered hCaptcha canvas — a 2x scale-up), and the
    `Page.captureScreenshot` fallback path similarly scales its clip up. A
    raw centroid pixel coordinate from that image is therefore NOT directly
    usable as a viewport click offset without first being divided by this
    scale — using it unscaled silently clicks roughly `scale`x further from
    the canvas's top-left corner than intended, which for anything not
    already near that corner lands well outside the actual target (or the
    canvas entirely). Returns `(scale_x, scale_y)`; `(1.0, 1.0)` (a no-op)
    if the image can't be read or `canvas_rect` has no usable size — never
    raises, since a wrong-by-default scale of 1.0 degrades to the OLD
    (still sometimes-correct, e.g. devicePixelRatio==1) behavior rather than
    breaking outright."""
    try:
        img = Image.open(io.BytesIO(frame_png))
        pixel_w, pixel_h = img.size
    except Exception:  # noqa: BLE001
        return 1.0, 1.0
    css_w = canvas_rect.get("width") or 0
    css_h = canvas_rect.get("height") or 0
    if not pixel_w or not pixel_h or not css_w or not css_h:
        return 1.0, 1.0
    return pixel_w / css_w, pixel_h / css_h


def _viewport_clip(iframe_rect: dict, canvas_rect: dict) -> dict:
    return {
        "x": iframe_rect["x"] + canvas_rect["x"],
        "y": iframe_rect["y"] + canvas_rect["y"],
        "width": canvas_rect["width"],
        "height": canvas_rect["height"],
    }


# ---------------------------------------------------------------------------
# Connection + checkbox
# ---------------------------------------------------------------------------


async def _open_connection(url_substr: str, cdp_endpoint: str | None) -> cdp.Conn:
    """Open ONE CDP connection to a specific, deterministically-resolved
    page target, and verify it is genuinely the page it claims to be before
    handing it back — every host-page read AND every click for this whole
    solve then goes through this SAME connection (see `detect.
    detect_host_via_conn` and `cdp.evaluate_host`'s docstrings for why this
    single-channel discipline is the actual fix for the click/read-different
    -tabs bug that caused every prior live failure)."""
    endpoint = cdp_endpoint or browser_mcp.cdp_endpoint()
    target = cdp.find_page_target(url_substr, endpoint)
    matches = cdp.list_page_targets(url_substr, endpoint)
    if len(matches) > 1:
        _debug(
            f"WARNING: {len(matches)} open tabs match url_substr={url_substr!r}; driving "
            f"target id={target.get('id')!r} title={target.get('title')!r} url={target.get('url')!r} — "
            "every host-page read and click for this solve uses ONLY this connection/target."
        )
    conn = await cdp.Conn.connect(
        target["webSocketDebuggerUrl"], target_id=target.get("id"), target_url=target.get("url")
    )
    # Runtime.enable MUST happen before the challenge frame is created, or
    # its executionContextCreated event is missed entirely (verified).
    await conn.send("Runtime.enable")
    await conn.send("Page.enable")
    # Sanity check: confirm the page we just connected to is genuinely the
    # one we asked for, read over THIS SAME conn/channel — not by trusting
    # the /json listing snapshotted a moment earlier (a tab can navigate
    # between listing and connecting, or `/json`'s ordering can pick a
    # different one of several matching tabs than expected). Fail loudly
    # here rather than silently proceeding to click a page that was never
    # actually confirmed to be the right one.
    href = await cdp.evaluate_host(conn, "location.href", timeout=5.0)
    if not isinstance(href, str) or (url_substr or "").lower() not in href.lower():
        await conn.close()
        raise cdp.CDPError(
            f"connected page target does not match url_substr={url_substr!r} "
            f"(its own location.href reads {href!r}) — refusing to drive clicks against it"
        )
    return conn


async def _click_checkbox(conn: cdp.Conn, checkbox_rect: dict) -> None:
    """Click the checkbox control (checkbox_iframe_rect.x+31, .y+38 — the
    verified offset of the actual checkbox control inside its iframe).
    Resolving the challenge frame's execution context is `_wait_for_canvas`'s
    job now (it re-resolves on every poll round — see there for why), so
    this function does nothing but the click itself."""
    x = checkbox_rect["x"] + 31
    y = checkbox_rect["y"] + 38
    await cdp.click(conn, x, y)
    # A brief drain lets the first events (the challenge iframe starting to
    # navigate) land on `conn` before _wait_for_canvas's own loop begins —
    # not required for correctness (that loop re-resolves regardless of what
    # it sees first) but avoids a guaranteed-empty first round.
    await conn.drain(0.3)


async def _resolve_challenge_ctx(conn: cdp.Conn, timeout: float = _CTX_RETRY_TIMEOUT) -> int | None:
    """Fast, bounded re-resolution of the challenge frame's CURRENT
    (newest) execution context — used mid-attempt, after a capture call
    against a previously-resolved id fails, since the frame can be recreated
    more than once during a single challenge (an automatic refresh, a
    retry), so an id resolved earlier in the attempt is not guaranteed to
    still be valid."""
    return await cdp.find_frame_context(
        conn, "frame=challenge", timeout=timeout, poll_interval=0.2, prefer_latest=True
    )


async def _capture_with_ctx_retry(
    conn: cdp.Conn, ctx: int, capture_fn: Callable[[int], Any]
) -> tuple[Any, str | None, int]:
    """Run `capture_fn(cid)` — an async callable matching the `(data,
    error)` shape every `capture.py` function already returns (they swallow
    `CDPError` internally rather than raising it) — against `ctx`. If it
    comes back with an error, the challenge frame's execution context may
    have been recreated since `ctx` was last resolved; re-resolve the
    CURRENT one and retry exactly once with the fresh id before giving up.
    Returns `(data, error, ctx_used)` so the caller can carry a fresh id
    forward for any later calls in the same attempt, rather than failing
    outright on a single stale-context read."""
    data, err = await capture_fn(ctx)
    if not err:
        return data, None, ctx
    fresh = await _resolve_challenge_ctx(conn)
    if fresh is None or fresh == ctx:
        return data, err, ctx
    _debug(f"capture failed against ctx={ctx} ({err}); retrying against fresh ctx={fresh}")
    data2, err2 = await capture_fn(fresh)
    return data2, err2, fresh


async def _read_frame_info(conn: cdp.Conn, ctx: int) -> tuple[dict, int]:
    """Re-read challenge-frame state (submit label, rects, etc.) against
    `ctx`, re-resolving the frame's CURRENT execution context if `ctx` has
    gone stale — mirrors `_capture_with_ctx_retry`'s retry-once shape, but
    for a plain state read (`detect.read_challenge_frame` never raises; a
    stale context just reads back as `has_canvas: False`, which is the
    signal to re-resolve) rather than a capture."""
    info = await detect.read_challenge_frame(conn, ctx)
    if info.get("has_canvas"):
        return info, ctx
    fresh = await _resolve_challenge_ctx(conn)
    if fresh is None or fresh == ctx:
        return info, ctx
    info2 = await detect.read_challenge_frame(conn, fresh)
    return info2, fresh


async def _click_and_verify_registered(
    conn: cdp.Conn,
    challenge_ctx: int,
    frame_info: dict,
    do_click: Callable[[dict, int], Any],
    on_info: Callable[[dict], None] | None = None,
) -> tuple[bool, dict, int, str]:
    """Perform `do_click(current_frame_info, attempt)` (the actual selection
    click(s) for one pass — a callable so grid-cell and animated-character
    clicks can share this same retry/verify loop), then read
    `.button-submit`'s label as GROUND TRUTH for whether the click(s)
    actually registered (see `interpret_submit_label`) — the only reliable
    signal, since a click can silently fail to register even when it visibly
    "landed" on the right spot (verified live; see docs/captcha.md).

    Retries up to `_MAX_CLICK_RETRIES` additional times if nothing
    registered, feeding the freshest frame info (so a retry's `do_click` can
    re-derive canvas/element rects if the layout shifted) and the 1-based
    attempt number (so `do_click` can nudge its target point on a retry —
    see `imageops.retry_click_offset`) back into the next call.

    Returns `(registered, latest_frame_info, challenge_ctx, diagnostic_note)`
    — the note always names the observed submit-button label before and
    after clicking, per the requirement that this be the clearest available
    diagnostic for why a solve did or didn't work.
    """
    before_label = frame_info.get("submit_label")
    latest_info = frame_info
    for attempt in range(1, _MAX_CLICK_RETRIES + 2):  # 1 initial + up to _MAX_CLICK_RETRIES retries
        await do_click(latest_info, attempt)
        await asyncio.sleep(0.3)
        latest_info, challenge_ctx = await _read_frame_info(conn, challenge_ctx)
        after_label = latest_info.get("submit_label")
        interp = interpret_submit_label(after_label)
        _debug(f"click-verify attempt {attempt}: submit label {before_label!r} -> {after_label!r} ({interp})")
        _notify(
            on_info,
            {
                "click_attempt": attempt,
                "submit_label_before": before_label,
                "submit_label_after": after_label,
                "registered": interp != "none_registered",
            },
        )
        if interp != "none_registered":
            return (
                True,
                latest_info,
                challenge_ctx,
                f"submit label {before_label!r} -> {after_label!r} (registered)",
            )
        before_label = after_label
    return (
        False,
        latest_info,
        challenge_ctx,
        f"submit label stayed {latest_info.get('submit_label')!r} after {_MAX_CLICK_RETRIES + 1} "
        "click attempt(s) — clicks never registered",
    )


async def _wait_for_canvas(
    conn: cdp.Conn,
    timeout: float = _CANVAS_WAIT_TIMEOUT,
    poll_interval: float = _CANVAS_WAIT_POLL_INTERVAL,
) -> tuple[int | None, dict]:
    """Wait for the hCaptcha challenge frame's canvas to render — the actual
    fix for every live solve previously failing.

    THE BUG THIS REPLACES: hCaptcha's challenge iframe already exists in the
    DOM (parked off-screen, `src` already containing `#frame=challenge...`)
    BEFORE the checkbox is ever clicked. Because `Runtime.enable` is called
    up front, that parked frame's execution context is created and recorded
    FIRST. The old code resolved the challenge context exactly ONCE, right
    after the click, and then polled that same (now stale) id forever — so
    it kept reading the pre-render document's state (banner visible, no
    canvas) until the timeout elapsed, no matter how long it waited. This
    was never a genuinely slow-to-render or unsolvable challenge: verified
    live, the real canvas actually renders ~0.5-2s after the click.

    THE FIX: re-resolve the challenge frame's execution context on EVERY
    poll round (`cdp.find_frame_context(..., prefer_latest=True)`) instead
    of trusting a single id captured once, then read frame state with
    whichever id is currently newest. Re-resolving is cheap here — matching
    context-creation events are already buffered on `conn` as a side effect
    of the `Runtime.evaluate` calls this function's own polling makes — so
    each round's resolution is bounded by a slice of `poll_interval`, not
    the full wait budget.

    `.display-error` ("Please try again.") is carried along purely as a
    diagnostic (`frame_info["error_text"]`) — verified live, it is commonly
    visible WHILE a perfectly good challenge canvas is rendered, so it must
    NEVER be treated as a failure signal on its own. The only valid
    "nothing to solve" conclusion here is: no canvas within `timeout`.

    Returns `(context_id_or_None, frame_info)`. A `None` context id means no
    matching challenge frame was ever found at all; a real id with
    `frame_info["has_canvas"]` False means a challenge frame was found but
    never rendered a canvas in time.
    """
    start = time.monotonic()
    deadline = start + timeout
    ctx: int | None = None
    frame_info: dict = {"has_canvas": False}
    round_n = 0
    while True:
        round_n += 1
        remaining = deadline - time.monotonic()
        resolve_timeout = max(0.15, min(poll_interval, remaining if remaining > 0 else 0.15))
        resolved = await cdp.find_frame_context(
            conn, "frame=challenge", timeout=resolve_timeout, poll_interval=0.15, prefer_latest=True
        )
        if resolved is not None:
            ctx = resolved
            frame_info = await detect.read_challenge_frame(conn, ctx)
        _debug(
            f"canvas-wait round {round_n}: ctx={ctx} has_canvas={frame_info.get('has_canvas')} "
            f"prompt={frame_info.get('prompt_text')!r} error_visible={frame_info.get('error_visible')} "
            f"error_text={frame_info.get('error_text')!r}",
            start,
        )
        if frame_info.get("has_canvas") or time.monotonic() >= deadline:
            return ctx, frame_info


# ---------------------------------------------------------------------------
# Class 1: static grid / single image
# ---------------------------------------------------------------------------


async def _solve_static(
    conn: cdp.Conn,
    challenge_ctx: int,
    frame_info: dict,
    iframe_rect: dict,
    instruction_hint: str | None,
    on_info: Callable[[dict], None] | None = None,
) -> tuple[bool, str]:
    canvas_rect = frame_info.get("canvas_rect")
    fallback_clip = _viewport_clip(iframe_rect, canvas_rect) if canvas_rect else None
    png, err, challenge_ctx = await _capture_with_ctx_retry(
        conn, challenge_ctx, lambda cid: capture.capture_canvas_png(conn, cid, fallback_clip=fallback_clip)
    )
    if err:
        return False, err

    prompt_text = frame_info.get("prompt_text") or instruction_hint or "select all images matching the instruction"

    struct_reply = vision.analyze(_b64(png), vision_prompts.structure_prompt(prompt_text))
    struct = vision_prompts.parse_json_response(struct_reply)
    if struct is None:
        # The vision provider's reply had no parseable JSON at all — find
        # out WHY before treating this like a genuinely empty/1x1 result:
        # a refusal and a malformed reply are different failure modes and
        # must be reported honestly, never silently coerced into a guess.
        if vision_prompts.looks_like_refusal(struct_reply):
            _debug(f"vision refused the structure pass: {struct_reply!r}")
            return False, (
                "needs_human: vision_refused: the vision provider declined to analyze the "
                f"image ({(struct_reply or '').strip()[:200]!r})"
            )
        return False, (
            "needs_human: could not parse the vision structure response "
            f"({(struct_reply or '').strip()[:200]!r})"
        )
    try:
        rows = max(1, int(struct.get("rows") or 1))
        cols = max(1, int(struct.get("cols") or 1))
    except (TypeError, ValueError):
        rows = cols = 1
    instruction = struct.get("prompt") or prompt_text
    _notify(on_info, {"rows": rows, "cols": cols, "structure_kind": struct.get("kind"), "instruction": instruction})

    if rows == 1 and cols == 1:
        return False, f"needs_human: unsupported captcha kind (no grid detected; kind={struct.get('kind')!r})"

    original_img = Image.open(io.BytesIO(png))
    upscaled = imageops.upscale(original_img, _GRID_OVERLAY_FACTOR)
    overlay, _geom = imageops.overlay_grid_numbers(upscaled, rows, cols)
    _save_debug(overlay, "overlay")

    select_reply = vision.analyze(_b64_image(overlay), vision_prompts.select_prompt(instruction, rows, cols))
    selection = vision_prompts.parse_json_response(select_reply)
    if selection is None:
        if vision_prompts.looks_like_refusal(select_reply):
            _debug(f"vision refused the selection pass: {select_reply!r}")
            return False, (
                "needs_human: vision_refused: the vision provider declined to analyze the "
                f"image ({(select_reply or '').strip()[:200]!r})"
            )
        return False, (
            "needs_human: could not parse the vision selection response "
            f"({(select_reply or '').strip()[:200]!r})"
        )
    if selection.get("misaligned"):
        return False, f"grid overlay reported misaligned by vision: {selection.get('reason')}"

    cells = selection.get("cells") or []
    try:
        confidence = float(selection.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    if not cells or confidence < _MIN_CONFIDENCE:
        return False, f"low-confidence/empty selection (confidence={confidence:.2f}): {selection.get('reason')}"
    _notify(on_info, {"cells": cells, "select_confidence": confidence})

    async def _do_click(current_info: dict, attempt: int) -> None:
        # Re-derive canvas_rect from the freshest read on a retry, in case
        # the challenge frame's layout shifted between passes.
        cur_canvas_rect = current_info.get("canvas_rect") or canvas_rect
        for idx in cells:
            try:
                row, col = imageops.index_to_cell(int(idx), rows, cols)
            except (ValueError, TypeError):
                continue
            vx, vy = imageops.cell_click_point(row, col, rows, cols, iframe_rect, cur_canvas_rect)
            if attempt > 1:
                # A repeated click at the exact same point that just failed
                # to register is less likely to work a second time the same
                # way — nudge it a little.
                dx, dy = imageops.retry_click_offset(attempt)
                vx, vy = vx + dx, vy + dy
            await cdp.click_humanlike(conn, vx, vy)
            await asyncio.sleep(0.3)

    registered, latest_info, challenge_ctx, verify_note = await _click_and_verify_registered(
        conn, challenge_ctx, frame_info, _do_click, on_info=on_info
    )
    note = f"rows={rows} cols={cols} clicked cells {cells}; {verify_note}"
    if not registered:
        return await _refresh_challenge(conn, latest_info, iframe_rect, note)
    return await _click_submit_or_refresh(conn, latest_info, iframe_rect, note)


# ---------------------------------------------------------------------------
# Class 2: animated / temporal
# ---------------------------------------------------------------------------


async def _solve_animated(
    conn: cdp.Conn,
    challenge_ctx: int,
    frame_info: dict,
    iframe_rect: dict,
    instruction_hint: str | None,
) -> tuple[bool, str]:
    start = time.monotonic()
    instruction = frame_info.get("prompt_text") or instruction_hint or "click the one that moves differently"
    frames, err, challenge_ctx = await _capture_with_ctx_retry(
        conn,
        challenge_ctx,
        lambda cid: capture.burst_frames(conn, cid, duration_ms=_ANIMATED_BURST_MS, interval_ms=_ANIMATED_BURST_INTERVAL_MS),
    )
    if err:
        return False, err
    if imageops.is_static(frames):
        return False, "burst showed no motion — not actually an animated challenge"

    motion = imageops.motion_analysis(frames)
    if not motion.tracks:
        return False, "no trackable moving objects found in the burst"

    criterion = _criterion_from_instruction(instruction)
    chosen, info = imageops.pick_mover(motion, criterion)
    if chosen is None:
        return False, "could not pick a mover from tracked motion"

    note = f"CV picked track {chosen.id} on {criterion}"
    if info.get("ambiguous"):
        labels = {t.id: chr(ord("A") + i) for i, t in enumerate(motion.tracks)}
        composite = imageops.build_tiebreak_composite(frames, motion, labels)
        _save_debug(composite, "tiebreak")
        stats = []
        for t in motion.tracks:
            row = next(r for r in info["tracks"] if r["id"] == t.id)
            stats.append({**row, "label": labels[t.id]})
        tb_reply = vision.analyze(_b64_image(composite), vision_prompts.tiebreak_prompt(instruction, criterion, stats))
        tb = vision_prompts.parse_json_response(tb_reply)
        if tb is None:
            # Same distinction as the static-grid passes: a refusal and a
            # malformed/empty reply are different failure modes, and neither
            # should be silently coerced into a fabricated letter choice.
            if vision_prompts.looks_like_refusal(tb_reply):
                _debug(f"vision refused the tie-break pass: {tb_reply!r}")
                return False, (
                    "needs_human: vision_refused: the vision provider declined to analyze the "
                    f"image ({(tb_reply or '').strip()[:200]!r})"
                )
            return False, (
                "needs_human: could not parse the vision tie-break response "
                f"({(tb_reply or '').strip()[:200]!r})"
            )
        letter = (tb.get("letter") or "").strip().upper()
        by_letter = {v: k for k, v in labels.items()}
        try:
            tb_confidence = float(tb.get("confidence") or 0.0)
        except (TypeError, ValueError):
            tb_confidence = 0.0
        if letter in by_letter:
            chosen = next(t for t in motion.tracks if t.id == by_letter[letter])
            note = f"CV ambiguous; vision tie-break picked {letter} (track {chosen.id})"
        elif tb_confidence < _MIN_CONFIDENCE:
            return False, f"CV ambiguous and vision tie-break also low-confidence: {tb.get('reason')}"

    canvas_rect = frame_info.get("canvas_rect")
    if not canvas_rect:
        return False, "no canvas rect available to compute a click point"

    # Build a RANKED candidate list — `chosen` first (which may be a vision
    # tie-break override, not necessarily CV's own top rank), then every
    # other track in CV-ranked order, capped at `_MAX_ANIMATED_CANDIDATES`.
    # See that constant's docstring: a click can land on background even
    # when CV ranked the right track first, if the animation moved on
    # before the click landed — trying the next-ranked position too (rather
    # than only ever retrying the SAME spot) is what this is for.
    ranked = imageops.rank_movers(motion, criterion)
    candidate_tracks = ([chosen] + [t for t in ranked if t.id != chosen.id])[:_MAX_ANIMATED_CANDIDATES]

    # Re-locate EVERY candidate's centroid against ONE fresh capture right
    # before clicking, since the target keeps moving — best-effort: a track
    # that can't be re-located in the fresh capture falls back to its last
    # known centroid from the ORIGINAL burst. `scale_basis` is kept in
    # lockstep with WHICHEVER pixel space the centroids actually used come
    # from (fresh capture vs. original burst) — previously this could be set
    # to the fresh capture even when relocation silently failed and the
    # ORIGINAL centroid was still the one in use, a latent scale/pixel-space
    # mismatch (harmless only because both captures share the same canvas
    # device-pixel size in practice). Fixed here: `scale_basis` only changes
    # for a candidate whose centroid was ACTUALLY relocated.
    relocated: dict[int, tuple[float, float]] = {}
    used_fresh_capture = False
    fresh_png, ferr, challenge_ctx = await _capture_with_ctx_retry(
        conn,
        challenge_ctx,
        lambda cid: capture.capture_canvas_png(conn, cid, fallback_clip=_viewport_clip(iframe_rect, canvas_rect)),
    )
    if not ferr and fresh_png:
        try:
            fresh_frames = (frames[-3:] if len(frames) >= 3 else frames) + [fresh_png]
            fresh_motion = imageops.motion_analysis(fresh_frames)
            if fresh_motion.tracks:
                for t in candidate_tracks:
                    ox, oy = t.centroids[-1]
                    nearest = min(
                        fresh_motion.tracks,
                        key=lambda ft: (ft.centroids[-1][0] - ox) ** 2 + (ft.centroids[-1][1] - oy) ** 2,
                    )
                    relocated[t.id] = nearest.centroids[-1]
                used_fresh_capture = True
        except Exception:  # noqa: BLE001 — best-effort re-locate only
            pass
    scale_basis = fresh_png if (used_fresh_capture and fresh_png) else frames[-1]

    # Source centroids (whichever pixel space) are in the CAPTURED IMAGE's
    # own pixel space (the canvas's device-pixel bitmap, via
    # canvas.toDataURL()), which is commonly larger than canvas_rect's
    # CSS/viewport pixel space — must be scaled down before use as a
    # viewport click offset (see `_pixel_to_viewport_scale`).
    scale_x, scale_y = _pixel_to_viewport_scale(scale_basis, canvas_rect)
    canvas_device = frame_info.get("canvas_device")

    def _candidate_point(track: "imageops.Track") -> tuple[float, float, float, float]:
        """(source_px_x, source_px_y, viewport_x, viewport_y) for one candidate."""
        px, py = relocated.get(track.id, track.centroids[-1])
        vx = iframe_rect["x"] + canvas_rect["x"] + px / scale_x
        vy = iframe_rect["y"] + canvas_rect["y"] + py / scale_y
        return px, py, vx, vy

    # Registration-verified candidate search: click the best-ranked
    # candidate; if `.button-submit`'s label shows nothing registered (see
    # `interpret_submit_label`), move to the NEXT-ranked candidate's
    # position instead of only retrying the same spot — combined with the
    # existing per-point click-retry nudge (`_click_and_verify_registered`
    # already retries each individual point up to `_MAX_CLICK_RETRIES`
    # times with a small offset before giving up on it).
    attempt_notes: list[str] = []
    registered = False
    latest_info = frame_info
    used_candidate: int | None = None
    for i, track in enumerate(candidate_tracks, start=1):
        if time.monotonic() - start > _ANIMATED_CANDIDATE_SEARCH_BUDGET:
            attempt_notes.append(f"stopped after candidate {i - 1}: ran out of the candidate-search time budget")
            break

        src_x, src_y, vx, vy = _candidate_point(track)
        _debug(
            f"animated candidate {i}/{len(candidate_tracks)}: track={track.id} "
            f"source_px=({src_x:.1f},{src_y:.1f}) canvas_device={canvas_device} "
            f"canvas_css_rect={canvas_rect} iframe_rect={iframe_rect} viewport=({vx:.1f},{vy:.1f})",
            start,
        )

        async def _do_click(current_info: dict, attempt: int, _vx: float = vx, _vy: float = vy) -> None:
            cvx, cvy = _vx, _vy
            if attempt > 1:
                dx, dy = imageops.retry_click_offset(attempt)
                cvx, cvy = cvx + dx, cvy + dy
            await cdp.click_humanlike(conn, cvx, cvy)

        registered, latest_info, challenge_ctx, verify_note = await _click_and_verify_registered(
            conn, challenge_ctx, latest_info, _do_click
        )
        attempt_notes.append(
            f"candidate {i} (track {track.id}, source_px=({src_x:.1f},{src_y:.1f}), "
            f"viewport=({vx:.1f},{vy:.1f})): {verify_note}"
        )
        if registered:
            used_candidate = i
            break

    full_note = f"{note}; " + " | ".join(attempt_notes)
    if used_candidate:
        full_note += f" — candidate {used_candidate} registered"
    if not registered:
        return await _refresh_challenge(conn, latest_info, iframe_rect, full_note)
    return await _click_submit_or_refresh(conn, latest_info, iframe_rect, full_note)


# ---------------------------------------------------------------------------
# Submit / refresh
# ---------------------------------------------------------------------------


async def _click_submit_or_refresh(conn: cdp.Conn, frame_info: dict, iframe_rect: dict, note: str) -> tuple[bool, str]:
    """Click Submit — ONLY called after `_click_and_verify_registered` has
    already confirmed at least one selection registered. Keeps a defensive
    re-check anyway: NEVER click Submit while the label reads "Skip", since
    that is exactly what skips the challenge and burns the attempt outright."""
    submit_rect = frame_info.get("submit_rect")
    submit_label = frame_info.get("submit_label")
    interp = interpret_submit_label(submit_label)

    if interp == "none_registered":
        return (
            False,
            f"{note}; submit label reads {submit_label!r} (no selections) — refusing to submit",
        )

    if not submit_rect:
        return False, f"{note}; no submit button found in the challenge frame (label={submit_label!r})"

    sx = iframe_rect["x"] + submit_rect["x"] + submit_rect["width"] / 2
    sy = iframe_rect["y"] + submit_rect["y"] + submit_rect["height"] / 2
    await cdp.click_humanlike(conn, sx, sy)
    return True, f"{note}; submit label was {submit_label!r} — submitted"


async def _refresh_challenge(conn: cdp.Conn, frame_info: dict, iframe_rect: dict, note: str) -> tuple[bool, str]:
    """Click the challenge's Refresh control — used ONLY after click-retries
    are exhausted (selections genuinely never registered), never merely
    because the submit button currently reads "Skip" on its own (that's
    hCaptcha's normal PRE-click zero-selections state, not a failure
    signal by itself — see `interpret_submit_label`)."""
    refresh_rect = frame_info.get("refresh_rect")
    if refresh_rect:
        rx = iframe_rect["x"] + refresh_rect["x"] + refresh_rect["width"] / 2
        ry = iframe_rect["y"] + refresh_rect["y"] + refresh_rect["height"] / 2
        await cdp.click_humanlike(conn, rx, ry)
        return False, f"{note}; clicked refresh after exhausting click retries"
    return False, f"{note}; click retries exhausted and no refresh control found"


# ---------------------------------------------------------------------------
# Multi-page continuation
# ---------------------------------------------------------------------------


async def _solve_challenge_pages(
    conn: cdp.Conn,
    challenge_ctx: int,
    frame_info: dict,
    iframe_rect: dict,
    instruction_hint: str | None,
    on_attempt: Callable[[dict], None] | None,
    attempt: int,
    start: float,
    wall_clock_budget: float,
) -> tuple[bool, str]:
    """Solve the challenge currently open in the frame, continuing across
    hCaptcha's own MULTI-PAGE challenges (its submit button reads "Next"
    between pages of the SAME challenge — verified live, not just after a
    final "Verify"/similar). Re-clicking the checkbox for every page would
    be wrong: it's still the same challenge session, just its next page.
    Bounded to `_MAX_PAGES` (and the overall wall-clock budget) so a
    genuinely stuck multi-page challenge can't loop here forever."""
    note = ""
    for page in range(1, _MAX_PAGES + 1):
        if time.monotonic() - start > wall_clock_budget:
            return False, (note or "no progress notes") + f"; ran out of time budget mid-challenge (page {page})"

        preview_frames, preview_err, challenge_ctx = await _capture_with_ctx_retry(
            conn,
            challenge_ctx,
            lambda cid: capture.burst_frames(
                conn, cid, duration_ms=_PREVIEW_BURST_MS, interval_ms=_PREVIEW_BURST_INTERVAL_MS
            ),
        )
        animated = bool(preview_frames) and not imageops.is_static(preview_frames)
        _debug(f"attempt {attempt} page {page}: classify animated={animated} (preview_err={preview_err!r})", start)
        _notify(on_attempt, {"attempt": attempt, "page": page, "animated": animated})

        if animated:
            clicked, page_note = await _solve_animated(conn, challenge_ctx, frame_info, iframe_rect, instruction_hint)
        else:
            clicked, page_note = await _solve_static(conn, challenge_ctx, frame_info, iframe_rect, instruction_hint)

        note = f"page {page}: {page_note}"
        if page_note.startswith("needs_human:"):
            return False, note
        if not clicked:
            return False, note

        await asyncio.sleep(1.5)
        det = await detect.detect_host_via_conn(conn)
        if det.solved:
            return True, note

        # Not solved yet — this might be a multi-page challenge continuing
        # in the SAME frame rather than a genuine failure. Wait briefly for
        # a fresh canvas/prompt without re-clicking the checkbox.
        challenge_ctx2, frame_info2 = await _wait_for_canvas(conn, timeout=_PAGE_TRANSITION_TIMEOUT)
        if challenge_ctx2 is None or not frame_info2.get("has_canvas"):
            return False, note + "; no further page appeared and the response token is still empty"

        challenge_ctx, frame_info = challenge_ctx2, frame_info2
        det2 = await detect.detect_host_via_conn(conn)
        if det2.challenge_rect:
            iframe_rect = det2.challenge_rect

    return False, note + f" — reached the {_MAX_PAGES}-page cap without a verified solve"


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def status_text(url_substr: str = _DEFAULT_URL_SUBSTR) -> str:
    """`detect`/`status` action: report current CAPTCHA state without
    touching anything (no clicks)."""
    det = detect.detect_host(url_substr=url_substr)
    if det.error:
        return f"failed: {det.error}"
    if not det.present:
        return "detect: no CAPTCHA found on the current page."
    parts = [f"vendor={det.vendor}", f"solved={det.solved}"]
    if det.vendor == "hcaptcha":
        parts.append(f"challenge_visible={det.challenge_visible}")
    return "detect: " + ", ".join(parts)


def wait_for_human(url_substr: str = _DEFAULT_URL_SUBSTR, timeout_seconds: float = 120.0) -> str:
    """Poll the host page's response token for up to `timeout_seconds` for a
    human to finish solving it themselves, so a caller can resume where it
    left off. Never touches the page — read-only polling."""
    return cdp.run_sync(_wait_for_human_async(url_substr, timeout_seconds))


async def _wait_for_human_async(url_substr: str, timeout_seconds: float) -> str:
    start = time.monotonic()
    timeout_seconds = max(5.0, min(float(timeout_seconds or 120.0), 600.0))
    while time.monotonic() - start < timeout_seconds:
        det = detect.detect_host(url_substr=url_substr)
        if det.error:
            return f"failed: {det.error}"
        if det.solved:
            return f"solved: human completed it after {time.monotonic() - start:.0f}s of waiting."
        await asyncio.sleep(2.0)
    return f"needs_human: still not solved after waiting {timeout_seconds:.0f}s — keep waiting or check on it yourself."


def class1_only(
    url_substr: str = _DEFAULT_URL_SUBSTR,
    cdp_endpoint: str | None = None,
    instruction_hint: str | None = None,
    on_attempt: Callable[[dict], None] | None = None,
) -> str:
    """One-shot, single-page CLASS-1-ONLY measurement: click the checkbox on
    whatever is CURRENTLY served (the caller is responsible for navigating
    the page fresh first — this only drives the CDP-level interaction, same
    division of labor as `solve()`), classify the served challenge, and —
    ONLY if it turns out to be a static grid — run the full Class 1 pipeline
    through to verification.

    Exists to get an honest, ISOLATED measurement of the static-grid path,
    since `solve()`'s normal flow just runs whatever challenge shows up
    (static or animated) and a caller can't tell in advance which one
    that'll be. Returns:
      - `skipped: ...` — the served challenge was animated (Class 2), not a
        static grid; this round doesn't count as a Class 1 measurement.
        Callers (`scripts/captcha_test_demo.py --class1-only`) should
        reload and try again rather than treating this as a failure.
      - `solved:` / `failed:` / `needs_human:` — same convention as
        `solve()`, for a genuinely static-grid attempt.

    `on_attempt` receives the same partial-info dicts `solve()`'s does
    (`has_canvas`/`prompt_text`/`error_text`, then `animated`), plus, for a
    static grid, everything `_solve_static`'s `on_info` reports (`rows`,
    `cols`, `cells`, `click_attempt`/`submit_label_before`/
    `submit_label_after`/`registered`) — so a caller can record the exact
    fields this feature was built to measure without scraping stderr.
    """
    return cdp.run_sync(_class1_only_async(url_substr, cdp_endpoint, instruction_hint, on_attempt))


async def _class1_only_async(
    url_substr: str,
    cdp_endpoint: str | None,
    instruction_hint: str | None,
    on_attempt: Callable[[dict], None] | None,
) -> str:
    try:
        conn = await _open_connection(url_substr, cdp_endpoint)
    except cdp.CDPError as exc:
        return f"failed: could not connect to the page over CDP ({exc}). Is the automation browser open on the CAPTCHA page?"

    try:
        det = await detect.detect_host_via_conn(conn)
        if det.error:
            return f"failed: {det.error}"
        if det.vendor != "hcaptcha":
            if det.vendor == "none":
                return "failed: no CAPTCHA found on the current page."
            return (
                f"needs_human: only hCaptcha is automated right now (detected vendor={det.vendor!r}). "
                "Please solve it yourself in the automation browser window."
            )
        if det.solved:
            return "solved: already solved (response token already present) — nothing to do."
        if not det.checkbox_rect:
            return (
                "needs_human: found hCaptcha but could not locate its checkbox iframe. "
                "Please solve it yourself in the automation browser window."
            )

        await _click_checkbox(conn, det.checkbox_rect)
        challenge_ctx, frame_info = await _wait_for_canvas(conn)
        _notify(
            on_attempt,
            {
                "has_canvas": frame_info.get("has_canvas"),
                "prompt_text": frame_info.get("prompt_text"),
                "error_text": frame_info.get("error_text"),
            },
        )

        if challenge_ctx is None:
            det = await detect.detect_host_via_conn(conn)
            if det.solved:
                return "solved: checkbox alone was accepted, no challenge required."
            return "needs_human: no challenge frame appeared after clicking the checkbox."

        if not frame_info.get("has_canvas"):
            # `.display-error` (frame_info["error_text"]) is informational
            # only — see `_wait_for_canvas`'s own docstring for why it must
            # never be treated as a failure signal by itself.
            return (
                "needs_human: challenge frame opened but no canvas rendered in time "
                f"(banner text, informational only: {frame_info.get('error_text')!r})"
            )

        det = await detect.detect_host_via_conn(conn)  # iframe rects may have shifted
        iframe_rect = det.challenge_rect
        if not iframe_rect:
            return "needs_human: lost track of the challenge iframe's on-screen position."
        if not det.challenge_visible:
            # `has_canvas` only means the challenge's own DOCUMENT rendered
            # internally (readable via CDP regardless of on-screen position)
            # — it does NOT mean a real viewport click can reach it. Verified
            # live (2026-09-12): a genuine animated challenge read its prompt
            # correctly via CDP while its container iframe stayed at the
            # documented idle/parked position (y <= -1000 — see detect.py's
            # `challenge_visible`), so every click computed from that rect
            # was guaranteed to land off-screen. Caught here, fast and
            # honestly, instead of burning a full multi-candidate click
            # search against coordinates that can never register.
            return (
                "needs_human: challenge rendered internally (prompt/canvas readable) but its "
                "iframe container never became visible on-screen (still at the parked/idle "
                f"position, rect={iframe_rect!r}) — likely the target serving a degraded/"
                "anti-automation state for this session, not a solvable click-geometry problem."
            )

        preview_frames, preview_err, challenge_ctx = await _capture_with_ctx_retry(
            conn,
            challenge_ctx,
            lambda cid: capture.burst_frames(
                conn, cid, duration_ms=_PREVIEW_BURST_MS, interval_ms=_PREVIEW_BURST_INTERVAL_MS
            ),
        )
        animated = bool(preview_frames) and not imageops.is_static(preview_frames)
        _debug(f"class1-only: classify animated={animated} (preview_err={preview_err!r})")
        _notify(on_attempt, {"animated": animated, "prompt_text": frame_info.get("prompt_text")})

        if animated:
            return (
                "skipped: served an animated (Class 2) challenge, not a static grid "
                f"(prompt={frame_info.get('prompt_text')!r}) — not measuring Class 1 this round."
            )

        solved, note = await _solve_static(
            conn, challenge_ctx, frame_info, iframe_rect, instruction_hint, on_info=on_attempt
        )
        if note.startswith("needs_human:"):
            return note
        tagged_note = f"static grid (prompt={frame_info.get('prompt_text')!r}) — {note}"
        if not solved:
            return f"failed: {tagged_note}"

        await asyncio.sleep(1.5)
        det2 = await detect.detect_host_via_conn(conn)
        if det2.solved:
            return f"solved: {tagged_note}"
        return f"failed: clicked/submitted but the response token never became non-empty ({tagged_note})"
    finally:
        await conn.close()


def solve(
    url_substr: str = _DEFAULT_URL_SUBSTR,
    cdp_endpoint: str | None = None,
    max_attempts: int = _MAX_ATTEMPTS,
    wall_clock_budget: float = _WALL_CLOCK_BUDGET,
    instruction_hint: str | None = None,
    on_attempt: Callable[[dict], None] | None = None,
) -> str:
    """Synchronous entry point — the only one `tools/captcha.py` calls
    directly. See `_solve_async` for the actual flow.

    `on_attempt`, if given, is called (best-effort — an exception from it is
    swallowed, never allowed to break the solve) with a partial-info dict at
    two points per attempt: right after the canvas-wait resolves (keys:
    `attempt`, `has_canvas`, `prompt_text`, `error_text`), and again once the
    static/animated classification is known for each PAGE of the challenge
    (adds `page`, `animated` — a multi-page hCaptcha challenge fires this a
    second time per attempt, once per page, without a new `attempt` number).
    This exists so a caller like `scripts/captcha_test_demo.py` can record
    the detected challenge kind/prompt per attempt without scraping stderr
    debug output.
    """
    return cdp.run_sync(
        _solve_async(url_substr, cdp_endpoint, max_attempts, wall_clock_budget, instruction_hint, on_attempt)
    )


def _notify(on_attempt: Callable[[dict], None] | None, info: dict) -> None:
    if on_attempt is None:
        return
    try:
        on_attempt(info)
    except Exception:  # noqa: BLE001 — a caller's callback must never break the solve
        pass


async def _solve_async(
    url_substr: str,
    cdp_endpoint: str | None,
    max_attempts: int,
    wall_clock_budget: float,
    instruction_hint: str | None,
    on_attempt: Callable[[dict], None] | None = None,
) -> str:
    start = time.monotonic()
    max_attempts = max(1, min(int(max_attempts or _MAX_ATTEMPTS), 5))
    wall_clock_budget = max(10.0, min(float(wall_clock_budget or _WALL_CLOCK_BUDGET), 180.0))

    try:
        conn = await _open_connection(url_substr, cdp_endpoint)
    except cdp.CDPError as exc:
        return f"failed: could not connect to the page over CDP ({exc}). Is the automation browser open on the CAPTCHA page?"

    try:
        det = await detect.detect_host_via_conn(conn)
        if det.error:
            return f"failed: {det.error}"
        if det.vendor != "hcaptcha":
            if det.vendor == "none":
                return "failed: no CAPTCHA found on the current page."
            return (
                f"needs_human: only hCaptcha is automated right now (detected vendor={det.vendor!r}). "
                "Please solve it yourself in the automation browser window."
            )
        if det.solved:
            return "solved: already solved (response token already present) — nothing to do."
        if not det.checkbox_rect:
            return (
                "needs_human: found hCaptcha but could not locate its checkbox iframe. "
                "Please solve it yourself in the automation browser window."
            )

        last_note = ""
        for attempt in range(1, max_attempts + 1):
            elapsed = time.monotonic() - start
            if elapsed > wall_clock_budget:
                return (
                    f"needs_human: ran out of the {wall_clock_budget:.0f}s time budget after "
                    f"{attempt - 1} attempt(s) ({last_note or 'no progress notes'}). hCaptcha "
                    "challenges time out quickly — please finish solving it yourself in the "
                    "automation browser window."
                )

            await _click_checkbox(conn, det.checkbox_rect)
            challenge_ctx, frame_info = await _wait_for_canvas(conn)
            _debug(f"attempt {attempt}: resolved challenge_ctx={challenge_ctx}", start)

            _notify(
                on_attempt,
                {
                    "attempt": attempt,
                    "has_canvas": frame_info.get("has_canvas"),
                    "prompt_text": frame_info.get("prompt_text"),
                    "error_text": frame_info.get("error_text"),
                },
            )

            if challenge_ctx is None:
                det = await detect.detect_host_via_conn(conn)
                if det.solved:
                    return f"solved: checkbox alone was accepted, no challenge required (attempt {attempt})."
                last_note = "no challenge frame appeared after clicking the checkbox"
                await asyncio.sleep(1.0)
                continue

            if not frame_info.get("has_canvas"):
                # NOTE: `.display-error` (frame_info["error_text"]) is
                # informational only, never treated as a failure signal by
                # itself — verified live, it's commonly visible WHILE a
                # perfectly good canvas is rendered. The only real failure
                # here is genuinely no canvas within the timeout.
                last_note = (
                    "challenge frame opened but no canvas rendered in time "
                    f"(banner text, informational only: {frame_info.get('error_text')!r})"
                )
                await asyncio.sleep(1.0)
                continue

            det = await detect.detect_host_via_conn(conn)  # iframe rects may have shifted
            iframe_rect = det.challenge_rect
            if not iframe_rect:
                last_note = "lost track of the challenge iframe's on-screen position"
                await asyncio.sleep(1.0)
                continue
            if not det.challenge_visible:
                # See the identical check/comment in `_class1_only_async` —
                # `has_canvas` only proves the challenge's document rendered
                # internally, not that a real viewport click can reach it.
                # Fail this attempt fast (retry, don't burn the whole budget
                # on one reading) rather than dispatching a full click search
                # against coordinates guaranteed to be off-screen.
                last_note = (
                    "challenge rendered internally but its iframe container never became "
                    f"visible on-screen (still parked, rect={iframe_rect!r})"
                )
                await asyncio.sleep(1.0)
                continue

            solved, last_note = await _solve_challenge_pages(
                conn, challenge_ctx, frame_info, iframe_rect, instruction_hint,
                on_attempt, attempt, start, wall_clock_budget,
            )

            if last_note.startswith("needs_human:"):
                return last_note

            if solved:
                return f"solved: attempt {attempt} succeeded ({last_note})."
            # Not solved — loop again; a fresh checkbox click either reopens
            # the same challenge (now showing an error) or issues a new one.
            await asyncio.sleep(0.5)

        return (
            f"needs_human: exhausted {max_attempts} attempt(s) without a verified solve "
            f"(last: {last_note}). Please finish it yourself in the automation browser "
            "window — the challenge should still be visible there."
        )
    finally:
        await conn.close()
