"""LLM-based timeout inspection — decide stuck vs still-progressing.

When a configured timeout window is hit, callers ask here BEFORE killing the
underlying process. The default ModelProvider is given recent output, the
command/prompt, elapsed/idle timing, and prior extension history, and returns
a structured STUCK / PROGRESS verdict.

If STUCK (or the inspector itself fails / times out): the caller terminates.
If PROGRESS: the caller grants a grace extension and leaves the process alone.

The hard timeout is therefore a *trigger to inspect*, not an automatic kill.
Extensions are still bounded (`DEFAULT_MAX_EXTENSIONS`) so a broken inspector
or a runaway process cannot run forever.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field

from .providers.base import Message

# Cap how many times a single invocation can be extended after an inspect.
DEFAULT_MAX_EXTENSIONS = 2
# Extra wall-clock granted when the LLM says the work is still progressing.
DEFAULT_EXTENSION_GRACE_SECONDS = 300.0
# The inspector must never hang the watchdog — fail closed (treat as stuck).
DEFAULT_LLM_TIMEOUT_SECONDS = 45.0
# Keep prompts bounded so a chatty subprocess can't blow the context window.
_MAX_OUTPUT_CHARS = 6000
_MAX_PROGRESS_EVENTS = 40

_SYSTEM_PROMPT = """\
You are inspecting a long-running subprocess owned by an AI orchestrator.
Your ONLY job is to decide whether it is genuinely stuck/deadlocked/hung, or
still legitimately making progress and should be left alone.

Reply with EXACTLY this shape (no markdown, no preamble):
VERDICT: STUCK
REASON: <one short sentence>
or
VERDICT: PROGRESS
REASON: <one short sentence>

Choose STUCK when: output has stopped in a way that looks like a hang; the
same error/retry is looping with no forward movement; the process appears
deadlocked waiting on input/approval that will never come; or there is no
credible evidence of useful work continuing.

Choose PROGRESS when: recent output shows real forward movement (edits,
installs, compiles, downloads, status changes); long quiet stretches are
normal for the kind of work described (e.g. a slow build, a large download,
waiting on a remote agent that still looks alive); or activity resumed /
is expected soon given the context.

When uncertain, prefer STUCK — wrongly killing a slow job is recoverable
(retry), but leaving a true deadlock running wastes the whole task budget.
"""


@dataclass
class TimeoutInspectionContext:
    """Everything the inspector needs to judge one timeout hit."""

    tool_name: str
    timeout_kind: str  # "idle" | "total" | "wall" | "wait"
    elapsed_seconds: float
    configured_timeout_seconds: float
    command_or_prompt: str
    idle_seconds: float | None = None
    recent_output: str = ""
    progress_events: list[str] = field(default_factory=list)
    extension_round: int = 0
    max_extensions: int = DEFAULT_MAX_EXTENSIONS
    extra_notes: str = ""


@dataclass
class InspectionResult:
    """Outcome of one inspection. `stuck=True` means the caller should stop."""

    stuck: bool
    reason: str
    raw: str = ""
    # True when we never got a usable model verdict (error / timeout / empty).
    fallback: bool = False


def _truncate(text: str, limit: int = _MAX_OUTPUT_CHARS) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - 40
    return (
        text[:head]
        + f"\n… [{len(text) - limit} chars omitted] …\n"
        + text[-tail:]
    )


def _build_user_prompt(ctx: TimeoutInspectionContext) -> str:
    parts = [
        f"Tool: {ctx.tool_name}",
        f"Timeout kind: {ctx.timeout_kind}",
        f"Elapsed: {ctx.elapsed_seconds:.0f}s",
        f"Configured timeout window: {ctx.configured_timeout_seconds:.0f}s",
        f"Extension round so far: {ctx.extension_round}/{ctx.max_extensions}",
    ]
    if ctx.idle_seconds is not None:
        parts.append(f"Seconds since last output: {ctx.idle_seconds:.0f}s")
    parts.append(f"Command / prompt:\n{_truncate(ctx.command_or_prompt, 2000)}")
    if ctx.progress_events:
        events = ctx.progress_events[-_MAX_PROGRESS_EVENTS:]
        parts.append("Recent progress events (oldest → newest):\n" + "\n".join(f"- {e}" for e in events))
    output = _truncate(ctx.recent_output)
    parts.append(
        "Recent output / logs:\n" + (output if output.strip() else "(none captured)")
    )
    if ctx.extra_notes.strip():
        parts.append("Additional context:\n" + ctx.extra_notes.strip())
    parts.append(
        "Is this process stuck/deadlocked, or still making legitimate progress? "
        "Answer with VERDICT and REASON only."
    )
    return "\n\n".join(parts)


def _parse_verdict(text: str) -> tuple[bool | None, str]:
    """Return (stuck, reason). stuck is None when the reply is unparseable."""
    raw = (text or "").strip()
    if not raw:
        return None, "empty inspector reply"
    upper = raw.upper()
    # Prefer the first VERDICT line when present.
    verdict_line = ""
    reason = ""
    for line in raw.splitlines():
        stripped = line.strip()
        upper_line = stripped.upper()
        if upper_line.startswith("VERDICT:"):
            verdict_line = stripped
        elif upper_line.startswith("REASON:"):
            reason = stripped.split(":", 1)[1].strip() or reason
    blob = (verdict_line or raw).upper()
    has_stuck = "STUCK" in blob
    has_progress = "PROGRESS" in blob
    if has_stuck and not has_progress:
        return True, reason or "model judged stuck"
    if has_progress and not has_stuck:
        return False, reason or "model judged still progressing"
    # Ambiguous — e.g. both words, or neither.
    if "STUCK" in upper and "PROGRESS" not in upper.split("STUCK", 1)[0][-40:]:
        # crude: if STUCK appears as the verdict word near the top
        first = upper.split("REASON", 1)[0]
        if "STUCK" in first and "PROGRESS" not in first:
            return True, reason or "model judged stuck"
        if "PROGRESS" in first and "STUCK" not in first:
            return False, reason or "model judged still progressing"
    return None, reason or "unparseable inspector reply"


def _call_provider(provider, prompt: str) -> str:
    response = provider.complete(
        messages=[Message(role="user", content=prompt)],
        tools=None,
        system=_SYSTEM_PROMPT,
    )
    return (response.content or "").strip()


def inspect_timeout(
    ctx: TimeoutInspectionContext,
    provider=None,
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
) -> InspectionResult:
    """Ask the default LLM whether a timed-out process is stuck.

    Fail-closed: any provider/load/timeout/parse failure → stuck=True so the
    caller terminates rather than extending on no evidence.
    """
    prompt = _build_user_prompt(ctx)

    def _run() -> InspectionResult:
        nonlocal provider
        try:
            if provider is None:
                from .config import load_provider

                provider = load_provider()
            text = _call_provider(provider, prompt)
        except Exception as exc:
            return InspectionResult(
                stuck=True,
                reason=f"inspector failed ({exc}); treating as stuck",
                raw="",
                fallback=True,
            )
        stuck, reason = _parse_verdict(text)
        if stuck is None:
            return InspectionResult(
                stuck=True,
                reason=f"inspector reply unusable ({reason}); treating as stuck",
                raw=text,
                fallback=True,
            )
        return InspectionResult(stuck=stuck, reason=reason, raw=text, fallback=False)

    # Don't use `with ThreadPoolExecutor` — its __exit__ calls shutdown(wait=True)
    # and would block on a hung provider even after fut.result(timeout=...) fired.
    # Same trap documented in tools/consult.py.
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(_run)
        try:
            return fut.result(timeout=max(1.0, float(llm_timeout_seconds)))
        except FuturesTimeoutError:
            return InspectionResult(
                stuck=True,
                reason=(
                    f"inspector itself timed out after {llm_timeout_seconds:.0f}s; "
                    "treating as stuck"
                ),
                raw="",
                fallback=True,
            )
    finally:
        pool.shutdown(wait=False)


def should_extend(
    ctx: TimeoutInspectionContext,
    provider=None,
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
) -> tuple[bool, InspectionResult]:
    """Convenience: (extend?, result). Respects the extension cap up front."""
    if ctx.extension_round >= ctx.max_extensions:
        result = InspectionResult(
            stuck=True,
            reason=(
                f"already used {ctx.extension_round}/{ctx.max_extensions} "
                "timeout extensions; stopping"
            ),
            fallback=False,
        )
        return False, result
    result = inspect_timeout(ctx, provider=provider, llm_timeout_seconds=llm_timeout_seconds)
    return (not result.stuck), result
