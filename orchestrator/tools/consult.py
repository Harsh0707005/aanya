"""Consult other LLMs when aanya is genuinely stuck — a second (third,
fourth) opinion from every configured model provider, in parallel.

Goes entirely through the existing model-agnostic ModelProvider interface
(see CLAUDE.md's "Model-agnostic core") — no per-provider code here at all.
`config._PROVIDERS` is the same registry `load_provider()` already uses; this
just fans out across every entry in it instead of picking one, so adding a
fourth provider to this project makes it available to consult() for free,
with zero changes to this file.
"""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError

from ..config import _PROVIDERS
from ..providers.base import Message
from .base import Tool
from .registry import register

# Generous — a consultation is a deliberate, infrequent escalation (see the
# tool's description), not something on the latency-sensitive common path, so
# it can afford to wait for a slower model rather than cut it off early.
_TIMEOUT_SECONDS = 120

_CONSULT_SYSTEM_PROMPT = (
    "You are being consulted by another AI assistant that is genuinely stuck on a problem "
    "after multiple real attempts of its own. Give your best independent assessment: a "
    "concrete diagnosis of what is likely actually wrong, and a specific, actionable next "
    "step or solution to try — not a generic checklist or a request for more information. "
    "Be direct and concise. This is expert-to-expert advice for the assistant, not a reply "
    "meant for an end user."
)


def _build_prompt(situation: str, problem: str, goal: str, attempted: str) -> str:
    parts = [
        f"SITUATION:\n{situation}",
        f"PROBLEM (what's stuck):\n{problem}",
        f"GOAL (what a solution needs to achieve):\n{goal}",
    ]
    if attempted:
        parts.append(f"ALREADY TRIED, and how each attempt failed:\n{attempted}")
    return "\n\n".join(parts)


def _ask_one(provider_cls, prompt: str) -> tuple[bool, str]:
    """Returns (was_configured, text). was_configured=False only means this
    provider has no API key set — never treated as an error, since consulting
    "whichever providers happen to be configured" is the whole point; a call
    that WAS attempted but failed (network, rate limit, ...) still counts as
    configured, since that's a different, worth-surfacing kind of failure."""
    try:
        provider = provider_cls()
    except Exception as exc:
        return False, f"(not consulted — not configured: {exc})"
    try:
        response = provider.complete(
            messages=[Message(role="user", content=prompt)],
            system=_CONSULT_SYSTEM_PROMPT,
        )
        return True, f"[{type(provider).__name__}, model={response.model}]\n{response.content}"
    except Exception as exc:
        return True, f"(consultation call failed: {exc})"


def _consult(situation: str, problem: str, goal: str, attempted: str = "", providers=None) -> str:
    situation = (situation or "").strip()
    problem = (problem or "").strip()
    goal = (goal or "").strip()
    if not situation or not problem or not goal:
        return "error: 'situation', 'problem', and 'goal' are all required"

    # `is None` deliberately, not truthiness — an empty LIST was explicitly
    # given (a likely mistake) and must error, not silently fall through to
    # "consult everyone" the way `providers or list(_PROVIDERS)` would (an
    # empty list is falsy in Python, so that shorter-looking form would have
    # made this check unreachable — caught by a test, not by inspection).
    if providers is None:
        wanted = list(_PROVIDERS)
    else:
        wanted = list(dict.fromkeys(providers))
        if not wanted:
            return "error: 'providers' was given but empty — omit it to consult everyone available"

    unknown = [p for p in wanted if p not in _PROVIDERS]
    if unknown:
        return (
            f"error: unknown provider(s) {', '.join(unknown)} — available: "
            f"{', '.join(_PROVIDERS)}"
        )

    prompt = _build_prompt(situation, problem, goal, attempted)
    sections: list[str] = []
    any_configured = False

    # Deliberately NOT a `with ThreadPoolExecutor(...) as pool:` block — that
    # would call shutdown(wait=True) on exit, which BLOCKS until every
    # submitted thread finishes regardless of the per-future timeout below,
    # defeating the entire point of skipping a slow provider (confirmed: a
    # future.result(timeout=0.3) that correctly raises in 0.3s still left the
    # surrounding `with` block hanging for the full 3s the thread actually
    # took). shutdown(wait=False) lets a stuck provider's own SDK client keep
    # running in the background until IT eventually times out, without ever
    # holding up the answer this tool actually returns.
    pool = ThreadPoolExecutor(max_workers=len(wanted))
    try:
        futures = [(name, pool.submit(_ask_one, _PROVIDERS[name], prompt)) for name in wanted]
        for name, future in futures:
            try:
                configured, text = future.result(timeout=_TIMEOUT_SECONDS)
            except FuturesTimeoutError:
                configured, text = True, f"(no response within {_TIMEOUT_SECONDS}s — skipped)"
            except Exception as exc:  # a bug in a provider adapter must not lose the others
                configured, text = True, f"(consultation failed unexpectedly: {exc})"
            any_configured = any_configured or configured
            sections.append(f"=== {name} ===\n{text}")
    finally:
        pool.shutdown(wait=False)

    if not any_configured:
        return "error: no model provider is configured (check API keys in .env) — nothing to consult"

    return (
        f"Consultation results ({len(wanted)} provider(s) asked):\n\n"
        + "\n\n".join(sections)
    )


register(Tool(
    name="consult",
    description=(
        "Get independent opinions from OTHER AI model providers, all in parallel, when you are "
        "genuinely stuck — the same approach has failed repeatedly after real attempts and "
        "you're not making progress. Not a first resort, and not for routine questions: use it "
        "the way a person calls in outside expertise after their own attempts keep failing, not "
        "before trying anything. Explain the full situation, the specific problem, the goal, and "
        "what you've already tried and how it failed — the more concrete detail, the more useful "
        "the advice. You get back each provider's independent take; read all of them and DECIDE "
        "for yourself what to do next — try the most promising suggestion, try more than one if "
        "that's reasonable, or synthesize across them. If every consultation is also unhelpful, "
        "that's real evidence this isn't achievable right now — report the limitation honestly "
        "rather than continuing to grind."
    ),
    parameters={
        "type": "object",
        "properties": {
            "situation": {
                "type": "string",
                "description": "The full context — what you're working on, the environment, relevant constraints. Enough that someone with no other context could understand what's going on.",
            },
            "problem": {
                "type": "string",
                "description": "The specific thing that's stuck or failing right now.",
            },
            "goal": {
                "type": "string",
                "description": "What a successful solution needs to actually achieve.",
            },
            "attempted": {
                "type": "string",
                "description": "What you've already tried, and specifically how each attempt failed. Strongly recommended — without it, the advice you get back may just repeat something you've already ruled out.",
            },
            "providers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional: consult only these providers by name instead of everyone configured (e.g. ['claude', 'openai']). Leave empty/omitted to ask every configured provider.",
            },
        },
        "required": ["situation", "problem", "goal"],
    },
    handler=_consult,
))
