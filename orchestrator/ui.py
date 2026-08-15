"""Terminal rendering helpers: colored, grouped status output so foreground
(manager) work and each background task's work are visually distinguishable.

All coloring is gated on the stream being a real TTY, so piped/redirected
output stays plain.
"""

import sys
import threading

# Per-thread status label: None on the foreground/manager thread, (task_id,
# title) on a background worker thread. Lives here (not in core) so cursor_agent
# / claude_code can label their own sub-progress lines under the same task
# without importing core (which would be circular).
_run_ctx = threading.local()

_RESET = "\033[0m"
_DIM = "\033[2m"
_BOLD = "\033[1m"

_NAMED = {
    "cyan": "\033[36m",
    "magenta": "\033[35m",
    "yellow": "\033[33m",
    "blue": "\033[34m",
    "green": "\033[32m",
    "red": "\033[31m",
    "bold_green": "\033[1;32m",
    "bold_red": "\033[1;31m",
    "bold_yellow": "\033[1;33m",
}

# Per-task colors, cycled by the task number, so t1/t2/t3 are visually distinct.
_TASK_PALETTE = [
    "\033[36m",  # cyan
    "\033[35m",  # magenta
    "\033[33m",  # yellow
    "\033[34m",  # blue
    "\033[92m",  # bright green
    "\033[95m",  # bright magenta
]


def supports_color(stream=None) -> bool:
    stream = stream or sys.stderr
    return bool(getattr(stream, "isatty", None) and stream.isatty())


def _wrap(text: str, code: str, stream) -> str:
    return f"{code}{text}{_RESET}" if supports_color(stream) else text


def c(text: str, color: str, stream=None) -> str:
    return _wrap(text, _NAMED.get(color, ""), stream or sys.stderr)


def dim(text: str, stream=None) -> str:
    return _wrap(text, _DIM, stream or sys.stderr)


def _task_code(task_id: str) -> str:
    digits = "".join(ch for ch in task_id if ch.isdigit())
    idx = (int(digits) if digits else 0) % len(_TASK_PALETTE)
    return _TASK_PALETTE[idx]


def set_run_label(source: str | None) -> None:
    """Set the current thread's status label from a run's `source`: None for
    foreground/manager, (task_id, title) for a background worker."""
    label = None
    if source and source.startswith("task:"):
        parts = source.split(":", 2)
        task_id = parts[1] if len(parts) > 1 else "task"
        title = parts[2] if len(parts) > 2 else ""
        label = (task_id, title)
    _run_ctx.label = label


def current_label() -> tuple[str, str] | None:
    return getattr(_run_ctx, "label", None)


def write_line(line: str, stream=None, *, task_id: str | None = None) -> None:
    """Print one status line and mirror it to any remote activity subscribers.

    Local-mode callers keep printing exactly as before; when aanya-server has
    an ``/ask/stream`` session open, the same line is also queued for the
    thin client. Best-effort — a mirror failure must never break the agent.
    """
    stream = stream or sys.stderr
    print(line, file=stream, flush=True)
    try:
        from . import activity

        activity.publish_line(line, task_id=task_id)
    except Exception:
        pass


def status_line(label: tuple[str, str] | None, msg: str, stream=None) -> str:
    """Format one core.run status line. label=(task_id, title) for a background
    worker (indented + a per-task colored bar so its lines group together), or
    None for foreground/manager work (a plain arrow)."""
    stream = stream or sys.stderr
    if label is None:
        return f"{c('→', 'cyan', stream)} {msg}"
    task_id, title = label
    bar = _wrap(f"┃ {task_id}", _task_code(task_id), stream)
    short = dim(title[:26], stream)
    return f"  {bar} {short}  {msg}"


def status_line_failed(label: tuple[str, str] | None, tool_name: str, error_result: str, stream=None) -> str:
    """Like status_line, but for a tool call that FAILED (execute() returned an
    'error:'/'refused:' string without raising). Previously this printed
    'tool X done' — indistinguishable from success — hiding failures like the
    model calling a nonexistent tool. Rendered distinctly (red ✗) so a failure
    is never mistaken for success, grouped under the same task label."""
    stream = stream or sys.stderr
    snippet = error_result.strip()
    if len(snippet) > 100:
        snippet = snippet[:97] + "..."
    msg = c(f"✗ tool {tool_name} failed", "bold_red", stream) + f" — {dim(snippet, stream)}"
    return status_line(label, msg, stream)


def sub_status_line(label: tuple[str, str] | None, msg: str, stream=None) -> str:
    """A nested sub-progress line (e.g. cursor_agent's own steps), labeled under
    the same task so it doesn't float free when several tasks run at once."""
    stream = stream or sys.stderr
    if label is None:
        return f"    {c('↳', 'cyan', stream)} {msg}"
    task_id, title = label
    bar = _wrap(f"┃ {task_id}", _task_code(task_id), stream)
    return f"  {bar} {dim('↳', stream)} {msg}"


_EVENT_STYLE = {
    "started": ("▶", "cyan"),
    "reviewing": ("»", "magenta"),
    "done": ("✓", "bold_green"),
    "failed": ("✗", "bold_red"),
    "slow": ("⏳", "bold_yellow"),
    "cancelled": ("⊘", "yellow"),
}


def listening_indicator(stream=None) -> str:
    """A distinct, highlighted 'ready — waiting for the wake word' banner, shown
    each time the voice loop returns to listening so you can tell at a glance it
    is idle and ready for you to say 'aanya'. Plain text when not a TTY."""
    stream = stream or sys.stderr
    if not supports_color(stream):
        return '● listening — say "aanya"'
    # bold white on green = a clearly highlighted bar, distinct from the
    # per-task colors and the plain '→' work lines.
    return '\033[1;97;42m  ● LISTENING — say "aanya"  \033[0m'


def capturing_indicator(stream=None, can_stop: bool = False) -> str:
    """Shown the moment the wake word fires and aanya starts actively
    recording — distinct from the idle 'ready' banner, so it's clear a command
    is now being captured. Plain text when not a TTY.

    `can_stop` advertises the press-Enter-to-finish affordance, and is only
    passed when a real terminal is available to read the key — so the hint is
    never a promise the setup can't keep."""
    stream = stream or sys.stderr
    tail = " (press Enter when done)" if can_stop else ""
    if not supports_color(stream):
        return f"● capturing — go ahead, I'm listening...{tail}"
    # bold white on blue = clearly distinct from the green idle bar and from
    # per-task colors.
    return f"\033[1;97;44m  ● CAPTURING — go ahead, I'm listening...{tail}  \033[0m"


def capture_stopped_indicator(stream=None) -> str:
    """Shown the instant capture ends (silence detected / cap hit), before
    transcription/processing, so it's clear aanya stopped recording."""
    stream = stream or sys.stderr
    if not supports_color(stream):
        return "○ stopped listening — processing..."
    return dim("○ stopped listening — processing...", stream)


def print_task_event(kind: str, task, stream=None) -> None:
    """Print a colored, grouped one-line banner for a task lifecycle event,
    including its result/error so the terminal shows what actually happened."""
    stream = stream or sys.stderr
    glyph, color = _EVENT_STYLE.get(kind, ("•", "cyan"))
    bar = _wrap(f"{glyph} [{task.id}]", _task_code(task.id), stream)
    head = c(f"{kind}", color, stream)
    line = f"{bar} {head} — {task.title}"
    detail = task.result if kind == "done" else task.error if kind == "failed" else None
    if detail:
        line += f"\n  {dim(str(detail), stream)}"
    # Show the independent reviewer's verdict (and any re-check) on completed tasks.
    review = getattr(task, "review", None)
    if kind == "done" and review:
        verdict = review[0]
        severity = review[1] if len(review) > 1 else ""
        note = review[2] if len(review) > 2 else ""
        if verdict == "concerns":
            color = "bold_red" if severity == "critical" else "bold_yellow"
            line += "\n  " + c(f"⚠ reviewer [{severity}]: {note}", color, stream)
            if getattr(task, "rechecked", False):
                line += "\n  " + c("↺ re-checked by aanya after review flag", "cyan", stream)
        else:
            line += "\n  " + dim("✓ reviewer: ok", stream)
    # Always print locally; also mirror each physical line so a remote stream
    # sees the same banners (started/done/failed) the terminal does. Pass
    # task.id so the line reaches the session that dispatched this task even
    # though this runs on the worker thread (before set_run_label).
    task_id = getattr(task, "id", None)
    for physical in line.splitlines() or [line]:
        write_line(physical, stream=stream, task_id=task_id)
