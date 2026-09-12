"""Capture the challenge canvas: a pristine `canvas.toDataURL()` read (no
cross-origin taint on hCaptcha's own canvas — verified live: a 1000x940 PNG
came back clean, ~1.27MB), with a `Page.captureScreenshot(clip=...)`
fallback for the rare page where the canvas IS tainted. Also the in-page
burst-capture loop used for Class 2 (animated) motion analysis — pushing
`toDataURL()` snapshots from INSIDE the page's own JS every ~90ms, which is
full resolution, exactly timed, and needs no screencast plumbing (an
alternative, `Page.startScreencast`, was considered and rejected for this
reason — see docs/captcha.md).
"""
from __future__ import annotations

import base64

from . import cdp

_CANVAS_DATA_URL_EXPR = "document.querySelector('canvas').toDataURL('image/png')"

_BURST_JS = """(async () => {{
  const cv = document.querySelector('canvas');
  if (!cv) return {{err: 'no canvas'}};
  const frames = [];
  const t0 = performance.now();
  while (performance.now() - t0 < {duration_ms}) {{
    try {{ frames.push(cv.toDataURL('image/png')); }}
    catch (e) {{ return {{err: String(e)}}; }}
    await new Promise(r => setTimeout(r, {interval_ms}));
  }}
  return {{n: frames.length, frames: frames}};
}})()"""


async def capture_canvas_png(
    conn: cdp.Conn,
    context_id: int,
    fallback_clip: dict | None = None,
    fallback_scale: float = 2.0,
) -> tuple[bytes | None, str | None]:
    """(png_bytes, error). Tries the pristine `canvas.toDataURL()` read
    first; if that throws (a tainted canvas), falls back to a
    `Page.captureScreenshot` clip — `fallback_clip` must be in PAGE VIEWPORT
    coordinates (the caller computes this from the challenge iframe's rect
    plus the canvas's frame-relative rect)."""
    try:
        data = await cdp.get_data_url_png(conn, _CANVAS_DATA_URL_EXPR, context_id, timeout=15.0)
        return data, None
    except cdp.CDPError as primary_exc:
        if fallback_clip is None:
            return None, f"error: canvas capture failed and no screenshot fallback available: {primary_exc}"
        try:
            data = await cdp.capture_clip(conn, fallback_clip, scale=fallback_scale)
            return data, None
        except cdp.CDPError as fallback_exc:
            return None, (
                f"error: canvas capture failed ({primary_exc}); "
                f"screenshot fallback also failed ({fallback_exc})"
            )


async def burst_frames(
    conn: cdp.Conn,
    context_id: int,
    duration_ms: int = 1500,
    interval_ms: int = 90,
    timeout: float | None = None,
) -> tuple[list[bytes], str | None]:
    """Runs an in-page loop pushing `canvas.toDataURL()` snapshots every
    `interval_ms` for `duration_ms`, entirely inside the challenge frame's
    own JS. Returns (frames_as_png_bytes, error) — an empty list with a
    non-None error means the burst itself failed (no canvas, tainted, JS
    exception); an empty error with fewer frames than expected just means
    the page was briefly slow, which callers tolerate."""
    js = _BURST_JS.format(duration_ms=int(duration_ms), interval_ms=int(interval_ms))
    call_timeout = timeout if timeout is not None else (duration_ms / 1000.0 + 15.0)
    try:
        value = await cdp.evaluate(conn, js, context_id=context_id, await_promise=True, timeout=call_timeout)
    except cdp.CDPError as exc:
        return [], f"error: burst capture failed: {exc}"
    if not isinstance(value, dict):
        return [], "error: burst capture returned no data"
    if value.get("err"):
        return [], f"error: canvas capture blocked inside challenge frame: {value['err']}"
    out: list[bytes] = []
    for f in value.get("frames") or []:
        if isinstance(f, str) and "," in f:
            try:
                out.append(base64.b64decode(f.split(",", 1)[1]))
            except Exception:  # noqa: BLE001 — skip a corrupt frame, keep the rest
                continue
    return out, None
