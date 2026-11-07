"""Send a real file back to the user in chat — a generated/edited PDF, an
image, a spreadsheet, any document — so they get an actual downloadable
attachment (like WhatsApp) instead of only a text description.

The file must already exist on disk (produced by run_shell/terminal/
cursor_agent/claude_code, or an uploaded attachment you edited in place) —
this tool doesn't generate content itself, it just hands off a finished file.
"""

from .. import outbound_files
from .base import Tool
from .registry import register


def _send_file(path: str, caption: str = "") -> str:
    path = (path or "").strip()
    if not path:
        return "error: 'path' is required — the file must already exist on disk."
    from .. import user_workspace

    resolved, err = user_workspace.confine(path)
    if err:
        return err
    try:
        meta = outbound_files.save_outbound(str(resolved))
    except outbound_files.OutboundFileError as exc:
        return f"error: {exc}"
    except Exception as exc:  # noqa: BLE001 — never let a bad path crash the run
        return f"error: could not send file: {exc}"

    size_kb = meta["size"] / 1024
    size_str = f"{size_kb:.0f} KB" if size_kb < 1024 else f"{size_kb / 1024:.1f} MB"
    note = f' Caption: "{caption.strip()}"' if caption.strip() else ""
    return (
        f"Attached {meta['filename']} ({size_str}) — the user will see it as a real, "
        f"downloadable file in chat once you finish your reply.{note} You do not need to "
        "also describe its contents in detail; a brief mention is enough."
    )


register(
    Tool(
        name="send_file",
        description=(
            "Attach a real file to your chat reply so the user gets an actual downloadable "
            "file (a PDF, image, document, spreadsheet, code file, anything) — like sharing "
            "a file over WhatsApp — instead of only describing it in text. Use this whenever "
            "you've produced or edited a file the user should be able to download: after "
            "generating a report/PDF, editing an uploaded document, creating an image, "
            "exporting data, etc. The file must already exist on disk at `path` (e.g. "
            "something run_shell/terminal/cursor_agent just wrote) — this tool only attaches "
            "an existing file, it doesn't create content itself. Works from both the "
            "foreground and a background task; multiple calls in one turn attach multiple "
            "files. Max 25 MB per file (videos and audio up to 1 GB). Images and videos "
            "made during this turn don't need it: name the file's full path in your answer "
            "(or create it with grok_image/grok_video) and it is shown in the chat "
            "automatically, so there's no need to also read the path out to the user."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute (or ~-relative) path to the existing file on disk to attach.",
                },
                "caption": {
                    "type": "string",
                    "description": "Optional short caption shown with the file (e.g. 'updated report').",
                },
            },
            "required": ["path"],
        },
        handler=_send_file,
    )
)
