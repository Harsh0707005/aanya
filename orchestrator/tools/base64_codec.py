import base64
import binascii

from .base import Tool
from .registry import register


def _base64_codec(operation: str, text: str) -> str:
    try:
        if operation == "encode":
            return base64.b64encode(text.encode("utf-8")).decode("ascii")

        if operation == "decode":
            if "-" in text or "_" in text:
                return (
                    "ERROR: invalid base64 input - URL-safe characters "
                    "('-' or '_') are not supported; use standard base64 only"
                )
            try:
                raw = base64.b64decode(text, validate=True)
            except (binascii.Error, ValueError) as exc:
                return f"ERROR: invalid base64 input - {exc}"
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                return f"binary (hex): {raw.hex()}"

        return "ERROR: invalid operation - must be 'encode' or 'decode'"
    except Exception as exc:
        return f"ERROR: {exc}"


# Minimal self-test at registration time.
assert _base64_codec(operation="encode", text="hello") == "aGVsbG8="
assert _base64_codec(operation="decode", text="aGVsbG8=") == "hello"

register(
    Tool(
        name="base64_codec",
        description=(
            "A reusable CLI-style tool to encode and decode Base64. Use it whenever you need "
            "to convert plain text to Base64 or decode Base64 into text. Supports standard "
            "base64 (RFC 4648) with padding. Returns clear success or error messages and "
            "handles empty strings."
        ),
        parameters={
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "description": "One of exactly 'encode' or 'decode' (case-sensitive).",
                },
                "text": {
                    "type": "string",
                    "description": (
                        "The input text to encode or decode. For decode, this is the Base64 input."
                    ),
                },
            },
            "required": ["operation", "text"],
        },
        handler=_base64_codec,
    )
)
