"""Make a picture from words, or change one the person already has.

One call, about 8 seconds and 2.5 US cents at the default setting. Pictures go
in the person's own folder and are shown in the chat by themselves (media_output).
Reference photos are read through user_workspace.confine, so on the shared
server nobody's request can reach a file outside their own folder.
"""

from __future__ import annotations

import base64
import os
import threading
import time
from pathlib import Path

from .. import user_workspace
from .base import Tool
from .registry import register

_MODEL = "gpt-image-2.6-flare"
_SHAPES = {"square": "1024x1024", "tall": "1024x1536", "wide": "1536x1024"}
_USD_PER_OUTPUT_TOKEN, _USD_PER_INPUT_TOKEN = 30 / 1e6, 8 / 1e6
_MAX_COUNT, _MAX_PHOTOS = 4, 6

# Pictures made today, per person. In memory: a restart forgiving a few is fine.
_made: dict[tuple[str, str], int] = {}
_lock = threading.Lock()


def _daily_cap() -> int:
    """No cap unless AANYA_IMAGES_PER_DAY is set to one."""
    try:
        return int(os.environ.get("AANYA_IMAGES_PER_DAY", "0"))
    except ValueError:
        return 0


def _claim(count: int) -> str | None:
    """Reserve `count` of today's pictures, or say why not. Only shared-server people are capped."""
    from .. import user_scope

    cap = _daily_cap()
    if cap <= 0 or not user_workspace.confined():
        return None
    key = (str(user_scope.effective_user_id()), time.strftime("%Y-%m-%d"))
    with _lock:
        if _made.get(key, 0) + count > cap:
            return f"error: that would pass today's {cap} pictures for this person. Tell them more can be made tomorrow."
        for old in [k for k in _made if k[1] != key[1]]:
            del _made[old]
        _made[key] = _made.get(key, 0) + count
    return None


def _why(exc: Exception) -> str:
    text = str(exc)
    if "moderation" in text or "safety" in text:
        return "error: the picture service declined this request as against its content rules. Say so plainly, and offer a version that would be fine."
    if getattr(exc, "status_code", None) in (401, 402, 403, 429) or "quota" in text or "billing" in text:
        return "error: the picture service is not available right now (account limit). A simple illustration can still be drawn with code in the workspace shell; a realistic photo cannot."
    return f"error: the picture could not be made: {text[:300]}"


def _make_image(prompt: str, images: list[str] | None = None, shape: str = "square", quality: str = "low",
                count: int = 1, filename: str | None = None, transparent: bool = False) -> str:
    prompt = (prompt or "").strip()
    if not prompt:
        return "error: say what the picture should show"
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        return "error: no picture service is set up here"
    size = _SHAPES.get(str(shape or "square").lower())
    if size is None:
        return f"error: shape must be one of {', '.join(_SHAPES)}"
    if quality not in ("low", "medium", "high"):
        return "error: quality must be low, medium or high"
    count = max(1, min(_MAX_COUNT, int(count or 1)))
    sources: list[Path] = []
    for raw in (images or [])[:_MAX_PHOTOS]:
        path, problem = user_workspace.confine(str(raw))
        if problem or path is None:
            return f"error: {problem or 'could not read ' + str(raw)}"
        if not path.is_file():
            return f"error: no picture at {raw}"
        sources.append(path)
    refused = _claim(count)
    if refused:
        return refused

    import openai

    client = openai.OpenAI(api_key=key, timeout=170, max_retries=1)
    options = {"model": _MODEL, "prompt": prompt, "size": size, "quality": quality, "n": count}
    if transparent:
        options["background"] = "transparent"
    try:
        if sources:
            handles = [p.open("rb") for p in sources]
            try:
                result = client.images.edit(image=handles if len(handles) > 1 else handles[0], **options)
            finally:
                for h in handles:
                    h.close()
        else:
            result = client.images.generate(**options)
    except Exception as exc:  # noqa: BLE001 — every failure is reported to the model in words
        return _why(exc)
    _meter(result)

    folder = user_workspace.subdir("out") if user_workspace.confined() else Path("~/Documents/aanya/media").expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    stem = "_".join((Path(filename or "").stem or " ".join(prompt.split()[:5])).split())
    saved = []
    for item in result.data or []:
        if item.b64_json:
            dest = user_workspace.unique_destination(folder, f"{stem[:60]}.png")
            dest.write_bytes(base64.b64decode(item.b64_json))
            saved.append(str(dest))
    if not saved:
        return "error: the picture service returned no picture"
    return ("Made and shown to the person in the chat (do not send it again or give its path):\n" + "\n".join(saved)
            + "\nTo change it, call make_image again with this file in `images`.")


def _meter(result) -> None:
    try:
        from .. import metering

        usage = result.usage
        cost = usage.output_tokens * _USD_PER_OUTPUT_TOKEN + usage.input_tokens * _USD_PER_INPUT_TOKEN
        metering.record_units("openai", _MODEL, "image", cost / metering.UNIT_PRICES["image"], what="pictures")
    except Exception:
        pass


register(Tool(
    name="make_image",
    description=(
        "Make a picture from a description, or change one they already have (a photo they sent, or one you made): "
        "a realistic photo, illustration, logo, poster, invitation art, sticker, product shot; turn their photo into a "
        "cartoon, change the background, remove something, combine people from several photos. Takes about 10 seconds and "
        "the result appears in the chat by itself. Write the prompt as a full description: subject, setting, style, "
        "light, colours, and any words to appear, in quotes. When changing a photo, say exactly what stays the same "
        "(faces, clothes, text). For charts, tables or an exact crop/resize/caption use the workspace shell instead."
    ),
    parameters={
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "What the picture shows, in full."},
            "images": {"type": "array", "items": {"type": "string"}, "description": "Paths of photos to change or use (their uploads are in files/)."},
            "shape": {"type": "string", "enum": list(_SHAPES), "description": "square (default), tall for phones and stories, wide for banners."},
            "quality": {"type": "string", "enum": ["low", "medium", "high"], "description": "low (default) is already very good; medium for small text or print, high only if asked."},
            "count": {"type": "integer", "description": "How many versions, 1 to 4. Default 1."},
            "filename": {"type": "string", "description": "Short name for the file."},
            "transparent": {"type": "boolean", "description": "Clear background, for logos and stickers."},
        },
        "required": ["prompt"],
    },
    handler=_make_image,
    media_output=True,
    aliases={"description": "prompt", "image": "images", "n": "count", "size": "shape"},
    plain_name="her picture tool",
))
