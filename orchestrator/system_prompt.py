from pathlib import Path

from .utils.datetime_util import format_current_datetime_for_prompt

_PROMPTS_DIR = Path(__file__).parent / "prompts"
_BASE_PATH = _PROMPTS_DIR / "system.md"
_VOICE_ADDENDUM_PATH = _PROMPTS_DIR / "voice_addendum.md"
_MANAGER_ADDENDUM_PATH = _PROMPTS_DIR / "manager_addendum.md"


def load_system_prompt(
    voice: bool = False, manager: bool = False, include_datetime: bool = True
) -> str:
    """The prompt text. With `include_datetime=False` the current time is left
    out, so the result is byte-identical between calls.

    That matters for prompt caching. The timestamp used to be the FIRST thing
    in the prompt, and it carries microseconds — so the prefix changed on every
    single call and no provider could ever cache it. Measured on real runs
    before this: DeepSeek reported cache_hit=0 against ~13,800 prompt tokens
    every time, i.e. the whole fixed prompt was reprocessed and paid for on
    every question. Callers that want caching ask for the prompt without the
    timestamp and supply it separately, AFTER the cacheable part.
    """
    base = _BASE_PATH.read_text().strip()
    prompt = f"{format_current_datetime_for_prompt()}\n\n{base}" if include_datetime else base
    if voice:
        prompt = f"{prompt}\n\n{_VOICE_ADDENDUM_PATH.read_text().strip()}"
    # The manager addendum comes LAST so its dispatch policy sits closest to the
    # model's decision. Only the manager loop passes manager=True.
    if manager:
        prompt = f"{prompt}\n\n{_MANAGER_ADDENDUM_PATH.read_text().strip()}"
    return prompt
