from pathlib import Path

from .utils.datetime_util import format_current_datetime_for_prompt

_PROMPTS_DIR = Path(__file__).parent / "prompts"
_BASE_PATH = _PROMPTS_DIR / "system.md"
_VOICE_ADDENDUM_PATH = _PROMPTS_DIR / "voice_addendum.md"


def load_system_prompt(voice: bool = False) -> str:
    base = _BASE_PATH.read_text().strip()
    datetime_context = format_current_datetime_for_prompt()
    prompt = f"{datetime_context}\n\n{base}"
    if not voice:
        return prompt
    return f"{prompt}\n\n{_VOICE_ADDENDUM_PATH.read_text().strip()}"
