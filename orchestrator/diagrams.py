"""Drawings are made by their own small workers, not by the model writing the reply.

The reply model only marks where a drawing belongs:

    ```draw
    flow
    How a request is checked: it arrives, the session is looked up, ...
    ```

The moment that block is complete in the stream, a worker (one cheap-model call
per drawing, all running at once) turns the description into the drawing syntax
the chat renders, while the reply model keeps writing. Each finished drawing is
sent as a `diagram` event; the app shows a placeholder at that spot, holds the
text there until the drawing is ready, then carries on. The finished reply has
every marker replaced by its drawing (or removed when one could not be made),
so saved chats, voice, and every other surface never see a marker.
"""

from __future__ import annotations

import contextvars
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable

JOB_TIMEOUT_S = 40.0
MAX_PER_REPLY = 6
_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="aanya-diagram")

DRAW_RE = re.compile(r"(?m)^[ \t]*```draw[ \t]*\n(.*?)\n[ \t]*```[ \t]*$", re.S)
KINDS = ("flow", "sequence", "chart")

_SYSTEM = """You turn a short description into ONE drawing, written in a small text syntax. Reply with a single fenced code block and nothing else.

Kinds (the fence language):

```flow
flowchart LR
A[Request] --> B{Allowed?}
B -- yes --> C(Do it)
B -- no --> D[Say why]
```
Boxes and arrows. A[box] A(rounded) A{decision} A((circle)) A[(database)]. Label an arrow with A -- text --> B. "flowchart TD" is top to bottom, "flowchart LR" left to right (use LR for 3 steps or fewer in a row, TD for longer paths). States: start with stateDiagram-v2, use [*] --> Idle and Idle --> Busy: start. Entities and relations are boxes with a labelled arrow ("owns", "has many"). Automata and state machines: use stateDiagram-v2 or circles, name each state in a word or two (q0, Idle), mark an accepting/final state with a double circle A(((q0))), start with [*] --> q0, and label every transition with its input; a transition back to the same state is written q1 --> q1: b. Colour a box with :::ember :::blue :::amber :::green :::teal :::violet :::rose :::red :::grey when it means something (a failure, the start, the end).

```sequence
participant U as You
participant S as Server
U -> S: ask
S --> U: reply
Note over U,S: text
```
Who sends what to whom, in order. -> is a call, --> a dashed reply.

```chart
type: bar
title: Monthly usage
unit: k
Jan: 120
Feb: 180
```
type is bar, hbar, line, area, pie or donut. Single series: Label: value lines. Several series: a "labels: Jan, Feb, Mar" line, then "series Name: 1, 2, 3" lines.

Never connect a shared service (a symbol table, a logger, an error handler, a database everything uses) to every box: draw it once, linked to one box or as a separate note, or leave it out of the drawing and say so in a label. A drawing with arrows from everything to one box is unreadable.

Rules: at most 12 boxes or 8 participants or 12 data points. Labels of a few words. Use only names, steps and numbers that are in the description; never invent a number or a step. If the description does not hold enough to draw something true, reply with exactly: NONE"""


def _client_text(kind: str, brief: str) -> str:
    return f"Draw a {kind}.\n\n{brief}"


_FENCE = re.compile(r"```[A-Za-z]*\s*\n(.*?)```", re.S)


def _clean(kind: str, raw: str) -> str | None:
    text = (raw or "").strip()
    if not text or text.upper().startswith("NONE"):
        return None
    m = _FENCE.search(text)
    body = (m.group(1) if m else text).strip()
    if not body or len(body) > 4000:
        return None
    if kind == "flow" and not re.search(r"-->|->|---|\[\*\]", body) and body.count("\n") < 1:
        return None
    if kind == "sequence" and "->" not in body:
        return None
    if kind == "chart" and ":" not in body:
        return None
    return f"```{kind}\n{body}\n```"


def parse_block(inner: str) -> tuple[str, str]:
    """(kind, brief) from the inside of a draw block."""
    lines = [ln for ln in inner.strip().split("\n")]
    first = (lines[0].strip().lower() if lines else "")
    if first in KINDS:
        return first, "\n".join(lines[1:]).strip()
    for k in KINDS:
        if first.startswith(k + ":") or first.startswith(k + " "):
            return k, (first[len(k):].lstrip(": ") + "\n" + "\n".join(lines[1:])).strip()
    return "flow", inner.strip()


def generate(kind: str, brief: str) -> str | None:
    """One drawing from one description. None when it can't be made."""
    if not brief.strip():
        return None
    from .config import provider_for_role
    from .providers import hints
    from .providers.base import Message

    t1 = hints.thinking.set("never")
    t2 = hints.max_output_tokens.set(1400)
    try:
        res = provider_for_role("utility").complete(
            [Message(role="user", content=_client_text(kind, brief))], system=_SYSTEM)
        return _clean(kind, res.content or "")
    except Exception:
        return None
    finally:
        hints.max_output_tokens.reset(t2)
        hints.thinking.reset(t1)


class Scanner:
    """Watches one run's reply as it streams; starts a worker per drawing."""

    def __init__(self, emit: Callable[[dict], None] | None) -> None:
        self._emit = emit
        self._lock = threading.Lock()
        self._reset()

    def _reset(self) -> None:
        self.text = ""
        self.scanned = 0
        self.jobs: list[Future] = []

    # The sink for model text: passes everything on and watches for blocks.
    def on_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "reply_start":
            with self._lock:
                self._reset()
        elif kind == "reply_delta" and isinstance(event.get("text"), str):
            self._add(event["text"])
        if self._emit is not None:
            self._emit(event)

    def _add(self, piece: str) -> None:
        with self._lock:
            self.text += piece
            while len(self.jobs) < MAX_PER_REPLY:
                m = DRAW_RE.search(self.text, self.scanned)
                if not m:
                    break
                self.scanned = m.end()
                self._start(m.group(1))

    def _start(self, inner: str) -> None:
        index = len(self.jobs)
        kind, brief = parse_block(inner)
        fut: Future = _POOL.submit(self._job, kind, brief)
        self.jobs.append(fut)

        def _done(f: Future, i: int = index) -> None:
            if self._emit is None:
                return
            try:
                md = f.result()
            except Exception:
                md = None
            ev = {"type": "diagram", "index": i}
            if md:
                ev["markdown"] = md
            else:
                ev["failed"] = True
            try:
                self._emit(ev)
            except Exception:
                pass

        fut.add_done_callback(_done)

    @staticmethod
    def _job(kind: str, brief: str) -> str | None:
        return generate(kind, brief)

    def finalize(self, text: str, voice: bool = False) -> str:
        """The finished reply with every marker replaced by its drawing."""
        blocks = list(DRAW_RE.finditer(text or ""))
        if not blocks:
            return text
        if voice:
            return DRAW_RE.sub("", text).strip()
        with self._lock:
            started = list(self.jobs)
        futures: list[Future] = []
        for i, m in enumerate(blocks[:MAX_PER_REPLY]):
            if i < len(started):
                futures.append(started[i])
            else:
                kind, brief = parse_block(m.group(1))
                futures.append(_POOL.submit(self._job, kind, brief))
        out: list[str] = []
        last = 0
        for i, m in enumerate(blocks):
            out.append(text[last:m.start()])
            md = None
            if i < len(futures):
                try:
                    md = futures[i].result(timeout=JOB_TIMEOUT_S)
                except Exception:
                    md = None
            if md:
                out.append(md)
            last = m.end()
        out.append(text[last:])
        return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


current: contextvars.ContextVar[Scanner | None] = contextvars.ContextVar("aanya_diagram_scanner", default=None)


def finalize_current(text: str, voice: bool = False) -> str:
    sc = current.get()
    if sc is None:
        sc = Scanner(None)
    try:
        return sc.finalize(text, voice)
    except Exception:
        return DRAW_RE.sub("", text or "").strip()
