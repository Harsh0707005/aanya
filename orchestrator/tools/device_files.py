"""Move files between the person's own computer and their workspace on the
server.

The coding agents and file tools run on the server, in the person's
workspace folder (user_workspace.py). A file that exists only on their Mac
has to come over first; a finished result sometimes has to land back on
their disk rather than only in the chat. Two tools, both routed to the
person's device over the desktop app's link (runs_on="device"):

  fetch_from_device(path)        their computer  -> workspace/files/
  save_to_device(path, dest?)    workspace file  -> their computer (~/Downloads)

The real work is in device_exec.execute_fetch_from_device / execute_save_to_
device, which finish the call on the brain side (write the bytes into the
workspace; register the outbound file). The handlers below run only when
the brain IS the person's machine (dev): then the file is already here.

The desktop side is desktop/lib/device-files.js: a small file goes over the
link inline (base64); a large one is uploaded through the app's own
authenticated POST /upload and referenced by id. A fetch is capped at
200 MB; nothing is ever read from the device without a path the model named.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from .base import Tool
from .registry import register

MAX_FETCH_BYTES = 200 * 1024 * 1024
INLINE_LIMIT_BYTES = 8 * 1024 * 1024


def _fetch_from_device(path: str) -> str:
    """Brain == the person's machine: nothing to transfer."""
    from .. import user_workspace

    p, err = user_workspace.confine(path)
    if err:
        return err
    if p is None or not p.is_file():
        return f"error: no such file on this computer: {path}"
    return (
        f"This file is already on this computer at {p} — the brain runs here, so there is "
        "nothing to fetch. Use that path directly."
    )


def _save_to_device(path: str, destination: str | None = None) -> str:
    from .. import user_workspace

    src, err = user_workspace.confine(path)
    if err:
        return err
    if src is None or not src.is_file():
        return f"error: no such file: {path}"
    dest_raw = (destination or "").strip()
    dest = Path(dest_raw).expanduser() if dest_raw else Path.home() / "Downloads"
    if dest.is_dir() or not dest.suffix:
        dest = user_workspace.unique_destination(dest, src.name)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.resolve() != dest.resolve():
            shutil.copyfile(src, dest)
    except OSError as exc:
        return f"error: could not save {src.name}: {exc}"
    return f"Saved {src.name} to {dest} on this computer."


register(
    Tool(
        name="fetch_from_device",
        aliases={"file": "path", "file_path": "path", "source": "path"},
        description=(
            "Bring a file from the person's own computer into your working folder on the server "
            "(files/), so a coding agent or a file tool can work on it. Use it when the person "
            "refers to a file on their Mac — 'the PDF on my desktop', 'my resume in Downloads' — "
            "and you need its contents or want to change it. Give the full path on THEIR computer "
            "(~ is their home). Returns the path the copy now has in your working folder. Up to "
            "200 MB. If the brain is running on that same computer, it tells you the file is "
            "already here."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Full path of the file on the person's computer (e.g. ~/Desktop/report.pdf).",
                },
            },
            "required": ["path"],
        },
        handler=_fetch_from_device,
        runs_on="device",
        parallel_safe=True,
    )
)

register(
    Tool(
        name="save_to_device",
        aliases={"file": "path", "file_path": "path", "source": "path", "dest": "destination", "to": "destination"},
        description=(
            "Write a finished file from your working folder onto the person's own computer "
            "(default: their Downloads folder) and also attach it to the chat. Use it when they "
            "want the result on their disk — 'put it on my desktop', 'save it next to the "
            "original' — rather than only in the conversation (for that, send_file is enough). "
            "`destination` may be a folder or a full path on THEIR computer; an existing name is "
            "never overwritten."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "The file in your working folder to send."},
                "destination": {
                    "type": "string",
                    "description": "Folder or full path on the person's computer (~ is their home). Default: ~/Downloads.",
                },
            },
            "required": ["path"],
        },
        handler=_save_to_device,
        runs_on="device",
        parallel_safe=False,
    )
)
