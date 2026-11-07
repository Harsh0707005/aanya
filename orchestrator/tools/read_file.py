from pathlib import Path

from .base import Tool
from .registry import register

_MAX_CHARS = 20_000


def _read_file(path: str) -> str:
    from .. import user_workspace

    p, err = user_workspace.confine(path)
    if err:
        return err
    if p is None or not p.is_file():
        return f"error: no such file: {path}"

    text = p.read_text(errors="replace")
    if len(text) > _MAX_CHARS:
        text = text[:_MAX_CHARS] + f"\n... [truncated, {len(text) - _MAX_CHARS} more characters]"
    return text


register(
    Tool(
        name="read_file",
        aliases={'file_path': 'path', 'filepath': 'path', 'file': 'path'},
        description="Read the contents of a text file at the given path on the local filesystem.",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute or ~-relative path to the file to read.",
                },
            },
            "required": ["path"],
        },
        handler=_read_file,
    )
)
