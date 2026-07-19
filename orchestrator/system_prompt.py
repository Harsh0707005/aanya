from pathlib import Path

_PROMPT_PATH = Path(__file__).parent / "prompts" / "system.md"


def load_system_prompt() -> str:
    return _PROMPT_PATH.read_text().strip()
