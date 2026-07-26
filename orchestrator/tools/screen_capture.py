from ..vision import capture_and_analyze
from .base import Tool
from .registry import register


def _screen_capture(question: str = "", region: str = "full") -> str:
    return capture_and_analyze(question=question, region=region)


register(
    Tool(
        name="screen_capture",
        description=(
            "See the user's Mac screen and answer a question about what's on it. Use this whenever "
            "the user refers to something they're looking at — 'what does this mean', 'what's this "
            "error on my screen', 'what's this app', 'read this to me', 'what does this say where my "
            "cursor is' — anything that needs eyes on the current screen. It captures the screen "
            "(and the frontmost app + page URL as context), sends it to a vision model with the "
            "user's question, and returns the answer. Set region='full' (default) for the whole "
            "screen, or region='region' to let the USER drag-select a specific part first (a native "
            "macOS crosshair appears — use this when they want to point at one specific thing). "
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
                    "description": "'full' captures the whole screen. 'region' brings up a native drag-to-select crosshair so the user picks a specific part first — use it when they want to point at one specific thing.",
                },
            },
            "required": ["question"],
        },
        handler=_screen_capture,
    )
)
