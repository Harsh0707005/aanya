"""Read an export file into plain documents.

A document is {"kind": "stated" | "chat", "title": str, "at": datetime | None,
"text": str}:

  stated  something already written down about the person: custom
          instructions, saved memories, a project's instructions, or the answer
          to our transfer prompt
  chat    one conversation: what the PERSON said, with a short clip of each
          reply kept only so their words make sense ("yes, go with the second
          one"). Facts about them come from their own words.

Formats read: a ChatGPT export (zip or its conversations.json), a Claude export
(zip, or conversations.json / projects.json / memories.json), and plain text or
Markdown. The format is recognised from the content, not the file name, so a
file uploaded under the wrong card still reads correctly.

conversations.json can be hundreds of megabytes, so it is read one conversation
at a time (iter_json_array) and never loaded whole.
"""
from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

_MSG_CHARS = 1200       # one message of the person's
_REPLY_CHARS = 260      # the clip kept of each reply, for context only
_CHAT_CHARS = 7000      # one conversation's worth
_READ = 1 << 20


def iter_json_array(fh, chunk: int = _READ) -> Iterator:
    """Yield the items of a top-level JSON array from a text file object,
    without holding the whole file. A top-level object is yielded as one item."""
    dec = json.JSONDecoder()
    buf = ""
    eof = False

    def fill() -> bool:
        nonlocal buf, eof
        if eof:
            return False
        more = fh.read(chunk)
        if not more:
            eof = True
            return False
        buf += more
        return True

    while not buf.strip():
        if not fill():
            return
    buf = buf.lstrip()
    if buf[0] != "[":
        while fill():
            pass
        yield json.loads(buf)
        return
    buf = buf[1:]
    while True:
        buf = buf.lstrip(" \t\r\n,")
        while not buf:
            if not fill():
                return
            buf = buf.lstrip(" \t\r\n,")
        if buf[0] == "]":
            return
        try:
            obj, end = dec.raw_decode(buf)
        except json.JSONDecodeError:
            if not fill():
                raise
            continue
        # A scalar that ends exactly at the buffer edge may be cut short
        # ("12" of "123"); objects and strings carry their own terminator.
        if end == len(buf) and not isinstance(obj, (dict, list, str)) and fill():
            continue
        buf = buf[end:]
        yield obj


def _when(value) -> datetime | None:
    try:
        if isinstance(value, (int, float)) and value > 0:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        if isinstance(value, str) and value:
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _join(turns: list[tuple[str, str]]) -> str:
    """turns: (role, text) in order, role "user" or "assistant". Returns ""
    when the person said too little to learn anything from."""
    out, used, theirs = [], 0, 0
    for role, m in turns:
        m = " ".join((m or "").split())
        if len(m) < 2:
            continue
        if role == "user":
            m = m[:_MSG_CHARS]
            theirs += len(m)
            line = "User: " + m
        else:
            line = "Assistant: " + m[:_REPLY_CHARS] + ("…" if len(m) > _REPLY_CHARS else "")
        if used + len(line) > _CHAT_CHARS:
            break
        out.append(line)
        used += len(line)
    while out and out[-1].startswith("Assistant: "):
        out.pop()
    return "\n".join(out) if theirs >= 40 else ""


def _strings(node, out: list[str], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(node, str):
        if len(node.strip()) >= 12:
            out.append(node.strip())
    elif isinstance(node, dict):
        for k, v in node.items():
            if k in ("uuid", "id", "account", "created_at", "updated_at"):
                continue
            _strings(v, out, depth + 1)
    elif isinstance(node, list):
        for v in node:
            _strings(v, out, depth + 1)


def _chatgpt(conv: dict, seen: set[str]) -> Iterator[dict]:
    at = _when(conv.get("update_time") or conv.get("create_time"))
    title = str(conv.get("title") or "")
    said: list[tuple[float, str, str]] = []
    for node in (conv.get("mapping") or {}).values():
        msg = (node or {}).get("message") or {}
        content = msg.get("content") or {}
        role = ((msg.get("author") or {}).get("role")) or ""
        # Custom instructions ride along on every conversation.
        if content.get("content_type") == "user_editable_context":
            for key in ("user_profile", "user_instructions"):
                text = str(content.get(key) or "").strip()
                if len(text) > 20 and text not in seen:
                    seen.add(text)
                    yield {"kind": "stated", "title": "Custom instructions", "at": at, "text": text}
            continue
        if role not in ("user", "assistant") or content.get("content_type") not in (None, "text", "multimodal_text"):
            continue
        parts = [p for p in (content.get("parts") or []) if isinstance(p, str)]
        if parts:
            said.append((float(msg.get("create_time") or 0), role, "\n".join(parts)))
    said.sort(key=lambda p: p[0])
    text = _join([(r, s) for _, r, s in said])
    if text:
        yield {"kind": "chat", "title": title, "at": at, "text": text}


def _claude_chat(conv: dict) -> Iterator[dict]:
    at = _when(conv.get("updated_at") or conv.get("created_at"))
    said = []
    for m in conv.get("chat_messages") or []:
        sender = (m or {}).get("sender")
        if sender not in ("human", "assistant"):
            continue
        text = m.get("text") or ""
        if not text:
            text = "\n".join(str(c.get("text") or "") for c in (m.get("content") or [])
                             if isinstance(c, dict) and c.get("type") == "text")
        said.append(("user" if sender == "human" else "assistant", text))
    text = _join(said)
    if text:
        yield {"kind": "chat", "title": str(conv.get("name") or ""), "at": at, "text": text}


def _claude_project(proj: dict) -> Iterator[dict]:
    bits = [str(proj.get(k) or "").strip() for k in ("description", "prompt_template")]
    text = "\n".join(b for b in bits if b)
    if len(text) >= 20:
        name = str(proj.get("name") or "a project")
        yield {"kind": "stated", "title": f"Project: {name}", "at": _when(proj.get("updated_at") or proj.get("created_at")),
               "text": f"Project \"{name}\".\n{text}"[:8000]}


def _item(obj, hint: str, seen: set[str]) -> Iterator[dict]:
    if not isinstance(obj, dict):
        return
    if "mapping" in obj:
        yield from _chatgpt(obj, seen)
    elif "chat_messages" in obj:
        yield from _claude_chat(obj)
    elif "prompt_template" in obj or ("docs" in obj and "name" in obj):
        yield from _claude_project(obj)
    elif "memor" in hint:
        found: list[str] = []
        _strings(obj, found)
        text = "\n".join(dict.fromkeys(found))
        if len(text) >= 20:
            yield {"kind": "stated", "title": "Saved memories", "at": None, "text": text[:40000]}


def _json_stream(fh, hint: str, seen: set[str]) -> Iterator[dict]:
    for obj in iter_json_array(fh):
        if isinstance(obj, list):
            for o in obj:
                yield from _item(o, hint, seen)
        else:
            yield from _item(obj, hint, seen)


_WANTED = ("conversations", "projects", "memories")


def read(path: Path) -> Iterator[dict]:
    """Documents from one uploaded file. Raises ValueError with a plain reason
    when nothing in it can be read."""
    path = Path(path)
    seen: set[str] = set()
    name = path.name.lower()
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            members = [m for m in zf.namelist()
                       if m.lower().endswith(".json") and any(w in Path(m).name.lower() for w in _WANTED)]
            if not members:
                raise ValueError("This zip has no conversations file in it. Upload the export zip exactly as it was sent to you.")
            for m in sorted(members):
                with zf.open(m) as raw:
                    yield from _json_stream(io.TextIOWrapper(raw, encoding="utf-8", errors="replace"),
                                            Path(m).name.lower(), seen)
        return
    if name.endswith(".json"):
        with open(path, encoding="utf-8", errors="replace") as fh:
            yield from _json_stream(fh, name, seen)
        return
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if len(text) < 20:
        raise ValueError("There is nothing to read in that file.")
    yield {"kind": "stated", "title": "What another assistant knows", "at": None, "text": text}
