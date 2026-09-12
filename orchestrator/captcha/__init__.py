"""Free, vision-based CAPTCHA solving for aanya's own automation browser.

Two classes of challenge are handled:
  - Class 1 (static): image grids / single-image / text challenges, solved by
    reading the challenge canvas, asking a vision model for its structure,
    drawing a numbered overlay, and asking vision which numbered cells match
    the instruction.
  - Class 2 (animated/temporal): "click the one who moves fastest/highest/
    differently" challenges, solved primarily with classical computer-vision
    motion tracking (background subtraction -> connected components ->
    cross-frame linking), with a vision model used only as a tie-breaker
    when the CV signal is ambiguous.

Every image analysis call goes through `orchestrator.vision.analyze()` (the
project's one and only vision entry point) — never a raw provider SDK call,
and never a paid CAPTCHA-solving service. See docs/captcha.md for the full
design, the verified hCaptcha mechanics this was built against, and the
human-in-the-loop fallback.

Scope: Harsh's own automation browser (orchestrator/tools/browser_mcp.py)
and his own accounts only.
"""
