"""Screen capture + on-screen context gathering + vision Q&A.

Shared by the agent-driven `screen_capture` tool and the voice-mode snip
trigger, so both capture and reason about the screen the same way. macOS-only
(uses `screencapture`, `osascript`, `sips`), matching the rest of aanya.

The vision call goes through the model-agnostic ModelProvider (a user Message
with images), NOT a raw SDK call — per this project's core rule.
"""

import base64
import os
import subprocess
import tempfile

# Downscale so the longest side is ~this many px before sending to the model —
# a full retina screenshot is huge and costly; vision models want ~1568px max
# and downscale anyway, so we do it up front with macOS `sips`.
_MAX_EDGE_PX = 1568

_VISION_SYSTEM = (
    "You are looking at a screenshot of the user's Mac screen, plus some context about which "
    "app and page it's from. Answer the user's question about what's shown — directly, concisely, "
    "and in plain spoken language (this may be read aloud). If they ask about an error or message, "
    "identify exactly what it says and what it means and, if useful, what to do about it. If they "
    "ask about a specific spot, focus there. Don't describe the whole screen unless asked; answer "
    "the actual question. If the screenshot doesn't contain what they're asking about, say so."
)

# Browsers whose active-tab URL we can read via AppleScript.
_SAFARI = {"Safari"}
_CHROMIUM = {
    "Google Chrome", "Google Chrome Canary", "Brave Browser", "Microsoft Edge",
    "Arc", "Chromium", "Vivaldi", "Opera",
}


def _osa(script: str) -> str | None:
    """Run an AppleScript one-liner, return its trimmed output or None on any error."""
    try:
        proc = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, timeout=6
        )
        out = (proc.stdout or "").strip()
        return out or None
    except Exception:
        return None


def on_screen_context() -> str:
    """Best-effort description of what's frontmost: app name, and the URL + title
    if it's a browser (or the window title otherwise). Any piece that can't be
    read is simply omitted."""
    parts: list[str] = []
    app = _osa(
        'tell application "System Events" to get name of first application process whose frontmost is true'
    )
    if not app:
        return "(couldn't determine the frontmost app)"
    parts.append(f"Frontmost app: {app}")

    url = title = None
    if app in _SAFARI:
        url = _osa('tell application "Safari" to get URL of current tab of front window')
        title = _osa('tell application "Safari" to get name of current tab of front window')
    elif app in _CHROMIUM:
        url = _osa(f'tell application "{app}" to get URL of active tab of front window')
        title = _osa(f'tell application "{app}" to get title of active tab of front window')

    if not title:
        title = _osa(
            "tell application \"System Events\" to tell (first application process whose frontmost is true) "
            "to get title of front window"
        )
    if url:
        parts.append(f"Page URL: {url}")
    if title:
        parts.append(f"Window/tab title: {title}")
    return "; ".join(parts)


def capture_screen(region: str = "full") -> tuple[str | None, str | None]:
    """Capture the screen and return (base64_png, error). region='full' grabs
    the whole screen; anything else ('region'/'interactive'/'selection') brings
    up macOS's native drag-to-select crosshair. Exactly one of the pair is
    non-None."""
    region = (region or "full").strip().lower()
    interactive = region in ("region", "interactive", "selection", "part", "partial", "area")

    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        args = ["screencapture", "-x"]  # -x: silent (no shutter sound)
        if interactive:
            args = ["screencapture", "-i", "-x"]  # -i: interactive region/window selection
        args.append(path)
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return None, "error: screen capture timed out (the region selection wasn't completed)."

        if not os.path.exists(path) or os.path.getsize(path) == 0:
            stderr = (proc.stderr or "").strip().lower()
            if "could not create image" in stderr or "not authorized" in stderr:
                return None, (
                    "error: couldn't capture the screen — macOS needs Screen Recording permission. "
                    "Grant it to your terminal (or whatever runs aanya) in System Settings > Privacy "
                    "& Security > Screen Recording, then try again."
                )
            if interactive:
                return None, "cancelled: no region was selected (screen capture was dismissed)."
            return None, "error: screen capture produced no image."

        # Pixels are already on disk — flash NOW so the overlay is never in
        # the captured image. Best-effort; never fails the capture.
        try:
            from .flash import trigger_capture_flash

            trigger_capture_flash()
        except Exception:
            pass

        # Downscale in place so the payload/token cost stays reasonable.
        subprocess.run(
            ["sips", "-Z", str(_MAX_EDGE_PX), path], capture_output=True, timeout=20
        )
        with open(path, "rb") as f:
            return base64.b64encode(f.read()).decode("ascii"), None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


_LOOK_TIMEOUT_S = float(os.environ.get("AANYA_LOOK_TIMEOUT", "30") or 30)


def _complete_fast(messages, system):
    """Looking at an image is a few seconds of work. Ask for light reasoning
    (measured ~2x faster on the same answers) and give each request a short
    deadline, retrying once on a stall: a hung request used to hold a whole
    task for a minute or more per look."""
    from .providers import hints

    from .config import load_vision_provider

    provider = load_vision_provider()
    eff =hints.set_reasoning_effort(os.environ.get("AANYA_LOOK_EFFORT", "low") or None)
    last: Exception | None = None
    try:
        for _ in range(2):
            tok = hints.request_timeout.set(_LOOK_TIMEOUT_S)
            try:
                return provider.complete(messages, system=system)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if "timed out" not in str(exc).lower() and "timeout" not in type(exc).__name__.lower():
                    raise
            finally:
                hints.request_timeout.reset(tok)
        raise last  # type: ignore[misc]
    finally:
        hints.reset_reasoning_effort(eff)


def analyze(image_b64: str, question: str, context: str | None = None) -> str:
    """Ask a vision-capable model a question about a screenshot.

    Goes through ModelProvider (not a raw SDK call). Uses load_vision_provider()
    so the main agent can stay on a non-vision MODEL_PROVIDER (e.g. deepseek)
    while screenshots still route to openai/claude when those keys are present.
    """
    from .config import load_vision_provider
    from .providers.base import Message

    question = (question or "").strip() or "What is shown on my screen? Briefly describe it."
    ctx = context if context is not None else on_screen_context()
    prompt = f"On-screen context: {ctx}\n\nMy question: {question}"
    try:
        resp = _complete_fast(
            [Message(role="user", content=prompt, images=[image_b64])], _VISION_SYSTEM
        )
        return (resp.content or "").strip() or "(the model returned no answer)"
    except Exception as exc:
        return (
            f"error: couldn't analyze the screenshot ({exc}). This usually means no "
            "vision-capable provider is available — set VISION_PROVIDER/VISION_MODEL "
            "(openai or claude), or ensure OPENAI_API_KEY/OPENAI_MODEL or "
            "ANTHROPIC_API_KEY/ANTHROPIC_MODEL are set."
        )


def analyze_multi(images_b64: list[str], question: str, context: str | None = None) -> str | None:
    """Like ``analyze``, but for several already-captured images at once (a
    window frame plus an additive crop, or several window frames for a
    multi-window comparison). Used by ``screen_context.py`` — the images
    there are already held on the device/card, never a fresh capture.

    Returns ``None`` (not an error string) when there is nothing to send or
    the call fails, since the caller treats "no visual description" as a
    normal, expected outcome (fall back to text-only evidence) rather than a
    hard failure.
    """
    from .config import load_vision_provider
    from .providers.base import Message

    imgs = [i for i in (images_b64 or []) if i]
    if not imgs:
        return None
    question = (question or "").strip() or "What is shown here? Briefly describe it."
    prompt = f"On-screen context: {context}\n\nMy question: {question}" if context else question
    try:
        resp = _complete_fast([Message(role="user", content=prompt, images=imgs)], _VISION_SYSTEM)
        return (resp.content or "").strip() or None
    except Exception:
        return None


def capture_and_analyze(question: str, region: str = "full") -> str:
    """Full flow: capture -> gather context -> ask the vision model. Returns the
    answer, or an error/cancelled string."""
    image_b64, err = capture_screen(region)
    if err:
        return err
    return analyze(image_b64, question, on_screen_context())
