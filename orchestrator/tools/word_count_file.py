from pathlib import Path

from .base import Tool
from .registry import register


def _word_count_file(path: str) -> str:
    try:
        p = Path(path).expanduser()

        if p.is_dir():
            return f"Error: {path} is a directory, not a file"
        if not p.is_file():
            return f"Error: file not found: {path}"

        content = p.read_text(encoding="utf-8", errors="replace")
        line_count = len(content.splitlines())
        word_count = len(content.split())
        char_count = len(content)

        return f"{path}: {line_count} lines, {word_count} words, {char_count} characters"
    except Exception as exc:
        return f"Error: {exc}"


register(
    Tool(
        name="word_count_file",
        description=(
            "Counts words (and optionally lines/characters) in a text file on the "
            "local filesystem. Use whenever the user wants to know how many words "
            "are in a given file, or wants basic text stats (lines, words, characters) "
            "for a file. Takes a file path."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute or ~-relative path to the text file to count.",
                },
            },
            "required": ["path"],
        },
        handler=_word_count_file,
    )
)
