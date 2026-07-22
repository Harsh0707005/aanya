from pathlib import Path

from .utils.datetime_util import format_current_datetime_for_prompt

_PROMPTS_DIR = Path(__file__).parent / "prompts"
_BASE_PATH = _PROMPTS_DIR / "system.md"
_VOICE_ADDENDUM_PATH = _PROMPTS_DIR / "voice_addendum.md"
_MANAGER_ADDENDUM_PATH = _PROMPTS_DIR / "manager_addendum.md"


def load_system_prompt(voice: bool = False, manager: bool = False) -> str:
    base = _BASE_PATH.read_text().strip()
    datetime_context = format_current_datetime_for_prompt()
    prompt = f"{datetime_context}\n\n{base}"
    if voice:
        prompt = f"{prompt}\n\n{_VOICE_ADDENDUM_PATH.read_text().strip()}"
    # The manager addendum comes LAST so its dispatch policy sits closest to the
    # model's decision. Only the manager loop passes manager=True.
    if manager:
        prompt = f"{prompt}\n\n{_MANAGER_ADDENDUM_PATH.read_text().strip()}"
    return prompt
