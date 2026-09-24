"""Solve visual CAPTCHAs (hCaptcha; reCAPTCHA is detected but not yet
solved) in aanya's own automation browser, using a free vision-based
pipeline — no paid CAPTCHA-solving service is ever used (see
docs/captcha.md). Handles both static grid/single-image challenges and
animated/temporal ones. Bounded: a few attempts and roughly 90 seconds; if
it can't confidently solve it in that budget it stops and reports
`needs_human: ...` instead of guessing or looping.

Scope: Harsh's OWN automation browser (orchestrator/tools/browser_mcp.py)
and his own accounts only.
"""
from __future__ import annotations

from ..captcha import solve as _solve
from . import browser_mcp
from .base import Tool
from .registry import register

_VALID_ACTIONS = frozenset({"detect", "solve", "status", "wait_for_human"})


def _captcha(
    action: str = "solve",
    url_substr: str = "hcaptcha",
    instruction_hint: str | None = None,
    max_attempts: int | None = None,
    wall_clock_budget: float | None = None,
    timeout_seconds: float | None = None,
) -> str:
    # This tool drives the automation browser over its own CDP connection
    # (orchestrator/captcha/cdp.py), not through browser_mcp — so the
    # "no browser on the server" rule has to be applied here too. On a remote
    # brain the browser belongs to the user's Mac and there is no device path
    # for this pipeline yet: refuse loudly rather than probe the server's
    # localhost. (A Mac brain is unaffected: this returns None.)
    refusal = browser_mcp.server_browser_refusal()
    if refusal:
        return refusal

    action = (action or "solve").strip().lower()
    if action not in _VALID_ACTIONS:
        return f"error: unknown action '{action}'. Valid actions: {', '.join(sorted(_VALID_ACTIONS))}"

    url_substr = (url_substr or "hcaptcha").strip() or "hcaptcha"

    if action in ("detect", "status"):
        return _solve.status_text(url_substr=url_substr)

    if action == "wait_for_human":
        return _solve.wait_for_human(url_substr=url_substr, timeout_seconds=timeout_seconds or 120.0)

    # action == "solve"
    kwargs: dict = {}
    if max_attempts is not None:
        kwargs["max_attempts"] = max_attempts
    if wall_clock_budget is not None:
        kwargs["wall_clock_budget"] = wall_clock_budget
    return _solve.solve(url_substr=url_substr, instruction_hint=instruction_hint, **kwargs)


register(
    Tool(
        name="captcha_solve",
        description=(
            "Detect and solve a visual CAPTCHA (hCaptcha; reCAPTCHA is detected but not yet "
            "solved) on the page currently open in aanya's own automation browser, using a "
            "free vision-based pipeline — no paid CAPTCHA-solving service is ever used. Handles "
            "both static grid/image challenges and animated/temporal ones (e.g. 'click the "
            "character who moves fastest'). Bounded: at most a few attempts and roughly 90 "
            "seconds — if it can't solve it confidently in that budget it stops and reports "
            "`needs_human: ...` telling you to have the user finish it themselves in that "
            "browser window, rather than guessing or looping forever. "
            "Actions: `solve` (do it, default), `detect`/`status` (report current state — is a "
            "captcha present, is it already solved — without clicking anything), "
            "`wait_for_human` (poll for up to `timeout_seconds` for a human to finish solving it "
            "themselves, then return — use this right after telling the user to solve it "
            "themselves, so you can resume automatically once they do). "
            "Scope: this only ever acts in aanya's own automation browser and accounts."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": sorted(_VALID_ACTIONS),
                    "description": "What to do. Default 'solve'.",
                },
                "url_substr": {
                    "type": "string",
                    "description": (
                        "Substring matching the target page's URL, to find it among tabs open "
                        "in the automation browser. Default 'hcaptcha'."
                    ),
                },
                "instruction_hint": {
                    "type": "string",
                    "description": (
                        "Optional extra context about what the challenge is asking for, if you "
                        "already know it — the tool also reads the challenge's own on-page "
                        "instruction text automatically, so this is only a fallback."
                    ),
                },
                "max_attempts": {
                    "type": "integer",
                    "description": "Cap on solve attempts for a `solve` call (default 3, max 5).",
                },
                "wall_clock_budget": {
                    "type": "number",
                    "description": "Overall time budget in seconds for a `solve` call (default ~90, max 180).",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "For `wait_for_human`: how long to wait for the human to finish (default 120, max 600).",
                },
            },
            "required": [],
        },
        handler=_captcha,
        parallel_safe=False,
        family="browser",
    )
)


def _cli() -> None:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m orchestrator.tools.captcha")
    parser.add_argument("action", choices=sorted(_VALID_ACTIONS), nargs="?", default="solve")
    parser.add_argument("--url", dest="url_substr", default="hcaptcha")
    parser.add_argument("--hint", dest="instruction_hint", default=None)
    parser.add_argument("--max-attempts", type=int, default=None)
    parser.add_argument("--budget", dest="wall_clock_budget", type=float, default=None)
    parser.add_argument("--timeout", dest="timeout_seconds", type=float, default=None)
    args = parser.parse_args()
    result = _captcha(
        action=args.action,
        url_substr=args.url_substr,
        instruction_hint=args.instruction_hint,
        max_attempts=args.max_attempts,
        wall_clock_budget=args.wall_clock_budget,
        timeout_seconds=args.timeout_seconds,
    )
    print(result)


if __name__ == "__main__":
    _cli()
