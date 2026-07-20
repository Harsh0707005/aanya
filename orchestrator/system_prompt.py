from pathlib import Path

_PROMPTS_DIR = Path(__file__).parent / "prompts"
_BASE_PATH = _PROMPTS_DIR / "system.md"
_VOICE_ADDENDUM_PATH = _PROMPTS_DIR / "voice_addendum.md"


def load_system_prompt(voice: bool = False) -> str:
    base = _BASE_PATH.read_text().strip()
    if not voice:
        return base
    return f"{base}\n\n{_VOICE_ADDENDUM_PATH.read_text().strip()}"
