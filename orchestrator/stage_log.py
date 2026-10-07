"""Dev-mode stage timing: one readable line per pipeline stage.

    ⏱ transcription done · Apple SpeechAnalyzer (on-device) · 3.2s audio · 184 ms
    ⏱ chat: model call 1 · deepseek-v4-flash · 63,201 in (97% cached) / 90 out · 1.9 s
    ⏱ chat processing done · total 4.1 s · context 0.5 s · model 2.6 s (2 calls) · tools 0.9 s

Lines go to stderr and, through ``ui.write_line``, to the same activity feed the
desktop's Live panel reads. They are dev-only: ``production`` mode emits nothing,
and ``AANYA_STAGE_LOGS=0`` turns them off in dev. Never raises.
"""
from __future__ import annotations

import contextvars
import os
import time
from dataclasses import dataclass, field


def enabled() -> bool:
    if (os.environ.get("AANYA_STAGE_LOGS") or "").strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        from . import deployment

        return not deployment.is_production()
    except Exception:
        return True


def fmt_ms(ms: float | int | None) -> str:
    if ms is None:
        return "?"
    ms = float(ms)
    return f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def emit(stage: str, detail: str = "", ms: float | int | None = None) -> None:
    """``⏱ <stage> · <detail> · <time>`` — any part may be omitted."""
    if not enabled():
        return
    try:
        from . import ui

        parts = [stage]
        if detail:
            parts.append(detail)
        if ms is not None:
            parts.append(fmt_ms(ms))
        ui.write_line(ui.status_line(ui.current_label(), "⏱ " + " · ".join(parts)))
    except Exception:
        pass


@dataclass
class RunTimes:
    """Per-run accumulator, so the end-of-run line can break the total down."""
    t0: float = field(default_factory=time.monotonic)
    context_ms: float = 0.0
    model_ms: float = 0.0
    model_calls: int = 0
    tool_ms: float = 0.0
    tool_calls: int = 0

    def summary(self) -> str:
        total = (time.monotonic() - self.t0) * 1000
        bits = [f"total {fmt_ms(total)}", f"context {fmt_ms(self.context_ms)}",
                f"model {fmt_ms(self.model_ms)} ({self.model_calls} call{'s' if self.model_calls != 1 else ''})"]
        if self.tool_calls:
            bits.append(f"tools {fmt_ms(self.tool_ms)} ({self.tool_calls})")
        return " · ".join(bits)


_current: contextvars.ContextVar[RunTimes | None] = contextvars.ContextVar("stage_run", default=None)


def begin_run() -> RunTimes:
    rt = RunTimes()
    _current.set(rt)
    return rt


def current() -> RunTimes | None:
    return _current.get()
