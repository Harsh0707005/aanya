from pathlib import Path

from .utils.datetime_util import format_current_datetime_for_prompt

_PROMPTS_DIR = Path(__file__).parent / "prompts"
_BASE_PATH = _PROMPTS_DIR / "system.md"
_VOICE_ADDENDUM_PATH = _PROMPTS_DIR / "voice_addendum.md"
_MANAGER_ADDENDUM_PATH = _PROMPTS_DIR / "manager_addendum.md"
_WRITING_STYLE_PATH = _PROMPTS_DIR / "writing_style.md"


def _writing_style_on() -> bool:
    import os

    return (os.environ.get("AANYA_WRITING_STYLE") or "1").strip().lower() not in ("0", "off", "false", "no")


def project_root() -> str:
    """The checkout this code runs from (the `orchestrator` package's parent)."""
    return str(Path(__file__).resolve().parent.parent)


def load_stable_system_prompt(voice: bool = False, manager: bool = False) -> str:
    """The part of the system prompt that is byte-identical from one request
    to the next for a given mode (voice / manager) — the base prompt and its
    addenda, and NOTHING that changes per request (no clock, no memories).

    Keeping this text stable, and FIRST, is what lets every provider's prompt
    cache hit on it. DeepSeek/OpenAI/Gemini cache the longest identical
    request prefix; Anthropic caches up to an explicit breakpoint. A single
    changed byte near the front — the old microsecond timestamp — invalidated
    ~15k tokens of prompt plus every tool schema on every single call. The
    clock and the per-request context now travel in the request message
    instead (see core.run / datetime_block)."""
    prompt = _BASE_PATH.read_text().strip()
    # The base prompt names where aanya's own source lives (for self-
    # maintenance through a coding agent). It is THIS checkout, wherever that
    # is — never a literal path: a hardcoded owner path leaked the owner's
    # username to every user, and a model that read it signed a stranger's
    # email with the owner's name. Constant per process, so the cached prefix
    # is unaffected.
    prompt = prompt.replace("{{PROJECT_ROOT}}", project_root())
    # How she writes (prompts/writing_style.md): the habits that make prose
    # read as machine-written, and what to do instead. Stable text, so it sits
    # in the cached prefix. AANYA_WRITING_STYLE=0 leaves it out.
    if _writing_style_on():
        prompt = f"{prompt}\n\n{_WRITING_STYLE_PATH.read_text(encoding='utf-8').strip()}"
    if voice:
        prompt = f"{prompt}\n\n{_VOICE_ADDENDUM_PATH.read_text().strip()}"
    # The manager addendum comes LAST so its dispatch policy sits closest to the
    # model's decision. Only the manager loop passes manager=True.
    if manager:
        prompt = f"{prompt}\n\n{_MANAGER_ADDENDUM_PATH.read_text().strip()}"
    return prompt


def datetime_block() -> str:
    """The current local date/time line. Per request, so it belongs at the
    END of whatever it is appended to — never at the front of a cached prefix."""
    return format_current_datetime_for_prompt()


def load_system_prompt(voice: bool = False, manager: bool = False) -> str:
    """Stable prompt + the current date/time, clock LAST.

    core.run does not use this (it keeps the clock out of the system message
    entirely); it stays as the one-call convenience for tools, tests and any
    caller that just wants "the prompt, with the time in it"."""
    return f"{load_stable_system_prompt(voice=voice, manager=manager)}\n\n{datetime_block()}"


def everyday_user_addendum() -> str:
    """Plain-language rules for anyone who is not the owner (non-technical users)."""
    return (Path(__file__).parent / "prompts" / "everyday_user_addendum.md").read_text(encoding="utf-8").strip()


def production_addendum() -> str:
    """The shared-server instructions appended for non-owner users in
    production (see tools/policy.py). Read per call; the file is tiny."""
    return (Path(__file__).parent / "prompts" / "production_addendum.md").read_text(encoding="utf-8").strip()


def whatsapp_addendum() -> str:
    """Channel guidance appended when a turn is handled over WhatsApp (source
    starts with ``whatsapp``): write for a chat message, and connect the
    person's apps via links / an API key they send back. Read per call."""
    return (Path(__file__).parent / "prompts" / "whatsapp_addendum.md").read_text(encoding="utf-8").strip()
