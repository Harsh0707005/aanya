from ..vision import capture_and_analyze
from .base import Tool
from .registry import register

# Words that signal the user genuinely wants to hand-select a part of the
# screen. If region='region' is requested but the question shows no such
# intent, we fall back to a full capture — a safety net so a stray region
# choice never pops the disruptive crosshair on a plain "what is this".
_SELECT_INTENT = (
    "select", "selection", "highlight", "draw a box", "draw box", "crop",
    "this part", "this area", "this region", "this section", "just this",
    "only this", "point at", "point to", "box around", "let me choose",
    "let me pick", "i'll select", "i will select", "mark",
)


def effective_region(question: str = "", region: str = "full") -> str:
    """The region a screen_capture call should actually use.

    Kept in ONE place because two paths need the identical safety net: the
    local handler (brain on the Mac) and the device executor
    (``device_exec.execute_screen_capture``, brain on the server, capture on
    the Mac). A region other than 'full' is honoured only when the question
    shows the user genuinely asked to select something — otherwise it is
    downgraded to a full capture, so a stray region choice never pops the
    disruptive crosshair on a plain "what is this"."""
    region = (region or "full").strip().lower()
    if region != "full":
        q = (question or "").lower()
        if not any(kw in q for kw in _SELECT_INTENT):
            # Model asked for a region without the user actually asking to
            # select one — don't interrupt them with the crosshair.
            region = "full"
    return region


def _screen_capture(question: str = "", region: str = "full") -> str:
    return capture_and_analyze(question=question, region=effective_region(question, region))


register(
    Tool(
        name="screen_capture",
        description=(
            "See the user's Mac screen and answer a question about what's on it. Use this whenever "
            "the user refers to something they're looking at — 'what does this mean', 'what's this "
            "error on my screen', 'what's this app', 'read this to me', 'what does this say where my "
            "cursor is' — anything that needs eyes on the current screen. It captures the screen "
            "(and the frontmost app + page URL as context), sends it to a vision model with the "
            "user's question, and returns the answer. "
            "ALMOST ALWAYS use region='full' (the default): it captures the whole screen instantly "
            "with no interruption to the user. ONLY use region='region' when the user EXPLICITLY asks "
            "to select or point at a specific part of the screen (e.g. 'let me select an area', 'just "
            "this part', 'I'll draw a box around it') — because region='region' interrupts them with a "
            "native crosshair they have to drag, which is disruptive if they didn't ask for it. A "
            "general question like 'what is this on my screen' or 'explain these two things' is NOT a "
            "request to select a region — capture full and answer. When in doubt, use full. "
            "Requires macOS Screen Recording permission (the OS prompts once)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "What the user wants to know about the screen, in their own words (e.g. 'what does this error mean', 'what is this app'). If they just said 'what's this', pass that.",
                },
                "region": {
                    "type": "string",
                    "enum": ["full", "region"],
                    "description": "Defaults to 'full' (whole screen, instant, no interruption) — use this for essentially every request. Use 'region' ONLY when the user explicitly asked to select/point at a specific part; it pops a native drag-to-select crosshair that interrupts them, so never choose it on your own for a general 'what is this' question.",
                },
            },
            "required": ["question"],
        },
        handler=_screen_capture,
        # Not concurrency-safe: drives one exclusive resource (the screen / an interactive selector).
        parallel_safe=False,
        # Captures the user's Mac screen — meaningless on the server. Refused
        # (not silently skipped) when the brain is remote and no device is
        # connected; on a Mac, behaviour is unchanged.
        runs_on="device",
        bridgeable=False,
    )
)
