"""LLM-based turn/tool-call budget inspection — decide stuck vs progressing.

When an agent loop hits its configured MAX_TOOL_TURNS budget, callers ask
here BEFORE treating that as a hard failure. The default ModelProvider is
given the original goal, the tool-call history, recent outputs, and
extension state, and returns a structured STUCK / PROGRESS verdict.

If STUCK (or the inspector itself fails / times out): the caller stops.
If PROGRESS: the caller grants a bounded turn extension and continues.

Mirrors ``timeout_inspector`` (subprocess wall/idle timeouts) for the
turn-budget case — same fail-closed posture, same extension-cap safety,
same VERDICT/REASON reply shape. The hard turn limit is therefore a
*trigger to inspect*, not an automatic halt.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field

from .providers.base import Message
from .timeout_inspector import InspectionResult

# Cap how many times a single run can be extended after an inspect.
DEFAULT_MAX_EXTENSIONS = 2
# Extra tool-call turns granted when the LLM says work is still progressing.
DEFAULT_EXTENSION_TURNS = 25
# The inspector must never hang the agent loop — fail closed (treat as stuck).
DEFAULT_LLM_TIMEOUT_SECONDS = 45.0
# Keep prompts bounded so a chatty tool trail can't blow the context window.
_MAX_HISTORY_CHARS = 8000
_MAX_RECENT_RESULTS = 12
_MAX_HISTORY_ENTRIES = 40

_SYSTEM_PROMPT = """\
You are inspecting an AI agent's tool-call budget exhaustion.
The agent has used its entire allotted tool-call turns without producing a
final answer. Your ONLY job is to decide whether it is genuinely stuck
(thrashing, repeating identical failures, looping without progress) or still
legitimately making forward progress toward the goal and deserves a bounded
extension.

Reply with EXACTLY this shape (no markdown, no preamble):
VERDICT: STUCK
REASON: <one short sentence>
DONE: <what has actually been accomplished so far, concretely — or "nothing">
REMAINING: <what is genuinely left to do — or "n/a">
or
VERDICT: PROGRESS
REASON: <one short sentence>
DONE: <what has actually been accomplished so far, concretely>
REMAINING: <what is genuinely left to do>

Choose STUCK when: the same error/approach is being retried with no forward
movement; tool calls are cycling without new information; the agent is
blocked on something more attempts will not fix; or there is no credible
evidence of useful work continuing toward the goal.

Choose PROGRESS when: recent tool results show real forward movement
(edits landed, installs progressing, verifications passing, new facts
gathered that unblock the next step); a multi-stage job is partway through
a legitimate sequence; or a bounded amount of further work would finish
the job.

When uncertain, prefer STUCK — wrongly stopping a slow job is recoverable
(retry / resume), but extending a true thrash wastes the whole task budget.
Stopping with an honest DONE/REMAINING account is a good outcome, not a failure.
"""


@dataclass
class TurnLimitInspectionContext:
    """Everything the inspector needs to judge one budget exhaustion."""

    goal: str
    turns_used: int
    turn_budget: int
    extension_round: int = 0
    max_extensions: int = DEFAULT_MAX_EXTENSIONS
    # Structured tool trail from core.action_records (tool_name/status/
    # args_preview/result_preview/duration_ms). Oldest → newest.
    action_history: list[dict] = field(default_factory=list)
    # Optional free-form notes (e.g. source label, last assistant snippet).
    extra_notes: str = ""


@dataclass
class TurnLimitInspectionResult(InspectionResult):
    """Outcome of one turn-budget inspection.

    Extends InspectionResult with DONE/REMAINING so a STOP path can report
    what the agent achieved instead of a bare turn count.
    """

    done: str = ""
    remaining: str = ""

    def report(self) -> str:
        """Human-readable account for failure messages / status lines."""
        parts = [f"VERDICT: {'STUCK' if self.stuck else 'PROGRESS'}"]
        if self.reason:
            parts.append(f"REASON: {self.reason}")
        if self.done:
            parts.append(f"DONE: {self.done}")
        if self.remaining:
            parts.append(f"REMAINING: {self.remaining}")
        return "\n".join(parts)


def _truncate(text: str, limit: int) -> str:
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


def _format_action_history(actions: list[dict]) -> str:
    if not actions:
        return "(no tool calls recorded)"
    entries = actions[-_MAX_HISTORY_ENTRIES:]
    lines: list[str] = []
    # When we drop older entries, say so — otherwise the inspector thinks the
    # trail started mid-task.
    skipped = len(actions) - len(entries)
    if skipped > 0:
        lines.append(f"(… {skipped} earlier tool calls omitted …)")
    for i, rec in enumerate(entries, start=skipped + 1):
        name = rec.get("tool_name") or "?"
        status = rec.get("status") or "?"
        args = (rec.get("args_preview") or "")[:200]
        duration = rec.get("duration_ms")
        dur = f", {duration}ms" if duration is not None else ""
        lines.append(f"{i}. {name} [{status}{dur}] args={args}")
    return "\n".join(lines)


def _format_recent_results(actions: list[dict]) -> str:
    """Tail of tool outputs — the strongest signal of recent progress."""
    if not actions:
        return "(none)"
    recent = actions[-_MAX_RECENT_RESULTS:]
    chunks: list[str] = []
    budget = _MAX_HISTORY_CHARS
    for rec in reversed(recent):  # newest first; stop when budget spent
        name = rec.get("tool_name") or "?"
        status = rec.get("status") or "?"
        preview = (rec.get("result_preview") or "").strip() or "(empty)"
        # Cap each individual result so one giant dump can't dominate.
        piece = f"— {name} [{status}]:\n{_truncate(preview, 600)}"
        if len(piece) > budget and chunks:
            break
        chunks.append(_truncate(piece, budget))
        budget -= len(chunks[-1]) + 2
        if budget <= 0:
            break
    chunks.reverse()  # restore oldest → newest among the kept tail
    return "\n\n".join(chunks)


def _build_user_prompt(ctx: TurnLimitInspectionContext) -> str:
    parts = [
        f"Original goal:\n{_truncate(ctx.goal, 2000)}",
        f"Turns used: {ctx.turns_used} / budget {ctx.turn_budget}",
        f"Extension round so far: {ctx.extension_round}/{ctx.max_extensions}",
        f"Tool-call history (oldest → newest):\n{_format_action_history(ctx.action_history)}",
        f"Recent tool outputs (oldest → newest among the tail):\n"
        f"{_format_recent_results(ctx.action_history)}",
    ]
    if ctx.extra_notes.strip():
        parts.append("Additional context:\n" + ctx.extra_notes.strip())
    parts.append(
        "Is this agent stuck/thrashing, or still making legitimate forward "
        "progress toward the goal? Answer with VERDICT, REASON, DONE, and "
        "REMAINING only."
    )
    return "\n\n".join(parts)


def _parse_field(raw: str, label: str) -> str:
    upper_label = label.upper() + ":"
    for line in (raw or "").splitlines():
        stripped = line.strip()
        if stripped.upper().startswith(upper_label):
            return stripped.split(":", 1)[1].strip()
    return ""


def _parse_verdict(text: str) -> tuple[bool | None, str, str, str]:
    """Return (stuck, reason, done, remaining). stuck is None if unparseable.

    Accepts STUCK/PROGRESS (canonical) and the legacy CONTINUE/STOP synonyms
    used by the earlier inline ``_assess_budget`` so older fixtures and any
    model that still emits them keep working.
    """
    raw = (text or "").strip()
    if not raw:
        return None, "empty inspector reply", "", ""
    reason = _parse_field(raw, "REASON")
    done = _parse_field(raw, "DONE")
    remaining = _parse_field(raw, "REMAINING")

    verdict_line = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.upper().startswith("VERDICT:"):
            verdict_line = stripped
            break
    blob = (verdict_line or raw).upper()
    # Canonical names first.
    has_stuck = "STUCK" in blob or ("STOP" in blob and "PROGRESS" not in blob)
    has_progress = "PROGRESS" in blob or "CONTINUE" in blob
    # Disambiguate STOP vs CONTINUE when both words appear in prose.
    if verdict_line:
        v = verdict_line.upper()
        if "STUCK" in v or (v.split(":", 1)[-1].strip().startswith("STOP")):
            has_stuck, has_progress = True, False
        elif "PROGRESS" in v or "CONTINUE" in v:
            has_stuck, has_progress = False, True
    if has_stuck and not has_progress:
        return True, reason or "model judged stuck", done, remaining
    if has_progress and not has_stuck:
        return False, reason or "model judged still progressing", done, remaining
    return None, reason or "unparseable inspector reply", done, remaining


def _call_provider(provider, prompt: str) -> str:
    response = provider.complete(
        messages=[Message(role="user", content=prompt)],
        tools=None,
        system=_SYSTEM_PROMPT,
    )
    return (response.content or "").strip()


def inspect_turn_limit(
    ctx: TurnLimitInspectionContext,
    provider=None,
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
) -> TurnLimitInspectionResult:
    """Ask the default LLM whether a turn-budget exhaustion is stuck.

    Fail-closed: any provider/load/timeout/parse failure → stuck=True so the
    caller terminates rather than extending on no evidence.
    """
    prompt = _build_user_prompt(ctx)

    def _run() -> TurnLimitInspectionResult:
        nonlocal provider
        try:
            if provider is None:
                from .config import load_provider

                provider = load_provider()
            text = _call_provider(provider, prompt)
        except Exception as exc:
            return TurnLimitInspectionResult(
                stuck=True,
                reason=f"inspector failed ({exc}); treating as stuck",
                raw="",
                fallback=True,
            )
        stuck, reason, done, remaining = _parse_verdict(text)
        if stuck is None:
            return TurnLimitInspectionResult(
                stuck=True,
                reason=f"inspector reply unusable ({reason}); treating as stuck",
                raw=text,
                fallback=True,
                done=done,
                remaining=remaining,
            )
        return TurnLimitInspectionResult(
            stuck=stuck,
            reason=reason,
            raw=text,
            fallback=False,
            done=done,
            remaining=remaining,
        )

    # Don't use `with ThreadPoolExecutor` — its __exit__ calls shutdown(wait=True)
    # and would block on a hung provider even after fut.result(timeout=...) fired.
    # Same trap documented in timeout_inspector / tools/consult.py.
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(_run)
        try:
            return fut.result(timeout=max(1.0, float(llm_timeout_seconds)))
        except FuturesTimeoutError:
            return TurnLimitInspectionResult(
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


def should_extend_turns(
    ctx: TurnLimitInspectionContext,
    provider=None,
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
) -> tuple[bool, TurnLimitInspectionResult]:
    """Convenience: (extend?, result).

    Always runs the inspector (the DONE/REMAINING account is useful even when
    the extension cap is already hit), but refuses to extend past
    ``max_extensions``.
    """
    result = inspect_turn_limit(
        ctx, provider=provider, llm_timeout_seconds=llm_timeout_seconds
    )
    if ctx.extension_round >= ctx.max_extensions:
        # Preserve the inspector's DONE/REMAINING so the failure message still
        # explains what was achieved — only override the stuck/reason.
        capped = TurnLimitInspectionResult(
            stuck=True,
            reason=(
                f"already used {ctx.extension_round}/{ctx.max_extensions} "
                "turn-budget extensions; stopping"
            ),
            raw=result.raw,
            fallback=result.fallback,
            done=result.done,
            remaining=result.remaining,
        )
        return False, capped
    return (not result.stuck), result
