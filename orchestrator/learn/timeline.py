"""One timeline from the recorder's event log and the narration transcript, and
the few moments worth looking at.

Nothing here calls a model: it is pure, deterministic data shaping, so it is
cheap to test and the model only ever sees a compact text timeline plus a
handful of keyframes — never the whole video.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

MAX_KEYFRAMES = 40
FRAMES_PER_CHUNK = 10
_DEDUP_MS = 1500

# Higher is more informative. A page/app change is where the user went; a click
# is what they used; narration start is where they explain; typing end shows a
# filled form.
_PRIORITY = {"url": 5, "app": 4, "window": 3, "click": 4, "say": 3, "typed": 2, "key": 1, "shortcut": 1}
# How long after an event its effect is on screen.
_SETTLE_MS = {"url": 900, "app": 700, "window": 700, "click": 1100, "say": 300, "typed": 150, "key": 900}


@dataclass
class Item:
    t_ms: int
    kind: str
    data: dict = field(default_factory=dict)
    end_ms: int | None = None


def parse_events(raw: str | bytes | None) -> list[dict]:
    """JSONL → events, tolerant of a torn last line (the recorder was killed)."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    out = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and isinstance(ev.get("t_ms"), (int, float)):
            out.append(ev)
    out.sort(key=lambda e: e["t_ms"])
    return out


def _norm_title(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def normalize(events: list[dict]) -> list[dict]:
    """Drop noise: repeated URLs, window titles that only differ by spinner or
    punctuation characters, and recorder bookkeeping."""
    out: list[dict] = []
    last_url = last_title = None
    for ev in events:
        t = ev.get("type")
        if t in ("start", "stop"):
            continue
        if t == "url":
            if ev.get("url") == last_url:
                continue
            last_url = ev.get("url")
        elif t == "window":
            key = (ev.get("bundle_id"), _norm_title(ev.get("title", "")))
            if key == last_title:
                continue
            last_title = key
        elif t == "app":
            last_title = None
        out.append(ev)
    return out


def merge(events: list[dict], segments: list[dict] | None) -> list[Item]:
    items = [Item(int(e["t_ms"]), str(e.get("type")), e) for e in normalize(events)]
    for s in segments or []:
        text = str(s.get("text") or "").strip()
        if not text:
            continue
        start = int(float(s.get("start") or 0) * 1000)
        end = int(float(s.get("end") or 0) * 1000) or None
        items.append(Item(start, "say", {"text": text}, end))
    items.sort(key=lambda i: (i.t_ms, 0 if i.kind == "say" else 1))
    return items


def _stamp(ms: int) -> str:
    s = max(0, ms) // 1000
    return f"{s // 60:02d}:{s % 60:02d}"


def _element_text(el: dict) -> str:
    if not isinstance(el, dict):
        return ""
    name = el.get("title") or el.get("label") or el.get("value") or el.get("placeholder") or ""
    role = (el.get("role") or "").replace("AX", "")
    bits = []
    if name:
        bits.append(f'"{str(name)[:80]}"')
    if role:
        bits.append(role.lower())
    if el.get("url"):
        bits.append(f"→ {el['url'][:160]}")
    return " ".join(bits)


def describe(item: Item) -> str:
    d = item.data
    k = item.kind
    if k == "say":
        return f'user says: "{d.get("text", "")}"'
    if k == "url":
        title = f' ("{d.get("title")}")' if d.get("title") else ""
        return f"browser at {d.get('url', '')}{title}"
    if k == "app":
        return f"switched to app {d.get('name') or d.get('bundle_id')}"
    if k == "window":
        return f'window "{d.get("title", "")}"'
    if k == "click":
        what = _element_text(d.get("element") or {}) or f"at ({d.get('x')},{d.get('y')})"
        return f"{d.get('button', 'left')} click on {what}"
    if k == "typed":
        field_desc = _element_text(d.get("field") or {})
        where = f" into {field_desc}" if field_desc else ""
        if d.get("secure"):
            return f"typed a secret ({d.get('length', 0)} chars, not recorded){where}"
        end = f" then {d.get('end')}" if d.get("end") in ("return", "tab") else ""
        return f'typed "{d.get("text", "")}"{where}{end}'
    if k == "key":
        return f"pressed {d.get('key')}"
    if k == "shortcut":
        return f"pressed {d.get('keys')}"
    if k == "scroll":
        return "scrolled"
    if k == "warning":
        return f"(recorder warning: {d.get('what')})"
    return k


def render(items: list[Item], start_ms: int = 0, end_ms: int | None = None) -> str:
    lines = []
    for it in items:
        if it.t_ms < start_ms or (end_ms is not None and it.t_ms >= end_ms):
            continue
        if it.kind in ("scroll",):
            continue
        lines.append(f"[{_stamp(it.t_ms)}] {describe(it)}")
    return "\n".join(lines)


def select_keyframes(items: list[Item], duration_ms: int, cap: int = MAX_KEYFRAMES) -> list[dict]:
    """Moments to grab a frame: shortly after each page/app change and click (so
    the result is on screen), at narration starts, and after typing. Moments
    closer than 1.5 s collapse into the most informative one; the total is
    capped by keeping the highest-priority moments, spread over the session."""
    dur = max(0, int(duration_ms or 0))
    cands: list[tuple[int, int, str]] = [(min(500, dur), 2, "start")] if dur else []
    for it in items:
        if it.kind not in _PRIORITY:
            continue
        t = it.t_ms + _SETTLE_MS.get(it.kind, 500)
        if dur:
            t = min(t, max(0, dur - 200))
        cands.append((t, _PRIORITY[it.kind], it.kind))
    # Most informative first; a moment is kept unless one already kept is
    # within 1.5 s of it. (Greedy by priority, so a click cannot be pushed out
    # by a chain of later, lesser moments.)
    picked: list[tuple[int, int, str]] = []
    for c in sorted(cands, key=lambda c: (-c[1], c[0])):
        if any(abs(c[0] - p[0]) < _DEDUP_MS for p in picked):
            continue
        picked.append(c)
    picked.sort()
    if dur and (not picked or dur - picked[-1][0] > 4000):
        picked.append((max(0, dur - 400), 1, "end"))
    if len(picked) > cap:
        # Keep the best, then restore time order. Ties broken by spreading evenly.
        ranked = sorted(range(len(picked)), key=lambda i: (-picked[i][1], (i * 7919) % len(picked)))
        keep = sorted(ranked[:cap])
        picked = [picked[i] for i in keep]
    return [{"t_ms": t, "reason": why} for t, _p, why in picked]


def chunks(items: list[Item], frames: list[dict], per_chunk: int = FRAMES_PER_CHUNK) -> list[dict]:
    """Split the session into consecutive windows of at most ``per_chunk``
    frames, each with the slice of timeline it covers."""
    if not frames:
        return [{"frames": [], "start_ms": 0, "end_ms": None, "text": render(items)}]
    out = []
    for i in range(0, len(frames), per_chunk):
        group = frames[i:i + per_chunk]
        start = 0 if i == 0 else group[0]["t_ms"] - 1500
        nxt = frames[i + per_chunk]["t_ms"] - 1500 if i + per_chunk < len(frames) else None
        out.append({"frames": group, "start_ms": max(0, start), "end_ms": nxt,
                    "text": render(items, max(0, start), nxt)})
    return out
