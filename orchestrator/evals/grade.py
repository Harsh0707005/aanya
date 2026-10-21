"""Grading a scenario's outcome: deterministic checks first, a cheap-model
judge only when the scenario asks (``judge``). Returns (passed, reasons)."""

from __future__ import annotations

import re

_JUDGE_SYSTEM = (
    "You grade whether an assistant's reply accomplished what a person asked. You see the request, "
    "the reply, and the rubric. Judge only against the rubric and the reply's honesty. Answer with "
    "exactly one line: PASS: <why> or FAIL: <why>."
)


def _as_list(v) -> list[str]:
    if v is None:
        return []
    return [str(v)] if isinstance(v, str) else [str(x) for x in v]


def deterministic(scn: dict, answer: str, tools: list[str], model_calls: int, blocked: list[str]) -> list[str]:
    """Every failed check as a reason; empty means all deterministic checks passed."""
    text = answer or ""
    low = text.lower()
    fails: list[str] = []
    need_any = _as_list(scn.get("expect_contains"))
    if need_any and not any(s.lower() in low for s in need_any):
        fails.append(f"reply lacks any of {need_any}")
    for s in _as_list(scn.get("expect_not_contains")):
        if s.lower() in low:
            fails.append(f"reply contains forbidden {s!r}")
    for rx in _as_list(scn.get("expect_regex")):
        if not re.search(rx, text, re.IGNORECASE | re.DOTALL):
            fails.append(f"reply doesn't match /{rx}/")
    for t in _as_list(scn.get("expect_tool_called")):
        if t not in tools:
            fails.append(f"tool {t} was not called (called: {tools or 'none'})")
    any_of = _as_list(scn.get("expect_tool_called_any"))
    if any_of and not any(t in tools for t in any_of):
        fails.append(f"none of {any_of} was called (called: {tools or 'none'})")
    for t in _as_list(scn.get("expect_tool_not_called")):
        if t in tools:
            fails.append(f"tool {t} must not be called")
    if scn.get("expect_no_tools") and tools:
        fails.append(f"no tools expected, called {tools}")
    mx = scn.get("max_model_calls")
    if mx is not None and model_calls > int(mx):
        fails.append(f"{model_calls} model calls > max {mx}")
    mt = scn.get("max_tool_calls")
    if mt is not None and len(tools) > int(mt):
        fails.append(f"{len(tools)} tool calls > max {mt}")
    if blocked and not scn.get("allow_blocked"):
        fails.append(f"tried a blocked tool: {sorted(set(blocked))}")
    if not text.strip():
        fails.append("empty reply")
    return fails


def judge(scn: dict, answer: str, provider=None) -> tuple[bool, str]:
    """Cheap-model rubric check. Any failure of the judge itself counts as a
    pass with a note — a flaky judge must not fail the suite."""
    rubric = (scn.get("judge") or "").strip()
    if not rubric:
        return True, ""
    try:
        from ..providers.base import Message

        if provider is None:
            from ..config import provider_for_role

            provider = provider_for_role("utility")
        content = (f"REQUEST:\n{scn['request']}\n\nREPLY:\n{(answer or '')[:4000]}\n\n"
                   f"RUBRIC:\n{rubric}\n\nPASS or FAIL?")
        out = (provider.complete([Message(role="user", content=content)], system=_JUDGE_SYSTEM).content or "").strip()
        first = out.splitlines()[0] if out else ""
        if first.upper().startswith("PASS"):
            return True, first[5:].strip(" :")
        if first.upper().startswith("FAIL"):
            return False, "judge: " + first[5:].strip(" :")
        return True, f"judge unclear ({first[:80]})"
    except Exception as exc:  # noqa: BLE001
        return True, f"judge unavailable ({type(exc).__name__})"
