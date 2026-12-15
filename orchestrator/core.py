import contextvars
import dataclasses
import json
import os
import re
from .memory.history import strip_action_footer as history_strip_action_footer
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable

from .config import detect_provider_override, load_provider
from .logging_store import log_exchange, merge_exchange_trace
from .memory import history, retrieval
from .workflows import capture as workflow_capture
from .workflows import retrieval as saved_workflows
from .memory.consolidate import should_consolidate, trigger_background_consolidation
from .providers.base import Message
from . import stage_log, tool_selection
from .system_prompt import datetime_block, load_stable_system_prompt, load_system_prompt  # noqa: F401
from .tasks.runner import MANAGER_ONLY_TOOLS

# The only tools the manager may call itself; everything else is dispatched.
MANAGER_INLINE_TOOLS = {
    "ask_user", "get_tool_schema", "share_with_user",
    "remember", "search_memory", "update_memory", "forget",
    "site_note", "task_note",
}
# Instant one-call answers the manager may give itself instead of starting a worker
# (a worker hand-off costs 8-10 s for something that takes about a second). Bounded so
# the manager stays free: a few calls per turn, each cut off after a few seconds. They run
# in the caller's own request, so nobody else's request waits on them.
# Measured as an ordinary user on production (2026-12-15): "remind me at 9", "check my
# gmail" (not connected), "best biryani near X" each took a worker 8-12 s for one or two
# calls the manager can make in its own turn.
#   tool: (the actions allowed here, or None for all; seconds before it is cut off)
_QUICK_RULES: dict[str, tuple[frozenset | None, float]] = {
    "everyday": (None, 14.0),
    "lookup": (frozenset({"run", "run_many"}), 12.0),
    "web_search": (None, 16.0),
    "schedule_task": (None, 8.0), "list_schedules": (None, 8.0),
    "cancel_schedule": (None, 8.0), "update_schedule": (None, 8.0),
    "app_accounts": (frozenset({"list", "connect"}), 12.0),
    "make_file": (None, 60.0),       # the writing happened in the call itself; this is the layout
    "make_image": (None, 90.0),      # about 10 s for one, longer for several
    "edit_file": (None, 120.0),      # most edits take 1 to 5 s; a long video is the exception
}
MANAGER_QUICK_TOOLS = set(_QUICK_RULES)
_QUICK_CALLS_PER_TURN = 6
_QUICK_SEARCHES_PER_TURN = 3
_quick_left: contextvars.ContextVar = contextvars.ContextVar("manager_quick_left", default=None)
from .tools import all_schemas, execute, load_tools
from .tools.registry import families as tool_families
from .tools.registry import media_output as tool_media_output
from .tools.registry import parallel_safe as tool_parallel_safe
from .turn_limit_inspector import (
    TurnLimitInspectionContext,
    inspect_turn_limit,
)

# No tool-call budget. A run works until it has an answer, like Claude Code
# and other production agents. The old cap (60 turns plus extensions, with
# notes telling the model it was "near the cap") made workers stop mid-job and
# hand off — one registration task quit at part 2 of 4 because the note told
# it to. What actually stops a run that should stop:
#   * the user cancelling (cancel_event),
#   * the loop breaker (the identical call + identical result repeated),
#   * repeated empty replies,
#   * a periodic self-check (below): every _PROGRESS_CHECK_EVERY turns an
#     independent inspector (turn_limit_inspector) reads the tool trail. If it
#     judges the run stuck, aanya is TOLD so and decides herself — change
#     approach, or stop and report. Only a second stuck verdict in a row, with
#     nothing changed in between, ends the run.
# Context is kept in bounds by _compact_context instead of by ending the run.
_PROGRESS_CHECK_EVERY = 40
_STUCK_STRIKES_TO_STOP = 2

# Long runs grow the conversation without limit, so older tool output is
# cleared once the context gets large (the "clear old tool results" approach
# production agents use). Estimated as chars / 4. Clearing happens in one
# batch down to the low-water mark, so the cached prefix changes rarely
# instead of on every turn.
_CONTEXT_COMPACT_AT_TOKENS = int(os.environ.get("AANYA_CONTEXT_COMPACT_TOKENS", "120000") or 120000)
_CONTEXT_COMPACT_TO_FRACTION = 0.5
_KEEP_RECENT_TOOL_RESULTS = 12
_CLEARED_TOOL_RESULT = (
    "[older tool output cleared to keep the context small — re-run the tool if you need it again]"
)

# Tools whose schemas are always sent in full, regardless of how many other
# tools exist — they're the mechanism for the lightweight-disclosure path
# itself (get_tool_schema) or otherwise small/always-relevant (create_tool).
_ALWAYS_FULL_TOOLS = {
    "create_tool",
    "get_tool_schema",
    # terminal: the stateful PTY session tool has 7 actions with non-obvious
    # parameter names (action/command/blocking/run_id/...). Always disclose its
    # full schema so the agent never guesses parameter names on a session tool.
    "terminal",
}

# How many successful, substantive tool calls in one exchange counts as "a big
# task" worth considering for automatic workflow capture. The user was
# explicit this must never ask — aanya decides on her own and does it as a
# background post-step, mirroring should_consolidate()/
# trigger_background_consolidation() exactly, just gated on ONE exchange's own
# tool-call count instead of an accumulated backlog. Excludes calls to the
# workflow tools themselves, or saving/running a workflow would count as "a
# big task" and could trigger capturing a workflow ABOUT capturing workflows.
_BIG_TASK_MIN_STEPS = 3
_WORKFLOW_TOOLS = {"save_workflow", "run_workflow", "list_workflows", "forget_workflow"}



from . import proc_guard as _proc_guard_mod

_proc_guard_mod.install()

def _looks_like_a_big_task(action_records: list[dict]) -> bool:
    substantive = [
        r for r in action_records
        if r.get("status") == "ok" and r.get("tool_name") not in _WORKFLOW_TOOLS
    ]
    return len(substantive) >= _BIG_TASK_MIN_STEPS

# Below this many non-meta tools, just send every schema in full every turn
# (today's behavior) — the extra prompt size is negligible and it avoids an
# extra call+response round trip for the common case. At or above it, tools
# not yet "unlocked" this run are listed name+description only, and the
# model must call get_tool_schema to see their real parameters before
# calling them — the same list-then-fetch-schema pattern Anthropic's own
# server-side tool search uses, done here in a provider-agnostic way so it
# works identically on Claude and OpenAI. Exists so this system stays fast
# at today's tool count and still holds up if create_tool grows it a lot.
# Raised 10 -> 25: at ~11-13 tools the full schemas are still small, and
# lightweight mode was adding a real cost — the model would guess a tool's
# params, call it wrong, fail, THEN fetch the schema and retry (an extra
# round trip that shows up as "it took multiple tries"). Full disclosure
# stays snappy well past the current count; only switch to fetch-on-demand
# once the set is genuinely large.
_LIGHTWEIGHT_DISCLOSURE_THRESHOLD = 25


def _disclosure_mode() -> str:
    """How tool schemas are disclosed to the model.

    "full" (default): every registered tool is sent with its complete schema,
    in registration order, on every turn. The list is therefore IDENTICAL
    across turns and across runs, so it sits inside the provider's cached
    prefix and costs cache-hit tokens (DeepSeek: 1/10th price) rather than
    being re-billed in full. It also removes the get_tool_schema round trip —
    a whole extra model call per unfamiliar tool. Measured: 92 tools ≈ 45k
    tokens, vs ≈ 24k for the old query-dependent list — but the old list was
    DIFFERENT for every query (and shifted mid-run as tools were unlocked), so
    it was re-billed uncached on effectively every call.

    "lightweight" (AANYA_TOOL_DISCLOSURE=lightweight): the earlier budgeted
    list-then-fetch-schema path, kept for a model/context that cannot carry
    the full catalogue. Even there the list is computed ONCE per run and only
    rebuilt when a tool is unlocked or the registry itself changes.
    """
    mode = os.environ.get("AANYA_TOOL_DISCLOSURE", "core").strip().lower()
    return mode if mode in {"full", "lightweight", "core"} else "core"


# "core" (the default since 2026-10-21): full schemas for a STABLE everyday set
# — the always-full meta tools, _CORE_TOOLS, the tools this machine actually
# uses most (usage top-N computed once per process, so the list doesn't drift
# between turns and stays inside the cached prefix), their families, and
# anything unlocked this run — and a one-line stub for everything else, with
# get_tool_schema to fetch the rest on demand. Measured: the full catalogue is
# ~50k tokens of a ~68k-token prompt, and gpt-5 spends 6-11 s on that prompt
# where it spends ~1 s on a small one; stubs cut the prompt roughly in half.
_CORE_TOOLS = frozenset({
    "everyday", "notify_user", "web_search", "lookup", "read_file", "make_file", "make_image", "edit_file", "send_file", "view_image", "screen_capture",
    "remember", "search_memory", "update_memory", "forget",
    "run_shell", "workspace_shell", "wait_for", "web_api_call", "remote_shell", "machines",
    "browser_navigate", "browser_snapshot", "browser_click", "browser_type", "browser_fill_form",
    "browser_wait_for", "browser_find",
    "composio_search_tools", "composio_get_tool_schemas", "composio_multi_execute_tool",
    "composio_manage_connections", "app_accounts",
    "start_task", "list_tasks", "task_status", "cancel_task", "send_thought", "task_note", "task_progress",
    "schedule_task", "list_schedules", "ask_user", "mac_notification", "site_note", "app_note", "listen",
})
_CORE_USAGE_TOP_N = 12
_STUB_DESCRIPTION_CHARS = 160


def _stub_description(text: str) -> str:
    """The first sentence of a tool description, capped, for a stubbed tool."""
    t = " ".join((text or "").split())
    cut = t.find(". ")
    if 0 < cut < _STUB_DESCRIPTION_CHARS:
        t = t[: cut + 1]
    if len(t) > _STUB_DESCRIPTION_CHARS:
        t = t[: _STUB_DESCRIPTION_CHARS - 1].rstrip() + "…"
    return t

# When a single model response requests several tool calls, they're independent
# by construction (the model chose them without seeing each other's results), so
# they can run concurrently instead of one-at-a-time. Tool work here is IO-bound
# (HTTP/subprocess), so threads are the right primitive — same reasoning as the
# background-worker pool. The cap also bounds how hard a fan-out hammers a
# remote API, which matters for rate limits.
#
# Which tools may run concurrently is NOT decided here: each tool declares it
# via Tool.parallel_safe, queried through the registry. The core deliberately
# knows no tool names — tools are auto-discovered and can be machine-generated
# at runtime, so any list kept here would be permanently incomplete.
_MAX_PARALLEL_TOOLS = 8


def _status(msg: str) -> None:
    from . import ui

    ui.write_line(ui.status_line(ui.current_label(), msg))


def _progress_note_text(content: str | None) -> str:
    """The short, person-facing update in a tool-call turn's text, or ''."""
    text = " ".join(str(content or "").split())
    if not text:
        return ""
    # A wall of text alongside a tool call is the model thinking aloud, not an
    # update for the person: keep only a short first sentence or two.
    if len(text) > 280:
        cut = text[:280]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        text = (cut[: end + 1] if end > 80 else cut.rsplit(" ", 1)[0] + "…")
    return text


_DISPATCH_TOOLS = {"start_task", "resume_task"}


def _share_progress_note(content: str | None) -> None:
    note = _progress_note_text(content)
    if not note:
        return
    try:
        from .humanise import auto as _humanise_auto

        note = _humanise_auto.polish_short(note)
    except Exception:
        pass
    _status(f"note: {note}")
    try:
        from .tasks import progress as task_progress
        from .tasks import runner as task_runner

        task_id = task_progress.current_task_id()
        if task_id:
            # A helper's update also lands in its task log, so it survives
            # switching conversations and reloading.
            task_runner.registry().add_activity(task_id, f"note: {note}")
    except Exception:
        pass


def _status_failed(tool_name: str, error_result: str) -> None:
    from . import ui

    ui.write_line(ui.status_line_failed(ui.current_label(), tool_name, error_result))


def _preview(arguments: dict, max_len: int | None = 60) -> str:
    """Render tool-call arguments for display. max_len=None means no
    truncation — used for the live terminal status line, so the user can
    actually see what a tool (e.g. cursor_agent's full prompt) is being asked
    to do rather than an ellipsed fragment. The default 60-char truncation is
    still used for the introspection/memory log (actions_taken), since that
    text gets replayed into every future LLM call's context — untruncated
    there would bloat every subsequent prompt over time."""
    parts = []
    for key, value in arguments.items():
        text = str(value)
        if max_len is not None and len(text) > max_len:
            text = text[: max_len - 3] + "..."
        parts.append(f"{key}={text}")
    return ", ".join(parts)


# How much of a tool call's arguments/result is persisted for later learning.
# Much larger than the 60-char introspection preview because this is the raw
# material consolidation mines; it never enters a prompt verbatim.
_STORED_ARG_CHARS = 600
_STORED_RESULT_CHARS = 800

# Hard ceiling on what ONE tool result may feed back into the model's context.
# Real incident: a worker's describe_images over every "Deep Learning*" AMI (and
# a couple of unfiltered describe_* calls) returned megabytes of JSON, nothing
# bounded it, and the run died at 1,179,141 tokens against a 1,048,576 limit —
# "maximum context length exceeded" — after doing no real work. Per-tool caps
# (run_shell's 20k) can't protect against a tool that forgot one; this can.
_TOOL_RESULT_MAX_CHARS = 24_000


def _cap_tool_result(result: str) -> str:
    """Bound a tool result before it enters the conversation, telling the model
    what was cut and how to ask for less rather than re-running it as-is."""
    if len(result) <= _TOOL_RESULT_MAX_CHARS:
        return result
    omitted = len(result) - _TOOL_RESULT_MAX_CHARS
    return (
        result[:_TOOL_RESULT_MAX_CHARS]
        + f"\n\n[... tool result truncated: {omitted:,} more chars omitted of "
        f"{len(result):,} total — it was too large to fit in context. Narrow the request "
        "(filters, a specific item, pagination, `head`) instead of re-running it unchanged.]"
    )
# Real JSON of a call's arguments, kept separate from the string preview above
# — see the "full_args" comment where it's built. Capped well past the preview
# (a real multi-line PowerShell/curl command routinely exceeds 600 chars) but
# still bounded against a pathological giant argument.
_FULL_ARGS_CHARS = 4000

# Only these errors are worth learning from. A USAGE error is durable — the
# call was malformed and always will be, so "don't call it that way" is a fact
# worth keeping. A service error (rate limit, not found, auth, network) is
# transient state; recording it would teach a false lesson that outlives the
# outage. This distinction is the whole reason lesson capture is safe.
_USAGE_ERROR_MARKERS = (
    "invalid arguments",
    "unknown parameter",
    "missing required parameter",
    "unknown tool",
    "do not guess parameter names",
)


def _is_usage_error(result: str) -> bool:
    lowered = (result or "").lower()
    return lowered.startswith("error:") and any(m in lowered for m in _USAGE_ERROR_MARKERS)


_LESSON_UNKNOWN = re.compile(r"unknown parameter\(s\):\s*([^;.]+)")
_LESSON_MISSING = re.compile(r"missing required parameter\(s\):\s*([^;.]+)")
_LESSON_VALID = re.compile(r"exact parameters are:\s*(.+?)(?:\.\s+If unsure|\.?\s*$)", re.S)
_IDENTIFIER_VALUE = re.compile(r"^[A-Za-z][A-Za-z_.-]{0,31}$")  # letters only: no ids, refs, numbers


def _signature_preview(arguments: dict) -> str:
    """The SHAPE of a call, not its content: parameter names, keeping a value
    only when it is a short identifier-like token (an action name, a service
    name, an enum choice) — the part of a call that IS the lesson. Free text,
    numbers, ids, URLs and paths are elided, because embedding them made the
    same mistake produce a different lesson row every time (three separate
    rows for browser_wait_for's one wrong parameter, each at support 1, none
    of them saying the right name) — which defeated both the dedup and the
    reinforcement the lessons table exists for."""
    parts = []
    for key in sorted((arguments or {}).keys()):
        value = arguments[key]
        if isinstance(value, str) and _IDENTIFIER_VALUE.match(value):
            parts.append(f"{key}={value}")
        else:
            parts.append(f"{key}=…")
    return ", ".join(parts)


def _lesson_text(tool_name: str, error: str, success_signature: str) -> str:
    """Compose a corrective lesson from a usage error and the call that worked.

    Keyed on the error's SIGNATURE (which parameter names were wrong / missing
    and what the real ones are), never on argument values, so repeating the
    same mistake reinforces one row instead of creating another — and so the
    stored text says what to DO, not just what failed. Falls back to the raw
    error (minus argument values) when the error is not a parameter mistake
    the registry can name."""
    err = (error or "").strip()
    unknown = _LESSON_UNKNOWN.search(err)
    missing = _LESSON_MISSING.search(err)
    valid = _LESSON_VALID.search(err)
    clauses = []
    if unknown:
        clauses.append(f"has no parameter(s) {unknown.group(1).strip()}")
    if missing:
        clauses.append(f"requires {missing.group(1).strip()}")
    if clauses:
        text = f"{tool_name} " + " and ".join(clauses)
        if valid:
            text += f"; its exact parameters are: {valid.group(1).strip()}"
        text += "."
    else:
        head = err.split(". ", 1)[0][:200]
        text = f"{tool_name} fails with: {head}."
    if success_signature:
        text += f" A call shaped ({success_signature}) worked."
    return text


def _note_attempt(attempts: dict, tool_name: str, arguments: dict, status: str, result: str) -> None:
    """Track, per tool, the usage errors seen and the first call that worked.

    Recording happens later (_flush_lessons) rather than here, because the
    lesson only exists once BOTH halves are known: what failed, and what
    succeeded instead. A failure alone teaches nothing actionable."""
    entry = attempts.setdefault(tool_name, {"failures": [], "success": None})
    if status == "error" and _is_usage_error(result):
        entry["failures"].append({
            "args": _preview(arguments, max_len=200),
            "error": result[:400],
        })
    elif status == "ok" and entry["success"] is None:
        entry["success"] = _signature_preview(arguments)


def _no_learn() -> bool:
    """True when durable learning is switched off for this process (benchmarks)."""
    return os.environ.get("AANYA_NO_LEARN", "").strip().lower() in {"1", "true", "yes"}


EPHEMERAL_PREFIX = "ephemeral:"


def _log_source(source) -> str | None:
    """The `source` an exchange/action row is logged under. Under AANYA_NO_LEARN
    it is prefixed `ephemeral:` so every learning reader in memory/store.py
    (consolidation, procedure mining, recent-work, conversation replay) skips
    the row — turning learning off in THIS process is not enough, because any
    other aanya process would otherwise consolidate the rows it left behind."""
    if not _no_learn():
        return source
    return EPHEMERAL_PREFIX + (str(source) if source else "run")


def _flush_lessons(attempts: dict) -> None:
    """Turn failure->success pairs from this run into durable tool lessons.

    Written mechanically from what actually happened rather than by asking a
    model to summarize it: no extra call, no latency, and the text can't
    hallucinate a parameter that was never used. Best-effort — never allowed to
    affect the answer that was already produced.

    Records EVERY distinct failure signature seen for a tool this run, not
    just the first. A single run can hit more than one genuinely different
    usage mistake on the same tool — observed for real: one run got
    update_memory's `memory_id` parameter wrong 4 times in a row, self-
    corrected, and a LATER, separate run then got `new_content` wrong (used
    `content` instead — the correct name for the sibling `remember` tool,
    a plausible cross-tool mix-up). Only recording failures[0] would have
    permanently discarded the memory_id lesson the moment the SAME run happened
    to hit a second, different mistake before flushing — store.record_lesson
    already upserts on (tool_name, lesson) and lessons_for_tools already
    returns up to 3 per tool, so the injection side was never the bottleneck;
    this was the only place throwing lessons away. Deduped by error TEXT
    (not by object identity) so the same mistake retried several times in a
    row — which does happen, per that same real case — writes one lesson, not
    four near-identical copies."""
    try:
        from .memory import store as _store

        for tool_name, entry in attempts.items():
            if not entry["failures"] or not entry["success"]:
                continue
            seen: set[str] = set()
            for failure in entry["failures"]:
                lesson = _lesson_text(tool_name, failure["error"], entry["success"])
                if lesson in seen:
                    continue
                seen.add(lesson)
                _store.record_lesson(tool_name, lesson)
    except Exception as exc:  # learning must never break the run
        print(f"[memory] warning: failed to record tool lessons: {exc}", file=sys.stderr)


def _execute_call(call, cancel_event=None, excluded=None) -> str:
    """Run one tool call, first rejecting one whose arguments the model
    malformed.

    A provider that cannot parse a tool call's arguments hands back
    `raw_arguments` instead of raising, because raising kills the whole task —
    observed as a worker dying outright with "Extra data: line 1 column 946",
    naming neither the tool nor the problem. Turning it into an ordinary tool
    ERROR instead lets the model see what it sent and correct itself on the
    next turn, and the wording deliberately matches _USAGE_ERROR_MARKERS so the
    mistake becomes a durable lesson rather than a recurring surprise.
    """
    if getattr(call, "raw_arguments", None) is not None:
        return (
            f"error: invalid arguments for '{call.name}' — the arguments you sent were "
            f"not valid JSON, so nothing was run. You sent: {call.raw_arguments[:400]}. "
            "Send this call again with well-formed JSON arguments."
        )
    # Tools excluded from this run (manager-only task controls, for a worker)
    # were only ever HIDDEN from the tool list; the registry still executed
    # them if the model named one anyway. A worker did exactly that — fetched
    # start_task's schema via get_tool_schema, called start_task, and would
    # have spawned a copy of itself but for the duplicate guard. Refuse here,
    # where every call passes, and keep get_tool_schema from disclosing them.
    excluded = excluded or set()
    if call.name in excluded:
        try:
            from .tools import policy as _tool_policy
            from .tools.registry import _REGISTRY as _all_tools

            _t = _all_tools.get(call.name)
            _denied = _tool_policy.refusal(_t, call.arguments) if _t is not None else None
            if _denied:
                return _denied
        except Exception:
            pass
        return (
            f"error: tool '{call.name}' is not available in this run — it is reserved "
            "for the manager loop. You are a background worker: do the work yourself "
            "with the tools you have; do not dispatch, list, check on or cancel tasks."
        ) if call.name in MANAGER_ONLY_TOOLS else (
            f"error: you are the manager and do not do work yourself, so '{call.name}' "
            "was not run. Put this in start_task (a short title, the full instruction in "
            "request) and tell the person it has started."
        )
    if call.name == "get_tool_schema" and excluded:
        wanted = [n for n in (call.arguments.get("tool_names") or []) if n not in excluded]
        if not wanted:
            return (
                "error: those tools are not available in this run (manager-only). "
                "Use the tools listed for you."
            )
        call.arguments = {**call.arguments, "tool_names": wanted}
    left = _quick_left.get()
    if left is not None and call.name in MANAGER_QUICK_TOOLS:
        return _run_quick(call, cancel_event, left)
    from . import proc_guard

    with proc_guard.tool_scope():
        return execute(call.name, call.arguments, cancel_event=cancel_event)


def _run_quick(call, cancel_event, left: list) -> str:
    """An instant tool call made by the manager itself. Refused when it is not
    instant by nature, when this turn's few quick calls are used, or when it runs
    past its time limit (the call then finishes on its own; the manager moves on)."""
    allowed, seconds = _QUICK_RULES[call.name]
    if call.name == "app_accounts" and str((call.arguments or {}).get("action") or "") not in allowed:
        return "error: renaming or disconnecting an account is work for a background task (start_task)."
    if call.name == "lookup" and str((call.arguments or {}).get("action") or "") not in allowed:
        return ("error: saving, probing or changing a lookup is work for a background task. Start one "
                "(start_task) with the instruction; only running a saved lookup is quick enough to do here.")
    if left[0] <= 0:
        return ("error: you have used this turn's quick calls. If more is needed, put it in start_task "
                "and tell the person it has started.")
    if call.name == "web_search":
        left[1] -= 1
        if left[1] < 0:
            return ("error: that is more searching than a quick answer needs. Answer from what you have if it settles "
                    "the question; if it needs real research, put it in start_task and say it has started.")
    left[0] -= 1
    box: dict = {}

    def work():
        try:
            box["out"] = execute(call.name, call.arguments, cancel_event=cancel_event)
        except Exception as exc:  # noqa: BLE001
            box["out"] = f"error: {str(exc)[:200]}"

    ctx = contextvars.copy_context()
    th = threading.Thread(target=ctx.run, args=(work,), daemon=True)
    th.start()
    th.join(seconds)
    if th.is_alive():
        return (f"error: that is taking longer than a quick answer allows (over {int(seconds)} s). "
                "Start a background task for it (start_task) and tell the person it has started.")
    return box.get("out", "error: no result")


def _check_progress(
    provider,
    *,
    goal: str,
    turns_used: int,
    action_history: list[dict],
    extra_notes: str = "",
):
    """Ask the inspector whether this run is still making progress.

    Returns (verdict, report): verdict is "progress", "stuck", or "unknown"
    (the inspector failed or timed out — no evidence either way, so the run
    just continues). The report carries DONE/REMAINING for a stop message."""
    ctx = TurnLimitInspectionContext(
        goal=goal,
        turns_used=turns_used,
        turn_budget=0,
        extension_round=0,
        action_history=list(action_history),
        extra_notes=extra_notes,
    )
    result = inspect_turn_limit(ctx, provider=provider)
    if getattr(result, "fallback", False):
        return "unknown", result.report()
    return ("stuck" if result.stuck else "progress"), result.report()


def _estimate_tokens(messages) -> int:
    total = 0
    for m in messages:
        total += len(m.content or "")
        for tc in getattr(m, "tool_calls", None) or []:
            total += len(json.dumps(getattr(tc, "arguments", {}) or {}, default=str))
        for img in getattr(m, "images", None) or []:
            total += len(img)
    return total // 4


def _compact_context(messages, protect_from: int) -> int:
    """Clear older tool output (and old screenshots) once the conversation is
    large. Never touches the replayed history and request before
    `protect_from`, or the most recent _KEEP_RECENT_TOOL_RESULTS tool results.
    Returns how many messages were cleared."""
    if _estimate_tokens(messages) < _CONTEXT_COMPACT_AT_TOKENS:
        return 0
    target = int(_CONTEXT_COMPACT_AT_TOKENS * _CONTEXT_COMPACT_TO_FRACTION)
    tool_idx = [i for i in range(protect_from, len(messages)) if messages[i].role == "tool"]
    keep = set(tool_idx[-_KEEP_RECENT_TOOL_RESULTS:])
    cutoff = min(keep) if keep else len(messages)
    cleared = 0
    for i in range(protect_from, cutoff):
        m = messages[i]
        changed = False
        if m.role == "tool" and i not in keep and len(m.content or "") > len(_CLEARED_TOOL_RESULT):
            m = dataclasses.replace(m, content=_CLEARED_TOOL_RESULT)
            changed = True
        if getattr(m, "images", None):
            m = dataclasses.replace(m, images=[])
            changed = True
        if changed:
            messages[i] = m
            cleared += 1
            if _estimate_tokens(messages) <= target:
                break
    return cleared


def _run_parallel(calls, source, on_tool_start, cancel_event, excluded=None) -> list[tuple[str, int]]:
    """Execute a batch of independent tool calls concurrently.

    Returns (result, duration_ms) per call, in the SAME ORDER as `calls` — the
    conversation the model sees, the action log, and the status output all stay
    deterministic regardless of which call finishes first.
    """
    from . import ui

    _status(f"running {len(calls)} tool calls in parallel...")
    for call in calls:
        _status(f"using tool: {call.name}({_preview(call.arguments, max_len=None)})")
    if on_tool_start:
        # Once per DISTINCT tool, not once per call: in voice mode this hook
        # speaks a progress phrase, and a fan-out of N calls to one tool would
        # otherwise say the same sentence N times.
        for name in dict.fromkeys(c.name for c in calls):
            on_tool_start(name)

    def _one(call) -> tuple[str, int]:
        # ui's run label is thread-local, so re-apply it here or this call's
        # status lines lose their "┃ t1 <title>" grouping. (The scratchpad's
        # ContextVar comes across via the copied context below.)
        ui.set_run_label(source)
        started = time.monotonic()
        try:
            result = _execute_call(call, cancel_event=cancel_event, excluded=excluded)
        except Exception as exc:  # execute() already traps, but a pool thread must never die
            result = f"error: {exc}"
        return result, int((time.monotonic() - started) * 1000)

    outcomes: list[tuple[str, int] | None] = [None] * len(calls)
    with ThreadPoolExecutor(max_workers=min(len(calls), _MAX_PARALLEL_TOOLS)) as pool:
        futures = {}
        for index, call in enumerate(calls):
            # copy_context() on THIS thread so the pool thread inherits the
            # scratchpad key (a ContextVar isn't inherited by a new thread).
            futures[pool.submit(contextvars.copy_context().run, _one, call)] = index
        for future in as_completed(futures):
            outcomes[futures[future]] = future.result()
    return [o for o in outcomes if o is not None]


# Captured so the default (judgment) provider path can tell when a test has
# replaced load_provider (the long-standing model-stubbing seam) and use that
# stub instead of resolving a real capable provider.
_ORIGINAL_LOAD_PROVIDER = load_provider


def _provider_is_patched() -> bool:
    return load_provider is not _ORIGINAL_LOAD_PROVIDER


_WORKER_SOURCE_KINDS = ("task", "schedule", "watcher", "ephemeral", "initiative")


def _worth_learning_from(source, query: str, action_records: list[dict], exchange_id: int) -> bool:
    """Novelty gate for the post-run learners (see memory/learning_gate.py)."""
    try:
        from .memory import learning_gate

        had_errors = any(r.get("status") != "ok" for r in action_records)
        return learning_gate.should_learn(
            source, query, had_errors=had_errors, kind="learn", exchange_id=exchange_id,
        )
    except Exception:
        return True


def _quota_record(usage_totals: dict) -> None:
    """Add this run's token usage to the user's daily ledger (production only,
    best-effort — see quota.py). Outcome evals read the same totals here."""
    try:
        from .evals import sandbox as _sandbox

        _sandbox.note_usage(usage_totals)
    except Exception:
        pass
    try:
        from . import quota

        quota.record(usage_totals)
    except Exception:
        pass


# A model-API blip (connection reset, timeout, 429, 5xx/overloaded) used to end
# the whole run: 22 tasks in one week failed with "Connection error." mid-way,
# throwing away up to an hour of progress, because the SDKs' own retries give
# up within seconds. Transient errors are now retried with backoff: a worker
# rides out a few minutes of outage, the user-facing loop only ~15 seconds
# (someone is waiting). Anything else (bad request, auth, not found) still
# raises at once.
_TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
_TRANSIENT_NAMES = {
    "APIConnectionError", "APITimeoutError", "RateLimitError", "InternalServerError",
    "ServiceUnavailableError", "OverloadedError", "ConnectError", "ReadTimeout",
    "RemoteProtocolError", "ConnectionError", "TimeoutError",
}
_RETRY_DELAYS_PATIENT = (2, 5, 10, 20, 30, 45, 60, 60, 60)   # ~4.9 min
_RETRY_DELAYS_FOREGROUND = (1, 3, 8)                          # ~12 s


def _note_eval_turn(n_calls: int) -> None:
    """Tell an active eval sandbox that a model response with n tool calls is
    about to run (steering tests grade calls per turn). One ContextVar read
    when no eval is running."""
    if not n_calls:
        return
    try:
        from .evals import sandbox as _sandbox

        _sandbox.note_turn(n_calls)
    except Exception:
        pass


def _is_transient_api_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return status in _TRANSIENT_STATUS
    return any(c.__name__ in _TRANSIENT_NAMES for c in type(exc).__mro__)


def _complete_with_retry(provider, messages, tools, system, cancel_event=None, *, patient: bool,
                         show_text: bool = False):
    """provider.complete, retried through transient API failures. Returns None
    if the run was cancelled while waiting. ``show_text`` (the run's own model
    call only) lets the adapter show the reply as it is written, when the run
    has somewhere to show it."""
    delays = _RETRY_DELAYS_PATIENT if patient else _RETRY_DELAYS_FOREGROUND
    attempt = 0
    while True:
        try:
            from .providers import hints as _hints

            sink = _hints.run_sink.get() if show_text else None
            if sink is None:
                return provider.complete(messages, tools=tools, system=system)
            sink.begin()              # each attempt and each step starts the shown text afresh
            token = _hints.text_sink.set(sink)
            try:
                return provider.complete(messages, tools=tools, system=system)
            finally:
                _hints.text_sink.reset(token)
        except Exception as exc:
            if attempt >= len(delays) or not _is_transient_api_error(exc):
                raise
            delay = delays[attempt]
            attempt += 1
            first = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:120]
            _status(f"model API error ({first}); retrying in {delay}s "
                    f"(attempt {attempt}/{len(delays)})")
            if cancel_event is not None:
                if cancel_event.wait(delay):
                    return None
            else:
                time.sleep(delay)



_ACCOUNT_PROBLEM_TTL = 6 * 3600


def _switch_provider_after_failure(exc, provider, tried: list[str]):
    """When the model provider itself refuses the call (out of credits, key
    rejected, model gone, still down after retries), hand the run to the next
    configured provider instead of failing the person's turn. Returns
    (provider, provider_name), or None for an error that isn't the provider's
    (re-raised unchanged). When no provider is left, raises ProviderUnavailable
    so the caller is told which model failed and why, not a raw API error."""
    import itertools

    from . import provider_errors
    from .config import (
        fallback_providers,
        mark_provider_unhealthy,
        provider_key,
        role_candidates,
    )

    reason = provider_errors.classify(exc)
    if reason is None:
        return None
    key = provider_key(provider)
    if key is None:  # a test stand-in: nothing sensible to fall back to
        return None
    # Remember this provider refused (out of credits / bad key) so role
    # selection stops picking it until it recovers.
    # An empty balance or a rejected key does not fix itself in ten minutes:
    # retrying that often made a turn stall on a failed call several times an
    # hour. Those are skipped for hours; anything else for the usual window.
    if reason in (provider_errors.OUT_OF_CREDITS, provider_errors.AUTH):
        mark_provider_unhealthy(key, ttl=_ACCOUNT_PROBLEM_TTL)
    else:
        mark_provider_unhealthy(key)
    if key not in tried:
        tried.append(key)
    detail = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:300]
    # Prefer the judgment order (next-best CAPABLE model) for the continuation,
    # then the generic configured order. The first match returns immediately.
    for alt_key, alt in itertools.chain(
        role_candidates("judgment", exclude=set(tried)),
        fallback_providers(exclude=set(tried)),
    ):
        _status(f"{provider_errors.display_name(key)} failed ({reason}: {detail[:120]}); "
                f"continuing with {provider_errors.display_name(alt_key)}")
        return alt, type(alt).__name__
    first = tried[0]
    raise provider_errors.ProviderUnavailable(first, reason, detail, tried) from exc

def warm_up() -> None:
    """Pay the cold-start costs before the first person asks: the tool
    registry, the embeddings client and the vector store connection. Measured:
    the first relevant_memories() of a process took 2.6 s, the next 0.2 s.
    Best-effort; meant for a daemon thread at server start."""
    try:
        from .tools import load_tools

        load_tools()
    except Exception:
        pass
    try:
        from .memory import embeddings, store

        embeddings.embed("warm up")
        store.vector_available()
    except Exception:
        pass


def _is_worker_source(source) -> bool:
    """Whether this run is a background worker (dispatched by the manager, a
    schedule, or a watcher) rather than the user-facing loop."""
    return bool(source) and str(source).split(":", 1)[0] in _WORKER_SOURCE_KINDS


def _gather_preflight(
    query: str,
    tool_names: list[str],
    *,
    source: str | None = None,
    conversation_id: str | None = None,
    quick: bool = False,
) -> tuple[list, str, str, str, str, str, str, str, str, str]:
    """Gather the independent pre-flight context blocks concurrently.

    Returns
    ``(turns, memory_context, workflows, lessons, project_block, work_block,
    saved_workflow_block, sitemap_block, appmap_block, global_block,
    knowledge_block)``.

    Each submission runs under a *fresh* ``contextvars.copy_context()`` so
    ``user_scope`` (and any other ContextVar bound on this thread) reaches the
    pool workers. A bare ``ThreadPoolExecutor`` thread starts with an empty
    context, which would otherwise fall ``effective_user_id()`` back to the
    owner — the exact leak measured on the live box. Same pattern as
    ``_run_parallel``; a single Context object must not be entered by two
    threads at once, so every submit gets its own copy.
    """
    from . import app_memory as _app_memory
    from . import global_memory as _global_memory
    from .memory import knowledge as _knowledge
    from . import projects as _projects
    from . import site_memory as _site_memory

    with ThreadPoolExecutor(max_workers=11) as pool:  # one per lookup: nothing queues
        # Chat threads pass conversation_id so history is the opened chat, not
        # the global recent window. Voice / REPL / one-shot / workers leave it
        # None and keep the existing recent_turns() behaviour unchanged.
        # A background WORKER never replays the conversation. Its brief is
        # self-contained by contract (see manager_addendum), and the replay is
        # actively harmful: the manager's last exchanges — "Relaunched — task
        # t8 is running, I'll report back when it's done" — arrive as the
        # worker's OWN prior assistant turns, so the worker concludes the work
        # is already in flight, calls list_tasks, sees itself, and finishes
        # instantly with "it's already live". That is the exact real failure:
        # tasks that "start but complete quickly", done nothing.
        def _submit(fn, *args):
            return pool.submit(contextvars.copy_context().run, fn, *args)

        if _is_worker_source(source):
            f_turns = None
        elif conversation_id:
            f_turns = _submit(history.turns_for_conversation, conversation_id)
        else:
            f_turns = _submit(history.recent_turns)
        # Quick turns skip the memory rerank (a model call); the normal path
        # keeps the plain one-argument call so existing seams stay valid.
        if quick:
            f_memory = _submit(lambda: retrieval.relevant_memories(query, rerank=False))
        else:
            f_memory = _submit(retrieval.relevant_memories, query)
        f_workflows = _submit(retrieval.learned_workflows)
        f_lessons = _submit(retrieval.tool_lessons, tool_names)
        f_projects = _submit(_projects.prompt_block)
        f_work = _submit(history.recent_work)
        f_saved_workflows = _submit(saved_workflows.relevant_workflows, query)
        f_sitemaps = _submit(_site_memory.maps_for_query, query)
        f_appmaps = _submit(_app_memory.maps_for_query, query)
        f_global = _submit(_global_memory.relevant_block, query, set(tool_names))
        f_knowledge = _submit(_knowledge.relevant_knowledge, query)
        turns = f_turns.result() if f_turns is not None else []
        memory_context = f_memory.result()
        workflows = f_workflows.result()
        lessons = f_lessons.result()
        project_block = f_projects.result()
        work_block = f_work.result()
        saved_workflow_block = f_saved_workflows.result()
        sitemap_block = f_sitemaps.result()
        appmap_block = f_appmaps.result()
        global_block = f_global.result()
        knowledge_block = f_knowledge.result()

    return (
        turns,
        memory_context,
        workflows,
        lessons,
        project_block,
        work_block,
        saved_workflow_block,
        sitemap_block,
        appmap_block,
        global_block,
        knowledge_block,
    )


def _build_tool_list(
    unlocked: set[str], exclude: set[str], query: str = ""
) -> list[dict] | None:
    # Pick up a tool edited mid-run — by cursor_agent, claude_code, or by hand.
    # This is built fresh every turn, so a tool aanya just fixed is usable on
    # her very next call instead of after a restart. Cheap: unchanged modules
    # cost one stat() each and are not re-executed.
    load_tools()
    full = [s for s in all_schemas() if s["name"] not in exclude]
    if not full:
        return None

    meta = [s for s in full if s["name"] in _ALWAYS_FULL_TOOLS]
    content = [s for s in full if s["name"] not in _ALWAYS_FULL_TOOLS]

    mode = _disclosure_mode()
    if mode == "full" or len(content) <= _LIGHTWEIGHT_DISCLOSURE_THRESHOLD:
        return full

    if mode == "core":
        chosen = set(unlocked) | _CORE_TOOLS | tool_selection.stable_usage_top(_CORE_USAGE_TOP_N)
        unlocked = tool_selection._expand_families(chosen, tool_families())
    else:
        # lightweight: a small per-request budget of full schemas, scored from
        # recent use and how well each tool's own description matches the
        # request. Anything unlocked via get_tool_schema this run stays unlocked.
        unlocked = unlocked | tool_selection.select_full_schema_tools(
            query, content, always=set(unlocked), families=tool_families()
        )

    result = list(meta)
    for schema in content:
        if schema["name"] in unlocked:
            result.append(schema)
            continue
        desc = _stub_description(schema["description"]) if mode == "core" else schema["description"]
        result.append(
            {
                "name": schema["name"],
                "description": (
                    desc + f" Call get_tool_schema(['{schema['name']}']) first to see its exact "
                    "parameters before calling it."
                ),
                "parameters": {"type": "object", "properties": {}},
            }
        )
    return result


_CONTEXT_OPEN = "[Context assembled by aanya's own memory system for this request — background for you, NOT something the user typed]"
_CONTEXT_CLOSE = "[End of context]"


def _speaks_to_everyday_user() -> bool:
    """True when the caller is a signed-in user other than the owner. The
    owner (and a run with no resolved user, e.g. the local CLI) keeps the
    technical voice."""
    from . import user_scope

    uid = user_scope.current_user_id()
    return uid is not None and not user_scope.is_owner(uid)


_PERSON_CACHE: dict = {}
_PERSON_CACHE_TTL_S = 300.0


def forget_person(user_id) -> None:
    """Drop the cached line about one person (their account details changed)."""
    from . import user_time

    user_time.forget(user_id)
    for key in list(_PERSON_CACHE):
        if str(key) == str(user_id):
            _PERSON_CACHE.pop(key, None)


def _profile_line(profile: dict | None) -> str:
    """The optional details a person entered about themselves, as one sentence."""
    if not profile:
        return ""
    parts = []
    place = ", ".join(p for p in (profile.get("city"), profile.get("country")) if p)
    if place:
        parts.append(f"lives in {place}")
    if profile.get("timezone"):
        parts.append(f"time zone {profile['timezone']}")
    if profile.get("gender"):
        parts.append(f"gender: {profile['gender']}")
    line = " They told us in their account settings: " + "; ".join(parts) + "." if parts else ""
    # The language is a choice they made, not a fact about them: it decides
    # what you reply in, whatever language their message happens to be in.
    language = str(profile.get("language") or "").strip()
    if language:
        line += (
            f" They chose {language} as the language you reply in. Write your replies "
            f"in {language}, in its own script, even when their message is in another "
            "language. Keep names, code, commands and quoted text as they are. Use "
            "another language only when they ask for it in this conversation."
        )
    return line


def _person_block() -> str:
    """Who the signed-in person is — name and email from their account — so
    the model addresses them, and signs anything written on their behalf,
    as THEM. Without this a stranger was never named anywhere in the prompt,
    and the model fell back to guessing from whatever name it could see
    (an eval signed a new user's email with the owner's name).

    Only for a real account: the owner pseudo-user (master token) and a run
    with no resolved user have no row. Per-request context, not the cached
    system prefix, because it differs per person. Cached per user for a few
    minutes so it is not a database read on every turn; a store outage just
    leaves the line out."""
    from . import user_scope

    uid = user_scope.current_user_id()
    if uid is None or user_scope.is_owner_identity(uid):
        return ""
    now = time.monotonic()
    hit = _PERSON_CACHE.get(uid)
    if hit and now - hit[0] < _PERSON_CACHE_TTL_S:
        return hit[1]
    text = ""
    try:
        from . import auth_store

        row = auth_store.get_user(uid)
        if row:
            name = str(row.get("display_name") or "").strip()
            email = str(row.get("email") or "").strip()
            who = name or email
            if who:
                text = (
                    f"The person you are talking to is {who}"
                    + (f" ({email})" if name and email else "")
                    + ". Use their name when it helps; sign anything written on their "
                    "behalf with their name, never anyone else's; and never assume "
                    "facts about them that they or your memory have not given you."
                )
                text += _profile_line(auth_store.get_profile(uid))
    except Exception:
        text = ""
    _PERSON_CACHE[uid] = (now, text)
    return text


_LISTEN_CACHE: dict = {}
_LISTEN_CACHE_TTL_S = 15.0


def _listen_block() -> str:
    """While aanya is listening to a conversation for this person, say so in
    the request context, so "what did they just say" is read from the live
    transcript instead of answered from nothing. One small query, cached
    briefly per user; a store outage leaves the line out."""
    try:
        from . import user_scope
        from .listen import store as _listen_store

        uid = user_scope.current_user_id()
        now = time.monotonic()
        hit = _LISTEN_CACHE.get(uid)
        if hit and now - hit[0] < _LISTEN_CACHE_TTL_S:
            return hit[1]
        row = _listen_store.active()
        text = ""
        if row:
            mins = max(0, int((row.get("duration_ms") or 0) // 60000))
            text = (
                f"You are LISTENING to a conversation on the person's computer right now (conversation "
                f"#{row['id']}, about {mins} minute(s) heard). If they ask about what is being or was just said, "
                f"read it with listen(action='get', session_id={row['id']}, last_minutes=... or query=...). "
                "Stop only when they ask."
            )
        _LISTEN_CACHE[uid] = (now, text)
        return text
    except Exception:  # noqa: BLE001
        return ""


_GITHUB_CACHE: dict = {}
_GITHUB_CACHE_TTL_S = 60.0


def _github_block() -> str:
    """Whether aanya may act on this person's GitHub — a FACT for the manager,
    put in front of it before it dispatches anything, so the consent question
    is asked up front by the one role that can ask.

    Why a fact and not a guess about the request: a worker that hits "not
    connected" has nobody to ask (`ask_user` is manager-only), and the manager
    only learned that from the worker's report — which in a real run never
    came, because the worker shipped repository files by hand and reported
    success. Telling the manager the state in advance is what lets it ask
    before any worker runs, without anything in the code deciding what counts
    as "repository work".

    Only on the shared server for a confined person (the owner/dev runs use the
    machine's own git). Per-request context, not the cached prefix. Cached per
    user briefly; a store outage leaves the line out."""
    try:
        from . import github_link, user_scope
        from .tools import policy

        if not policy.enforced() or not github_link.configured():
            return ""
        uid = user_scope.current_user_id()
    except Exception:  # noqa: BLE001
        return ""
    if uid is None:
        return ""
    now = time.monotonic()
    hit = _GITHUB_CACHE.get(uid)
    if hit and now - hit[0] < _GITHUB_CACHE_TTL_S:
        return hit[1]
    text = ""
    try:
        if github_link.connected(uid):
            login = github_link.login(uid) or "this person"
            text = (
                f"GitHub: connected as {login}. Work on one of their repositories goes through git_repo "
                "(clone into their workspace, the coding agent works there, commit, push, pull request)."
            )
        else:
            text = (
                "GitHub: this person's GitHub is NOT connected to aanya. Any work that touches one of their "
                "repositories (clone, edit, commit, push, pull request) first needs their consent: before "
                "dispatching it, ask them in one plain sentence whether aanya may connect to their GitHub "
                "(read and push to their repositories), give them the git_repo connect link when they agree, "
                "and dispatch only once git_repo(action='status') says connected. A background worker cannot "
                "ask and is stopped at that point. Work on plain files that are not a repository needs no GitHub."
            )
    except Exception:  # noqa: BLE001
        text = ""
    _GITHUB_CACHE[uid] = (now, text)
    return text


def _with_request_context(query: str, context_parts: list[str]) -> str:
    """The current request with its per-request context attached IN the
    message, clearly fenced off from the user's own words.

    This is what keeps the system message (and therefore the cached prefix)
    free of anything that changes per request. The replayed history is built
    from the logged raw `query`, never from this wrapped text, so earlier
    turns stay byte-stable from one run to the next as well."""
    parts = [p for p in context_parts if p and p.strip()]
    if not parts:
        return query
    return (
        _CONTEXT_OPEN + "\n\n" + "\n\n".join(parts) + "\n\n" + _CONTEXT_CLOSE
        + "\n\nThe user's request:\n" + query
    )


def run(
    query: str,
    voice: bool = False,
    on_tool_start: Callable[[str], None] | None = None,
    on_tool_result: Callable[[str, str], None] | None = None,
    manager: bool = False,
    source: str | None = None,
    cancel_event: "threading.Event | None" = None,
    thought_source: Callable[[], list[str]] | None = None,
    exclude_tools: set[str] | None = None,
    conversation_id: str | None = None,
    profile: str | None = None,
    extra_context: str | None = None,
    on_text: Callable[[dict], None] | None = None,
) -> str:
    """`on_text`, when given, receives the reply as the model writes it:
    {"type": "reply_start"} at the start of each model call and
    {"type": "reply_delta", "text": ...} for each piece. It is a preview: the
    returned string is still the answer (it may differ, since the final text
    is cleaned up after the model finishes).

    `profile` shapes how the run may work: None (default) or "code" — a
    task whose work is implementing/changing code in a repository, which must
    be delegated to a coding agent rather than done by hand (see
    _HandWorkGuard)."""
    from . import ui

    # Production only (quota.enabled()): a user-initiated turn is refused with
    # a plain-language answer once the user has spent today's allowance. A
    # worker/schedule/watcher run is never refused mid-flight — its dispatch
    # was checked when it was admitted. Dev: quota.check() returns at once.
    if not _is_worker_source(source):
        from . import quota as _quota

        try:
            _quota.check()
        except _quota.QuotaExceeded as _exc:
            return _exc.message

    # Outward-action confirmations (orchestrator/confirmations.py): the gate
    # reads this run's request to see what the person already asked for, and a
    # user-facing turn counts as the person replying to any pending hold.
    from . import confirmations as _confirm

    _confirm_token = _confirm.set_request(query)
    if not _is_worker_source(source):
        try:
            from . import user_scope as _us

            _confirm.note_user_turn(_us.effective_user_id(), query)
        except Exception:
            pass

    ui.set_run_label(source)  # group this run's status lines (worker vs manager)
    # Explicit per-turn routing ("ask Claude for this", "use OpenAI", …) —
    # override applies to THIS run only; default MODEL_PROVIDER is untouched
    # and the next run loads it again. Never inferred, never persisted.
    override = detect_provider_override(query)
    # Judgment work — the manager turn, planning, background workers — uses the
    # best capable provider (Claude > OpenAI > DeepSeek, first configured and
    # healthy; see config.provider_for_role). An explicit per-turn override
    # ("ask OpenAI for this") still wins and applies to THIS run only.
    # load_provider() with no args is kept on the override-less path when a
    # monkeypatch has replaced it, so existing test stubs work unchanged.
    if override is not None:
        provider = load_provider(override)
    elif _provider_is_patched():
        provider = load_provider()
    else:
        from .config import provider_for_role
        provider = provider_for_role("judgment")
    provider_name = type(provider).__name__
    if override:
        _status(f"routing this turn to {override}...")
    # Manager-only tools (start_task, etc.) are hidden from ordinary runs and
    # from workers — only the manager loop (manager=True) sees them, so a
    # background worker can't recursively spawn more tasks.
    excluded = set(exclude_tools or set())
    if not manager:
        excluded |= MANAGER_ONLY_TOOLS
    else:
        # The manager never does work itself: anything that is not a task
        # control, a question to the person, or a note to memory is the
        # workers' job. A manager busy in a long tool call blocks every
        # message behind it (and, on the shared server, every other person's
        # turn that waits on this one's slot).
        try:
            excluded |= {
                s["name"] for s in (all_schemas() or [])
                if s["name"] not in MANAGER_INLINE_TOOLS and s["name"] not in MANAGER_ONLY_TOOLS
                and s["name"] not in MANAGER_QUICK_TOOLS
            }
        except Exception:
            pass
    # Shared production server: do not even offer the model tools that act on
    # the server itself (the registry refuses them regardless). Empty in dev
    # and for the owner. See tools/policy.py.
    try:
        from .tools import policy as _tool_policy
        from .tools.registry import _REGISTRY as _all_tools

        excluded |= _tool_policy.hidden_tools(list(_all_tools.values()))
    except Exception:
        pass
    # workspace_shell is the shell for a person's folder on the shared server.
    # Where there is no such folder (dev, the owner) run_shell already runs
    # where the files are, so the model is not offered a second shell.
    try:
        from . import user_workspace as _uw

        if not _uw.confined():
            excluded.add("workspace_shell")
    except Exception:
        pass
    # Everything the prompt needs is gathered CONCURRENTLY. These lookups
    # are independent read-only queries — none feeds another — and `store`
    # opens its own connection per call rather than sharing one, so running
    # them together is safe and returns exactly what running them in sequence
    # did. Serially they were the whole pre-flight cost, dominated by
    # relevant_memories' embedding round trip; now the rest hides behind it.
    # ContextVars (user_scope, scratchpad, …) are copied into each pool
    # worker inside _gather_preflight — a bare ThreadPoolExecutor thread
    # would otherwise start empty and assemble the owner's context.
    tool_names = [s["name"] for s in (all_schemas() or []) if s["name"] not in excluded]
    # How much work this request deserves, from the person's own words
    # (effort.py). Assessed before the preflight so a quick turn can skip the
    # memory rerank's model call.
    from . import effort as _effort

    effort_level = _effort.assess(query)
    # How hard the model should think, as a per-run hint the OpenAI adapter
    # reads (providers/hints.py): 'low' for a turn someone is waiting on,
    # the API default for deep requests and background work. Reset with the
    # rest of the run's context below.
    from .providers import hints as _hints

    _effort_hint_token = _hints.set_reasoning_effort(
        _hints.effort_for_run(effort_level, _is_worker_source(source))
    )
    from . import diagrams as _diagrams

    # Drawings are made by their own workers while the reply keeps streaming
    # (diagrams.py); the scanner sits between the model's text and the caller.
    _diag = _diagrams.Scanner(on_text)
    _diag_token = _diagrams.current.set(_diag)
    _sink_token = _hints.run_sink.set(_hints.TextSink(_diag.on_event) if on_text is not None else None)
    # Whether the model should think before it writes (thinking.py). Asked
    # now, so the small model answers while the context below is fetched.
    from . import thinking as _thinking

    _think = _thinking.Decision(query, effort_level, _is_worker_source(source))
    _stage_rt = stage_log.begin_run()
    _pf0 = time.monotonic()
    (
        turns,
        memory_context,
        workflows,
        lessons,
        project_block,
        work_block,
        saved_workflow_block,
        sitemap_block,
        appmap_block,
        global_block,
        knowledge_block,
    ) = _gather_preflight(
        query, tool_names, source=source, conversation_id=conversation_id,
        quick=(effort_level == _effort.QUICK),
    )
    _stage_rt.context_ms = (time.monotonic() - _pf0) * 1000
    stage_log.emit("chat: context ready", "memory, history, projects", _stage_rt.context_ms)
    _think_token = _hints.thinking.set(_think.result())
    stage_log.emit(f"chat: thinking {_think.value}", _think.why, _think.ms or None)

    # ---- Prompt layout, built for prompt caching -------------------------
    # Providers cache the longest request prefix that is byte-identical to a
    # previous request (DeepSeek/OpenAI/Gemini automatically; Anthropic up to
    # explicit breakpoints the adapter sets). So the request is laid out
    # strictly from most- to least-stable:
    #
    #   system message : stable prompt text, then slow-changing blocks
    #                    (projects, device, learned workflows, lessons) that
    #                    are identical across most runs. NO clock, NO
    #                    per-query memories, nothing that moves per turn.
    #   tools          : the full catalogue in registration order (see
    #                    _disclosure_mode) — identical across turns and runs.
    #   messages       : replayed conversation turns (append-only), then the
    #                    current request, which CARRIES the per-request
    #                    context (date/time, memories, site maps, recent work)
    #                    so that context never invalidates the system prefix.
    #   per turn       : only appends — assistant turn, tool results, and an
    #                    occasional short user note (progress check, loop
    #                    warning). Nothing earlier is ever rewritten.
    #
    # Before this, the clock sat in the first line of the system prompt with
    # microsecond precision, so every request started with a fresh byte and
    # nothing — not the 13k-token prompt, not the tool schemas — ever hit.
    system = load_stable_system_prompt(voice=voice, manager=manager)
    # Shared global know-how (production; see orchestrator/global_memory).
    # Right after the stable prompt and before any per-user block, so the
    # cached prefix is still shared by every user with the same tool set.
    try:
        from . import global_memory as _global_memory

        _core_global = _global_memory.core_block(set(tool_names))
    except Exception:
        _core_global = ""
    if _core_global:
        system += "\n\n" + _core_global
    if project_block:
        system += (
            "\n\nKnown projects (registered code bases you work on — when a request "
            "names one of these, even loosely or misspelled by voice transcription, "
            "use its path as the `workspace` for cursor_agent/claude_code/run_shell; "
            "never guess a different path):\n"
            + project_block
        )
    # Device bridge block — cheap in-memory registry read, "" when the brain
    # is local (so the prompt stays byte-identical on a Mac). Appended the
    # same way the other blocks are, so the model actually sees that a Mac is
    # (or isn't) connected and routes accordingly.
    from .device_routing import device_prompt_block

    _device_block = device_prompt_block()
    if _device_block:
        system += "\n\n" + _device_block
    # The person's saved servers and what was learned on each (machines.py).
    try:
        from . import machines as _machines

        _machines_block = _machines.prompt_block()
    except Exception:
        _machines_block = ""
    if _machines_block:
        system += "\n\n" + _machines_block
    if workflows:
        system += (
            "\n\nTool-workflows you've repeated often before (use as a hint to "
            "anticipate the natural next step, not a rule to follow blindly):\n"
            + workflows
        )
    # Lessons from calls that previously failed on a usage error. Scoped to the
    # tools actually available this run, so the hint stays small no matter how
    # many tools exist — and so a lesson only appears where it can be acted on.
    if lessons:
        system += (
            "\n\nThings you learned the hard way about calling these tools — you "
            "already hit these errors before, so don't repeat them:\n"
            + lessons
        )
    # Shared production server, non-owner: the owner-oriented instructions
    # above (own source tree, coding agents, local files) do not apply. A
    # stable per-class addendum, so the cache prefix stays shared among all
    # non-owner users. Empty/unused in dev and for the owner.
    try:
        from .tools import policy as _tool_policy

        if _tool_policy.enforced():
            from .system_prompt import production_addendum

            system += "\n\n" + production_addendum()
    except Exception:
        pass
    # Anyone who is not the owner is treated as a non-technical person, in
    # every deployment mode: no tool names, internals or "install Node" in
    # replies. Stable per class, so it does not disturb the cache prefix.
    try:
        if _speaks_to_everyday_user():
            from .system_prompt import everyday_user_addendum

            system += "\n\n" + everyday_user_addendum()
    except Exception:
        pass
    if source and str(source).split(":", 1)[0] == "whatsapp":
        # The turn is being answered over WhatsApp: write for a chat message,
        # and connect the person's apps via a link / an API key they send back
        # (see whatsapp_agent.py). A stable per-channel addendum, so WhatsApp
        # turns share a cache prefix with each other.
        try:
            from .system_prompt import whatsapp_addendum

            system += "\n\n" + whatsapp_addendum()
        except Exception:
            pass
    if profile == "code":
        # Appended LAST so the shared prefix above stays byte-identical with
        # every non-code run (prompt caching).
        system += (
            "\n\nTHIS IS A CODE TASK: the manager judged the implementation large enough that a "
            "coding agent working in the files will be faster than doing it by hand. Hand the "
            "implementation — reading the relevant source, making the changes, running the tests, "
            "committing/pushing if asked — to cursor_agent (or claude_code if the user asked for "
            "Claude Code or Cursor is unavailable) in ONE call with a short brief: the goal, what "
            "done looks like, the repo path as `workspace`, the git intent. Before that first agent "
            "call, post your plan with task_progress in two or three short lines so the person can "
            "see what is about to be built. Use your own shell/read "
            "calls for orientation and to verify its result (git status/log, a targeted test), not "
            f"to cat/sed/grep source into your context and edit it yourself; after about "
            f"{_CODE_PROFILE_HAND_CALLS} such calls without delegating you are reminded, and a "
            "worker that keeps hand-editing source is eventually refused. If no coding agent is "
            "available here, the task is yours to do by hand — do it, and never ask the person to "
            "install anything."
        )

    # ---- Per-request context: rides WITH the request, not in the system ---
    # (effort_level was assessed above, before the preflight.)
    try:
        from . import user_input as _ui_req

        _ui_req.set_request(query)  # lets ask_user check questions against the actual request
    except Exception:
        pass
    context_parts: list[str] = [datetime_block(), _effort.guidance(effort_level)]
    if _is_worker_source(source):
        context_parts.append(_WORKER_REPORT_NOTE)
        try:
            from . import client_surface as _worker_surface

            if _worker_surface.worker_note():
                context_parts.append(_worker_surface.worker_note().strip())
        except Exception:
            pass
    try:
        from . import user_workspace as _user_workspace

        _ws_block = _user_workspace.prompt_block()
        if _ws_block:
            context_parts.append(_ws_block)
    except Exception:  # noqa: BLE001
        pass
    try:
        context_parts.append(_person_block())
    except Exception:
        pass
    if not _is_worker_source(source):
        try:
            context_parts.append(_github_block())
        except Exception:
            pass
        try:
            context_parts.append(_listen_block())
        except Exception:
            pass
        try:
            from . import user_input as _user_input

            _approvals = _user_input.approvals_context(conversation_id)
            if _approvals:
                context_parts.append(_approvals)
        except Exception:
            pass
    if memory_context:
        context_parts.append(
            "Relevant things you already know about the user/project, from past sessions:\n"
            + memory_context
            + "\n\nThese memories are background context only. When the answer depends "
            "on live integration state (linked accounts, boards, auth status, current "
            "emails/events/contents), fetch it with the relevant tool rather than "
            "treating a remembered inventory as current — but only the state this "
            "request actually needs."
        )
    if saved_workflow_block:
        context_parts.append(
            "Saved workflow(s) that may apply to this request — captured automatically "
            "from a past task. Use ONLY if it genuinely matches what's being asked now "
            "(picking one is a judgment call, not a formality); if it's a real match, "
            "call run_workflow(workflow_id=..., params={...}) with the actual values "
            "this request needs instead of re-deriving everything from scratch. If "
            "nothing here really fits, ignore this and proceed normally:\n"
            + saved_workflow_block
        )
    if work_block:
        context_parts.append(
            "What you have been working on lately, newest first — use this to "
            "resolve which thing a bare reference means. A request like \"check the "
            "server\" or \"is it done\" almost always means the MOST RECENT one here, "
            "not whichever thing you happen to remember most about. If two candidates "
            "are genuinely plausible, say which one you picked in your reply so it can "
            "be corrected:\n"
            + work_block
        )
    if sitemap_block:
        context_parts.append(
            "What you already know about the website(s) this request touches — "
            "your own map from past visits. Use it to go STRAIGHT to the right page and "
            "read things the way that worked before, instead of re-crawling the site "
            "from scratch. When you discover something new and reusable about a site "
            "(a URL that opens a page, how to reach or read a thing, a selector that "
            "works), save it with site_note so the map keeps growing:\n"
            + sitemap_block
        )
    try:
        from . import lookups as _lookups

        _saved_lookups = _lookups.prompt_block()
    except Exception:
        _saved_lookups = ""
    if _saved_lookups:
        context_parts.append(_saved_lookups)
    if global_block:
        context_parts.append(global_block)
    if knowledge_block:
        context_parts.append(knowledge_block)
    if appmap_block:
        context_parts.append(
            "What you already know about CONTROLLING the app(s) this request touches "
            "(from driving them before, via desktop_control). Use it to go straight to what "
            "works — if a note says a control isn't in the accessibility tree, don't waste "
            "calls on find_element, go to vision (look_at_screen / click_where_vision_says) "
            "directly; if a note gives the working approach for an action, follow it. When "
            "you learn something new and reusable about an app, save it with app_note:\n"
            + appmap_block
        )
    if not _is_worker_source(source):
        # A turn from the phone app asks for a reply that can be skimmed.
        from . import client_surface as _client_surface

        _surface_note = _client_surface.request_note()
        if _surface_note:
            context_parts.append(_surface_note)
    if extra_context:
        # Caller-supplied, per-request guidance (e.g. WhatsApp onboarding state).
        # Rides with the request so the cached system/tools prefix is untouched.
        context_parts.append(extra_context)
    messages = turns + [Message(role="user", content=_with_request_context(query, context_parts))]
    unlocked_tools: set[str] = set()
    actions_taken: list[str] = []  # tool calls made this run, for introspection later
    action_records: list[dict] = []  # structured, one per tool call, for the actions table
    # Per-tool usage failures + the call that worked, so a mistake made once
    # becomes a durable lesson instead of being repeated every run.
    attempts: dict[str, dict] = {}

    # Per-task working scratchpad: give this run its own key so the task_note
    # tool appends to the right pad, and wipe it when the run ends (ephemeral).
    import uuid
    from .memory import scratchpad
    scratch_key = source or f"run:{uuid.uuid4().hex}"
    scratchpad.set_current(scratch_key)

    from . import outbound_files
    outbound_files.set_current(scratch_key)

    from . import conversations as conv_store
    from . import busy_marker

    # Signals the auto-reloader (a separate supervisor process — see
    # reloader.py) that real work is in flight here, so it can defer a
    # restart instead of killing an active tool loop (cursor_agent mid-edit,
    # a long shell command, ...) out from under itself. Covers both the
    # foreground manager's own turn and every background worker, since both
    # reach this same function.
    conv_token = conv_store.set_current_id(conversation_id)
    busy_marker.enter()
    # The manager's few instant calls (see MANAGER_QUICK_TOOLS). Set to None for everything
    # else, so a worker started from a manager turn can never inherit the limit.
    _quick_token = _quick_left.set([_QUICK_CALLS_PER_TURN, _QUICK_SEARCHES_PER_TURN] if manager else None)
    # A manager turn that starts background tasks keeps managing them: the
    # tasks join this mission and the supervisor checks in on them.
    from .tasks import supervisor as _supervisor

    mission_token = _supervisor.begin(query, conversation_id) if manager else None
    # Processes a background task's tools start are tracked, and whatever is
    # left running once the task is over is cleaned up (proc_guard). A turn in
    # the chat itself is not tracked: what you start there is meant to stay.
    from . import proc_guard as _proc_guard

    proc_run = _proc_guard.begin_run(source or "") if _is_worker_source(source) else None
    # Memories saved during this turn get its exchange as their source once
    # the turn is logged (see memory/provenance.py).
    from .memory import provenance as _provenance

    provenance_token = _provenance.begin()
    try:
        return _run_loop(
            provider, provider_name, messages, system, query, source,
            voice, on_tool_start, on_tool_result, cancel_event, excluded,
            unlocked_tools, actions_taken, action_records, scratch_key, attempts,
            conversation_id, thought_source=thought_source, profile=profile,
            effort_level=effort_level,
        )
    finally:
        _provenance.end(provenance_token)
        _confirm.reset_request(_confirm_token)
        if proc_run is not None:
            _proc_guard.end_run(*proc_run)
        if mission_token is not None:
            _supervisor.end(mission_token)
        busy_marker.leave()
        scratchpad.clear(scratch_key)
        scratchpad.set_current(None)
        _quick_left.reset(_quick_token)
        outbound_files.clear(scratch_key)
        outbound_files.set_current(None)
        conv_store.reset_current_id(conv_token)
        _hints.reset_reasoning_effort(_effort_hint_token)
        try:
            _hints.thinking.reset(_think_token)
        except (ValueError, NameError):
            _hints.thinking.set(None)
        try:
            _hints.run_sink.reset(_sink_token)
        except ValueError:
            _hints.run_sink.set(None)
        try:
            _diagrams.current.reset(_diag_token)
        except ValueError:
            _diagrams.current.set(None)


# Consecutive IDENTICAL tool calls (same tool, same arguments, same result)
# are a loop, not work. Warn the model after this many, and end the run after
# that many more. Real case: a worker ran `terminal(command=true)` 55 times
# in a row and only the turn cap stopped it — 55 turns for nothing.
# How a background run ends. Its last message is what the person reads (and
# hears, shortened) when the work finishes, so the shape matters more than for
# a chat reply.
_WORKER_REPORT_NOTE = (
    "Your final message is the report the person reads when this work finishes. Lead with the "
    "result in one or two sentences. Then say where it lives (the file path, link, branch and "
    "commit, or record you created or changed). Then anything you did not do, could not verify, "
    "or assumed, in a line each. Do not retell the steps you took. Keep it near 150 words unless "
    "the result itself is long (a document, a list they asked for).\n"
    "Someone is waiting, and each of your steps costs several seconds however small it is. So do as much as "
    "you can in each one: make every call that does not depend on another in the SAME response (all the "
    "searches, all the files to read, all the pages to fetch), and put a run of shell steps into one script "
    "that also prints what you need to check it, instead of one command per step. For research, search and "
    "read pages with web_search, several at once, rather than fetching them one by one in a shell. Stop when "
    "the result is good; do not polish or re-check what already passed."
)


class _BatchNudge:
    """Long background runs spent most of their time on round trips: 78% of worker steps on production made
    a single call (2026-12-15), and a step is about four seconds of waiting before any work happens. After a
    stretch of single-call steps this says so once, at the moment it matters, and again only much later."""

    _AFTER, _AGAIN = 7, 30
    _WORTH = {"run_shell", "workspace_shell", "terminal", "remote_shell", "web_search", "read_file", "view_image", "lookup", "everyday"}

    def __init__(self):
        self.singles = 0
        self.quiet = 0

    def step(self, calls) -> str | None:
        self.quiet = max(0, self.quiet - 1)
        if len(calls) != 1:
            self.singles = 0
            return None
        if calls[0].name not in self._WORTH:
            return None
        self.singles += 1
        if self.singles < self._AFTER or self.quiet:
            return None
        self.singles, self.quiet = 0, self._AGAIN
        return (f"Your last {self._AFTER} steps made one call each, and the person is waiting through every one. Plan the next "
                "few things together: send independent calls in one response, and write the remaining shell work as one "
                "script that does it all and prints what you need to check.")

_REPEAT_WARN_AT = 3
_REPEAT_ABORT_AT = 6

# A reply with no text AND no tool calls is not an answer — but the loop used
# to treat it as the final one, so the task was marked DONE with an empty
# result. Real case: a worker did 45 tool calls over 13 minutes of genuine
# reverse-engineering, the model then returned an empty message, and the task
# ended "done" with nothing to show. Nudge once; the second time in a row,
# fail LOUDLY with the reason instead of pretending the work is complete.
_EMPTY_REPLY_LIMIT = 2

# A reply that says an outward action is happening or done when this run called
# no tool at all. Judged by the small model, language and wording free; only
# asked for short tool-less replies, so ordinary chat pays nothing.
_UNBACKED_MAX_CHARS = 600


# Wording a reply needs before it can be claiming to have done something. Broad on purpose:
# the model decides; this only spares plain answers a round trip of their own.
_MAY_CLAIM_ACTION = re.compile(
    r"\b(i'?m|i am|i'?ve|i have|i'?ll|i will|i just|i went|i already|we'?re|we'?ve|let me|on it|done|all set|right away|one moment|"
    r"give me a|sending|sent|checking|checked|looking|pulling|fetching|working on|started|starting|scheduled|scheduling|set up|"
    r"setting|created|creating|booked|posted|saved|updated|deleted|added|kicked|filed|in progress|shortly|in a moment|back (?:to|with))\b", re.I)


# A promise to deliver, with nothing started: no judgement needed. "Still" is a
# report on work already running, which the model check below looks at.
_PROMISED = re.compile(
    r"\b(?:send|share|get back|have (?:it|that)|bring|drop|post)\b[^.?!\n]{0,70}\b(?:in a (?:moment|minute|bit|sec\w*)|shortly|right away|as soon as|once (?:it|that)|when (?:it|that)'?s)\b"
    r"|\b(?:one moment|give me a (?:moment|minute|sec\w*)|hang on|back in a (?:moment|minute))\b", re.I)

_UNBACKED_SYSTEM = (
    "An assistant wrote this reply WITHOUT having done anything. Would the person reading it believe that something "
    "has been done, is being done now, or will be sent to them shortly (a file, a check, a booking, a change)? "
    'YES also for "doing it now" and "I\'ll send it in a moment". NO when the reply itself is the whole answer (facts, '
    'advice, written text), or it asks or offers ("want me to...?"). Answer YES or NO.')


def _claims_unbacked_action(text: str) -> bool:
    """True when the reply states that something is being done or was done
    (sent, filed, checked, changed...) rather than drafting, asking or planning.
    Fails open: any error or doubt means False."""
    text = (text or "").strip()
    if not text or len(text) > _UNBACKED_MAX_CHARS:
        return False
    other_script = sum(1 for c in text if ord(c) > 0x2ff and c.isalpha()) > 10
    if not other_script and not _MAY_CLAIM_ACTION.search(text):
        return False          # a fact, an explanation, a greeting: nothing to check, and the person is waiting
    if _PROMISED.search(text) and not re.search(r"\bstill\b|\?\s*$|\byou (?:can|could)\b|^\s*>|\"", text, re.I | re.M):
        return True
    for attempt in (1, 2):
        try:
            return _judge_unbacked(text)
        except Exception as exc:  # noqa: BLE001
            print(f"[orchestrator] the did-she-do-it check failed (try {attempt}): {str(exc)[:160]}", file=sys.stderr)
    return False


_CJK = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]")


def _wrong_language(reply: str, asked: str) -> bool:
    """The model slipped into Chinese (it does, about once in a thousand
    replies) for someone who wrote nothing of the kind."""
    letters = sum(1 for c in reply or "" if c.isalpha())
    found = len(_CJK.findall(reply or ""))
    return found >= 4 and found > 0.15 * max(1, letters) and not _CJK.search(asked or "") and not re.search(
        r"chinese|japanese|korean|mandarin|kanji|translat", asked or "", re.I)


def _judge_unbacked(text: str) -> bool:
    from .config import provider_for_role
    from .providers import hints
    from .providers.base import Message

    t1 = hints.thinking.set("never")
    t2 = hints.max_output_tokens.set(4)
    try:
        res = provider_for_role("utility").complete(
            [Message(role="user", content=text)],
            system=_UNBACKED_SYSTEM,
        )
        return (res.content or "").strip().upper().lstrip("*\"'` ").startswith("Y")
    finally:
        hints.max_output_tokens.reset(t2)
        hints.thinking.reset(t1)


def _finish_reason(response) -> str:
    """Best-effort provider stop reason from the raw response, for the
    status line / failure report. Handles the OpenAI-shaped adapters
    (choices[0].finish_reason) and Claude (stop_reason); '' if unknown."""
    raw = getattr(response, "raw", None) or {}
    try:
        choices = raw.get("choices") or []
        if choices and isinstance(choices[0], dict) and choices[0].get("finish_reason"):
            return str(choices[0]["finish_reason"])
        if raw.get("stop_reason"):
            return str(raw["stop_reason"])
    except Exception:
        pass
    return ""


class _LoopBreaker:
    def __init__(self):
        self.last = None
        self.count = 0

    def note(self, call, result: str) -> int:
        """Record one executed call; return how many times in a row this
        exact call has now produced this exact result."""
        sig = (call.name, json.dumps(call.arguments, sort_keys=True, default=str), (result or "")[:500])
        if sig == self.last:
            self.count += 1
        else:
            self.last, self.count = sig, 1
        return self.count


# ---------------------------------------------------------------------------
# Information-gain circuit breaker (general, not per-scenario).
#
# _LoopBreaker catches the IDENTICAL call repeated. The worse, subtler failure
# is "thrashing by variation": different params, different pages, a fresh curl
# each time — the calls LOOK new, so the identical-call breaker never trips,
# but the RESULTS stop being new. The agent looks busy and learns nothing.
#
# Real case this was built from: a WhatsApp send returned "accepted" on every
# attempt while the real block (a payment error) sat in one status field the
# agent never read — ~400 browser calls + 65 hand-rolled curls over ~30 turns,
# zero of which queried the authoritative status. The fix is general because it
# measures information GAIN, not call content: once recent results stop being
# novel, aanya is told to go read the system's own authoritative status for
# what it just did (a delivery/job/run status, a health endpoint, an error
# detail, logs) instead of guessing a cause or driving a UI — and if churn
# persists past that nudge, the (LLM) progress check is forced off its normal
# cadence. Nothing here names any service.
_INFO_WINDOW = 15            # look at the last N information-seeking calls
_INFO_MIN_NOVEL = 3          # fewer than this many novel results in the window = churning
_INFO_COOLDOWN = 10          # turns between repeated nudges/escalations
# Bookkeeping / introspection tools aren't information-gathering actions, so
# they shouldn't dilute the novelty window.
_INFO_META_TOOLS = {"get_tool_schema", "task_progress", "task_note",
                    "send_thought", "list_tasks", "task_status", "cancel_task"}
# Collapse the volatile parts of a result (ids, numbers, hashes, tokens,
# timestamps) so two results that differ ONLY in those are not counted as new
# information — "accepted" with a fresh wamid/id each time is not progress. A
# long alphanumeric run (>=12) is an identifier/token/hash, not a word (real
# words almost never run that long); any digit run is a count/timestamp.
_INFO_VOLATILE_RE = re.compile(r"[a-z0-9]{12,}|\d+", re.I)

_INFO_CHURN_NOTE = (
    "Your last several tool calls are producing results you have effectively already seen — "
    "you are cycling, not gathering new information. Varying HOW you try the same thing "
    "(different parameters, different pages, another hand-written request) still counts as "
    "cycling. Stop and change what you are doing:\n"
    "1. A response of 'accepted' / 'success' / '200' is only an ACKNOWLEDGEMENT, not proof "
    "the real effect happened. Do not treat it as success and do not theorise about why the "
    "effect is missing.\n"
    "2. The system you are acting on almost certainly exposes an AUTHORITATIVE status for "
    "what you just did — a delivery/job/run status, a health or status endpoint, an error "
    "detail, or logs. Find and READ that to learn the real reason, before any further "
    "attempt and before driving a UI to investigate an API problem.\n"
    "3. If you cannot reach such a status, stop and say exactly what you would need, or "
    "consult — do not keep trying variations."
)


def _result_fingerprint(tool: str, result: str) -> str:
    """Coarse shape of a tool result with volatile parts stripped."""
    s = _INFO_VOLATILE_RE.sub("#", (result or "").lower())
    s = re.sub(r"\s+", " ", s).strip()
    return tool + "|" + s[:160]


class _InfoGainTracker:
    """Flags 'thrashing by variation' by measuring result novelty, not call
    identity. check() returns 'none' | 'nudge' | 'escalate' once per cooldown
    while churning: a cheap nudge first, then force the LLM progress check."""

    def __init__(self):
        self._seen: set[str] = set()
        self._window: deque[bool] = deque(maxlen=_INFO_WINDOW)
        self._last_action_turn = -10_000
        self._nudged = False

    def update(self, call, result: str) -> None:
        if call.name in _INFO_META_TOOLS:
            return
        fp = _result_fingerprint(call.name, result)
        self._window.append(fp not in self._seen)
        self._seen.add(fp)

    def _churning(self) -> bool:
        return len(self._window) >= _INFO_WINDOW and sum(self._window) < _INFO_MIN_NOVEL

    def check(self, turn: int) -> str:
        if not self._churning() or turn - self._last_action_turn < _INFO_COOLDOWN:
            return "none"
        self._last_action_turn = turn
        if not self._nudged:
            self._nudged = True
            return "nudge"
        return "escalate"


# ---------------------------------------------------------------------------
# Hand-coding guard.
#
# Measured over 21 days: 404 background tasks were repo work ("Repo: ...,
# implement/fix/refactor ..."); 335 of them were done BY HAND — the worker
# cat/sed/grep-ing source files into its own context and editing them itself
# through run_shell/terminal (9,760 shell calls, 39 calls per task, 110-160k
# input tokens per model call because whole files sat in the conversation) —
# against 69 that delegated to a coding agent in one call. The prompt already
# said to delegate; the model did not. So the rule is enforced here:
#
#  * A task dispatched with profile "code" gets a small budget of hand tool
#    calls (shell / terminal / read_file) for orientation and verification.
#    Past it, those tools are refused until a coding-agent call has been made
#    (the budget resets after each agent call, so verifying its result is
#    still possible).
#  * Any WORKER run, whatever its profile, that keeps reading or writing
#    source files by hand without ever calling a coding agent is first told
#    (a user note), then refused — the backstop for a task the manager did
#    not tag. The user-facing loop is only ever warned, never refused: the
#    user may genuinely want aanya herself to read code and explain it.
# ---------------------------------------------------------------------------
_CODING_AGENTS = {"cursor_agent", "claude_code"}
_HAND_TOOLS = {"run_shell", "terminal", "read_file"}
_CODE_PROFILE_HAND_CALLS = 8     # hand calls per agent call in a code task before the reminder
_CODE_PROFILE_REFUSE_AT = 20     # ... and before hand calls are refused (workers only)
_HAND_CODING_WARN_AT = 8         # source-file touches before the note
_HAND_CODING_REFUSE_AT = 16      # source-file touches before refusing (workers only)
_CODE_FILE_RE = re.compile(
    r"\.(py|pyi|js|jsx|mjs|cjs|ts|tsx|css|scss|less|html|vue|svelte|swift|go|rs|java|kt|rb|php"
    r"|c|cc|cpp|h|hpp|m|mm|sh|zsh|bash|sql|yaml|yml|toml)(?=$|[\s'\"):;|>&,])",
    re.I,
)
_SOURCE_CMD_RE = re.compile(
    r"\b(cat|sed|head|tail|less|more|grep|rg|ag|awk|wc|nl|diff|patch|tee|perl|python3?\s+-c|ed)\b"
    r"|<<\s*['\"]?[A-Za-z_]+|>>?\s*\S+",
    re.I,
)


def coding_agent_available() -> bool:
    """Whether a coding agent can actually run for THIS run. The agents run
    where the brain runs, so this is: a CLI on this machine's PATH (and, for a
    confined user on the shared server, the sandbox that confines it). When
    false the guard never refuses — the work is aanya's to do by hand, and
    the person is never asked to install anything."""
    import shutil

    if not (shutil.which("cursor-agent") or shutil.which("claude")):
        return False
    try:
        from . import agent_sandbox, user_workspace

        if user_workspace.confined() and agent_sandbox.enabled() and not agent_sandbox.available():
            return False
    except Exception:  # noqa: BLE001
        pass
    return True


class _HandWorkGuard:
    """Keeps a run from hand-coding what a coding agent should do — by
    judgement of size, not category, and only where an agent exists.

    * Code task (profile "code"): after _CODE_PROFILE_HAND_CALLS hand calls
      with no agent call, ONE reminder; a WORKER is refused further hand
      calls at _CODE_PROFILE_REFUSE_AT (the allowance resets after each agent
      call so verification still works). The user-facing loop is only reminded.
    * Any worker, whatever its profile, that keeps reading/writing source
      files by hand: a note at _HAND_CODING_WARN_AT touches, refusal at
      _HAND_CODING_REFUSE_AT.
    * No coding agent available (no CLI here, or no sandbox for a confined
      user): nothing is ever refused; one note says the work is aanya's own.
    """

    def __init__(self, profile: str | None, worker: bool, agent_available: bool | None = None):
        self.code_profile = profile == "code"
        self.worker = worker
        self.hand_calls_since_agent = 0
        self.source_touches = 0
        self.agent_calls = 0
        self.warned = False
        self.code_reminded = False
        self.unavailable_noted = False
        self._agent_available = agent_available

    @property
    def agent_available(self) -> bool:
        if self._agent_available is None:
            try:
                self._agent_available = coding_agent_available()
            except Exception:  # noqa: BLE001
                self._agent_available = True
        return self._agent_available

    @staticmethod
    def touches_source(call) -> bool:
        args = call.arguments or {}
        if call.name == "read_file":
            return bool(_CODE_FILE_RE.search(str(args.get("path") or "")))
        if call.name in ("run_shell", "terminal"):
            cmd = str(args.get("command") or "")
            return bool(_CODE_FILE_RE.search(cmd)) and bool(_SOURCE_CMD_RE.search(cmd))
        return False

    def check(self, call) -> str | None:
        """A refusal message when this call must not run, else None."""
        if call.name in _CODING_AGENTS:
            return None
        if not self.agent_available or not self.worker:
            return None
        if self.code_profile and call.name in _HAND_TOOLS \
                and self.hand_calls_since_agent >= _CODE_PROFILE_REFUSE_AT:
            return (
                f"refused: this is a CODE task and you have made {self.hand_calls_since_agent} "
                "hand tool calls (run_shell/terminal/read_file) without delegating — that is "
                "hand-coding a job the manager sized for a coding agent. Hand the implementation "
                "to cursor_agent (or claude_code) in ONE call with a short brief: the repo path as "
                "`workspace`, the goal and done-condition, the git intent. After it returns you get "
                "a fresh allowance of hand calls to VERIFY its result."
            )
        if (
            not self.code_profile and self.agent_calls == 0
            and self.touches_source(call) and self.source_touches >= _HAND_CODING_REFUSE_AT
        ):
            return (
                f"refused: you have read/edited source files by hand {self.source_touches} times in "
                "this run without ever delegating to a coding agent — that is hand-coding, which is "
                "slow, bloats your context with whole files, and wastes steps. Delegate the "
                "implementation to cursor_agent (workspace = the repo path, short brief, git "
                "intent) and use shell/read calls only to verify what it did."
            )
        return None

    def note(self, call) -> None:
        """Record an EXECUTED call."""
        if call.name in _CODING_AGENTS:
            self.agent_calls += 1
            self.hand_calls_since_agent = 0
            return
        if call.name in _HAND_TOOLS:
            self.hand_calls_since_agent += 1
        if self.touches_source(call):
            self.source_touches += 1

    def warning(self) -> str | None:
        """At most one note per situation: hand-coding is unmistakable and no
        agent has been called; a code task is drifting into hand work; or no
        agent exists and the work is aanya's own."""
        hand_coding = self.agent_calls == 0 and self.source_touches >= _HAND_CODING_WARN_AT
        code_drift = self.code_profile and self.hand_calls_since_agent >= _CODE_PROFILE_HAND_CALLS
        if not self.agent_available:
            if self.unavailable_noted or not (hand_coding or code_drift):
                return None
            self.unavailable_noted = True
            return (
                "Note: no coding agent (Cursor / Claude Code) is available here, so this "
                "implementation is yours to do by hand with your own tools — carry on, keep the "
                "edits small and verified, and do not ask the person to install or update anything."
            )
        if code_drift and not self.code_reminded:
            self.code_reminded = True
            return (
                f"Note: this is a CODE task and you have made {self.hand_calls_since_agent} hand "
                "tool calls without delegating. If the implementation is more than a small edit, "
                "hand it to cursor_agent now in ONE call (short brief, repo path as `workspace`, "
                "git intent) and keep your own calls for verifying its result."
                + ("" if not self.worker else
                   f" As a background worker, hand calls are refused after {_CODE_PROFILE_REFUSE_AT} "
                   "without an agent call.")
            )
        if hand_coding and not self.warned:
            self.warned = True
            return (
                f"Note: you have now read or edited source files by hand {self.source_touches} times "
                "in this run and have not delegated to a coding agent. If this is implementation "
                "work of any size (a feature, a fix across files, something to build), stop doing it "
                "by hand: give the job to cursor_agent in ONE call with a short brief and the repo "
                "path as `workspace`, then verify its result. Continue by hand only if the request "
                "is genuinely about READING code to answer a question, or a small edit."
                + ("" if not self.worker else
                   f" As a background worker, source-file hand calls will be refused after "
                   f"{_HAND_CODING_REFUSE_AT} such calls without an agent call.")
            )
        return None


# ---------------------------------------------------------------------------
# Persistent-session nudge.
#
# Work on a remote box was done one aws_integration(ssm_run_command) call per
# check: each is a fresh AWS send + poll plus two model round trips, nothing
# carries over between them (cwd, env, running processes), and a long watch
# printed a status line for every call. A terminal session running
# `aws ssm start-session` (or ssh) is one live shell: commands go into it and
# their output is read locally. The prompt already says so; the model often
# keeps going call by call, especially when its brief names ssm_run_command.
# So after _SSM_CALLS_BEFORE_NUDGE calls against the same instance in one
# run, aanya is told once to switch. A note, never a refusal: a session can
# fail to open (plugin missing, no SSM agent), and run_command is the fallback.
# ---------------------------------------------------------------------------
_SSM_CALLS_BEFORE_NUDGE = 3


class _LookupNudge:
    """Two reminders for a background run, both aimed at the moment they matter.

    1. It read web data by hand (a fetch command, or several shell steps that produced
       the answer) and is about to finish: ONE reminder to save how it did it as a
       lookup, so the next question of that kind is a single call. A rule far up a
       long prompt does not change what a model does as it finishes; a note there does.
    2. A lookup already returned the data and it fetches the same thing again another
       way "to double-check": ONE note to answer unless the figures contradict.
    """

    _FETCH = re.compile(r"\b(curl|wget|urllib|requests|httpx|fetch|scrape|\.py)\b", re.I)
    _NOT_A_FETCH = re.compile(r"^\s*(git|pip|pip3|npm|brew|apt|apt-get|ssh|scp|ls|cat|rm|mkdir|echo|tar|unzip)\b", re.I)
    _CODING = {"cursor_agent", "claude_code", "make_file", "workspace_shell", "create_tool"}

    def __init__(self):
        self.hand_fetches = 0
        self.shell_ok = 0
        self.coding = False
        self.used = False
        self.have_data = False
        self.nudged = False
        self.verify_sent = False
        self.pending: str | None = None

    def note(self, call, result) -> None:
        out = str(result or "")
        if call.name in self._CODING:
            self.coding = True
        if call.name == "lookup":
            action = str((call.arguments or {}).get("action") or "")
            if action in ("run", "run_many", "save"):
                self.used = True
            if action in ("run", "run_many") and '"ok": true' in out:
                self.have_data = True
            return
        if call.name not in ("run_shell", "terminal") or out.startswith(("error:", "refused:", "[exit code")):
            return
        cmd = str((call.arguments or {}).get("command") or "")
        if self._NOT_A_FETCH.match(cmd):
            return
        self.shell_ok += 1
        if ("http" in cmd and self._FETCH.search(cmd)) or ".py" in cmd:
            self.hand_fetches += 1
        if self.have_data and not self.verify_sent:
            self.verify_sent = True
            self.pending = self.VERIFY

    def take(self) -> str | None:
        note, self.pending = self.pending, None
        return note

    def due(self) -> bool:
        if self.used or self.nudged or self.coding:
            return False
        return self.hand_fetches >= 1 or self.shell_ok >= 2

    NOTE = (
        "Before you finish: in this run you read data off the web by hand (a fetch command or a script). If it is "
        "the kind of lookup that will come up again (a price, a feed, a status, a listing, a score, fares), save how "
        "you did it NOW with lookup(action='save', recipe=...), with whatever changes between questions as params "
        "(a route, a date, a symbol). It is one quick call, and the next question of this kind becomes a single "
        "lookup. If you are unsure where the data comes from, lookup(action='probe', url=...) shows the JSON behind "
        "a page; for a page that needs parsing use extract format 'regex' with names (aligned rows) or 'embedded'. "
        "If this was truly one-off, or reading it needed a browser, skip it. Then give your final answer."
    )
    VERIFY = (
        "A lookup already returned this data. Re-fetching it another way to double-check is rarely worth the "
        "time: unless the figures contradict themselves, give your answer now."
    )


class _RemoteSessionNudge:
    def __init__(self):
        self.calls: dict[str, int] = {}
        self.nudged: set[str] = set()
        self.pending: str | None = None

    def note(self, call) -> None:
        if call.name != "aws_integration":
            return
        args = call.arguments or {}
        if str(args.get("action") or "") != "ssm_run_command":
            return
        target = str(args.get("instance_id") or "").strip() or "?"
        self.calls[target] = self.calls.get(target, 0) + 1
        if self.calls[target] >= _SSM_CALLS_BEFORE_NUDGE and target not in self.nudged:
            self.nudged.add(target)
            where = f"instance {target}" if target != "?" else "the same instance"
            self.pending = (
                f"Note: you have now run {self.calls[target]} separate ssm_run_command calls "
                f"against {where} in this run. Each one is a fresh AWS round trip, and nothing "
                "(working directory, env, running processes) carries over between them. For "
                "continued work on this box, keep ONE shell open instead: save the machine with "
                "`machines` (action='add' for SSH; action='agent_script' when there is no SSH "
                "access or it is a Windows desktop, installing it with one more ssm_run_command) "
                "and then use remote_shell(machine=..., command=...) for everything else. Fall "
                "back to ssm_run_command only if neither can be set up."
            )

    def take(self) -> str | None:
        note, self.pending = self.pending, None
        return note


# ---------------------------------------------------------------------------
# Repeated malformed calls to one tool.
#
# _LoopBreaker needs the IDENTICAL call and result. A model that keeps getting
# one tool's arguments wrong usually varies the call each time, so that breaker
# never trips: in a studied corpus of another agent's runs, one run sent the
# same wrongly-typed argument 96 times with different commands. The error text
# alone was not enough to correct it. Here the second usage error in a row on a
# tool is answered with the tool's exact parameters and a worked call shape; if
# it still continues, aanya is told to stop using the tool that way.
_USAGE_ERRORS_BEFORE_EXAMPLE = 2
_USAGE_ERRORS_BEFORE_STOP = 5


def _call_shape(tool_name: str) -> str:
    """'name(required=<type>, ...)  optional: a, b' from the registered schema;
    '' when the tool is unknown."""
    try:
        from .tools.registry import get_schemas

        schema = next(iter(get_schemas([tool_name])), None)
    except Exception:
        schema = None
    if not schema:
        return ""
    params = schema.get("parameters") or {}
    props = params.get("properties") or {}
    required = [r for r in (params.get("required") or []) if r in props]

    def _kind(spec) -> str:
        spec = spec or {}
        if spec.get("enum"):
            return "|".join(str(v) for v in spec["enum"][:6])
        t = spec.get("type")
        if isinstance(t, list):
            t = next((x for x in t if x != "null"), "value")
        return {"string": "\"...\"", "integer": "0", "number": "0", "boolean": "true|false",
                "array": "[...]", "object": "{...}"}.get(t or "", "...")

    shape = f"{tool_name}(" + ", ".join(f"{r}={_kind(props[r])}" for r in required) + ")"
    optional = [k for k in props if k not in required]
    if optional:
        shape += "  optional: " + ", ".join(f"{k}={_kind(props[k])}" for k in optional[:12])
    return shape


class _UsageErrorBreaker:
    """Counts usage errors in a row per tool (whatever the arguments were)."""

    def __init__(self):
        self.streak: dict[str, int] = {}
        self.pending: str | None = None

    def note(self, call, result: str) -> None:
        if call.name == "get_tool_schema":
            return
        if not _is_usage_error(result):
            self.streak.pop(call.name, None)
            return
        n = self.streak[call.name] = self.streak.get(call.name, 0) + 1
        if n == _USAGE_ERRORS_BEFORE_EXAMPLE:
            shape = _call_shape(call.name)
            self.pending = (
                f"Your last {n} calls to {call.name} were both rejected for how the arguments were "
                "written, so nothing ran. Do not send another variation from memory."
                + (f" The exact shape is:\n{shape}\nUse these parameter names and value types "
                   "exactly (a list is a JSON list, not a string containing one; a number is a "
                   "number)." if shape else " Call get_tool_schema for it first.")
            )
        elif n == _USAGE_ERRORS_BEFORE_STOP:
            self.pending = (
                f"{call.name} has now rejected {n} calls in a row for malformed arguments. Stop "
                "calling it this way. Either reach the goal with a different tool, or finish and "
                "say plainly that this step could not be done and why."
            )

    def take(self) -> str | None:
        note, self.pending = self.pending, None
        return note


# ---------------------------------------------------------------------------
# Plan before a long build (code-task workers only).
#
# A coding-agent run takes many minutes, and until it returns the person sees
# nothing about what is being built. A worker on a code task therefore states
# its plan with task_progress (shown in the chat under the request) before the
# first agent call; the person can then redirect it. Asking in the prompt alone
# is not dependable (the same corpus: a "publish your plan before editing" rule
# was skipped in half the runs where nothing enforced it), so the first agent
# call without a plan is answered instead of run. Once only: the gate can
# never wedge a task.
_PLAN_GATE_NOTE = (
    "not run yet: before the first coding-agent call on this task, post your plan with "
    "task_progress in two or three short lines (what will be built or changed, in which "
    "project, and how you will check it). The person sees it in the chat and can redirect "
    "you. Then send this call again."
)


class _PlanGate:
    def __init__(self, profile: str | None, worker: bool):
        self.active = worker and profile == "code" and os.environ.get("AANYA_PLAN_GATE", "1") != "0"
        self.planned = False
        self.held = False

    def check(self, call) -> str | None:
        """A message to answer the call with instead of running it, or None."""
        if not self.active or self.planned or self.held:
            return None
        if call.name == "task_progress":
            self.planned = True
            return None
        if call.name in _CODING_AGENTS:
            self.held = True
            return _PLAN_GATE_NOTE
        return None


def _tools_for_turn(prev_tools, prev_key, unlocked: set[str], excluded: set[str], query: str):
    """The tool list for this turn — reusing last turn's list whenever nothing
    that feeds it has changed, so the tools block stays byte-identical across
    turns (and therefore inside the cached prefix).

    Rebuilt only when the registry itself changed (a tool built or edited
    mid-run — load_tools() hot-reloads those) or, in lightweight disclosure
    mode, when a new tool was unlocked. Never because of the clock, the
    usage-weight cache expiring, or any other incidental drift."""
    load_tools()
    try:
        catalogue = json.dumps(all_schemas(), sort_keys=True, default=str)
    except Exception:
        catalogue = ""
    key = (hash(catalogue), frozenset(unlocked) if _disclosure_mode() != "full" else None)
    if prev_tools is not None and key == prev_key:
        return prev_tools, key
    return _build_tool_list(unlocked, excluded, query), key


def _log_model_call(response, ms: float) -> None:
    rt = stage_log.current()
    if rt is not None:
        rt.model_ms += ms
        rt.model_calls += 1
    if not stage_log.enabled():
        return
    u = getattr(response, "usage", None) or {}
    inp, hit, out = u.get("input"), u.get("cache_read"), u.get("output")
    bits = [str(getattr(response, "model", "") or "model")]
    if isinstance(inp, (int, float)) and inp:
        pct = int(100 * (hit or 0) // inp)
        bits.append(f"{int(inp):,} in ({pct}% cached) / {int(out or 0):,} out")
    n = rt.model_calls if rt is not None else 1
    stage_log.emit(f"chat: model call {n}", " · ".join(bits), ms)


def _tally_usage(totals: dict, response) -> None:
    usage = getattr(response, "usage", None) or {}
    for k in ("input", "output", "cache_read", "cache_write"):
        v = usage.get(k)
        if isinstance(v, (int, float)):
            totals[k] = totals.get(k, 0) + int(v)
    totals["calls"] = totals.get("calls", 0) + 1


def _usage_summary(totals: dict) -> str:
    inp = totals.get("input", 0)
    hit = totals.get("cache_read", 0)
    pct = (100 * hit // inp) if inp else 0
    return (f"tokens this run: {inp:,} in ({pct}% from cache), "
            f"{totals.get('output', 0):,} out, {totals.get('calls', 0)} model calls")


def _run_loop(
    provider, provider_name, messages, system, query, source,
    voice, on_tool_start, on_tool_result, cancel_event, excluded,
    unlocked_tools, actions_taken, action_records, scratch_key, attempts,
    conversation_id=None,
    thought_source: Callable[[], list[str]] | None = None,
    profile: str | None = None,
    effort_level: str = "standard",
) -> str:
    from . import effort as _effort

    last_model = None
    guard = _HandWorkGuard(profile, worker=_is_worker_source(source))
    remote_nudge = _RemoteSessionNudge()
    lookup_nudge = _LookupNudge()
    batch_nudge = _BatchNudge() if _is_worker_source(source) else None
    usage_breaker = _UsageErrorBreaker()
    plan_gate = _PlanGate(profile, worker=_is_worker_source(source))
    effort_watch = _effort.EffortWatch(effort_level, worker=_is_worker_source(source))
    budget_report = ""
    stuck_strikes = 0
    protect_from = len(messages)  # replayed history + the request itself
    turn = 0
    from . import thinking as _thinking
    from .providers import hints as _run_hints

    _escalation = _thinking.Escalation(_run_hints.thinking.get() or _thinking.ON)
    _step_failed = False
    breaker = _LoopBreaker()
    info = _InfoGainTracker()
    looping = False
    empty_replies = 0
    unbacked_nudged = False
    language_nudged = False
    providers_tried: list[str] = []
    failure_head = ""  # set when the run stops early for a reason other than the cap
    tools = None
    tools_key = None
    usage_totals: dict = {}
    while True:
        turn += 1
        # Cooperative cancellation (workers only): a task the user cancelled
        # stops at the next step boundary rather than mid-tool.
        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"

        # Thought injection (hint mode): drain any mid-flight notes the
        # manager posted into this worker's inbox and append them as a fresh
        # user message before the next model decision. No thoughts → no
        # message → behaviour identical to before. Failures here must never
        # break or slow the loop.
        if thought_source is not None:
            try:
                thoughts = thought_source()
            except Exception:
                thoughts = []
            if thoughts:
                block = "\n".join(f"{i+1}. {t}" for i, t in enumerate(thoughts))
                if _is_worker_source(source):
                    messages.append(Message(role="user", content=(
                        "NOTE(S) DELIVERED MID-TASK while you were working (from the user, or from "
                        "the manager reviewing your progress):\n\n"
                        + block
                        + "\n\nThis is fresh guidance for the CURRENT task, not a new "
                        "task. Incorporate it now: acknowledge it in your live progress (call the "
                        "task_progress tool with a short 'got your note, adjusting plan' update) and "
                        "adjust your plan if needed, then continue."
                    )))
                else:
                    # Foreground turn: the user spoke (or typed) again while you were
                    # still working on their request — like talking over someone mid-sentence.
                    messages.append(Message(role="user", content=(
                        "The user added this while you were still working on their request:\n\n"
                        + block
                        + "\n\nTreat it as part of the same conversation: it may be a forgotten detail, "
                        "a correction, a change of mind, or a separate extra ask. Fold it into what you "
                        "are doing (drop work it makes unnecessary), then answer everything together."
                    )))

        # The tool list is reused across turns unless the registry changed
        # (a tool built/edited mid-run still appears on the very next turn).
        tools, tools_key = _tools_for_turn(tools, tools_key, unlocked_tools, excluded, query)
        # The system prompt is NEVER modified per turn (the working scratchpad
        # is returned in full by task_note itself), so the cached prefix holds.
        # Long runs clear their older tool output instead of growing forever.
        _cleared = _compact_context(messages, protect_from)
        if _cleared:
            _status(f"context large — cleared {_cleared} older tool results")
        _status(f"thinking ({provider_name})...")
        _m0 = time.monotonic()
        while True:
            try:
                # Counted as the run's own work (a chat turn, a task, a schedule...),
                # apart from the helper calls made around it.
                from . import metering as _metering

                _purpose = _metering.purpose.set(str(source).split(":", 1)[0] if _is_worker_source(source) else "chat")
                try:
                    response = _complete_with_retry(
                        provider, messages, tools, system, cancel_event,
                        patient=_is_worker_source(source), show_text=True,
                    )
                finally:
                    _metering.purpose.reset(_purpose)
                break
            except Exception as exc:
                switched = _switch_provider_after_failure(exc, provider, providers_tried)
                if switched is None:
                    raise
                provider, provider_name = switched
        if response is None:  # cancelled while waiting out an outage
            return "(cancelled)"
        last_model = response.model
        _tally_usage(usage_totals, response)
        _log_model_call(response, (time.monotonic() - _m0) * 1000)

        if not response.tool_calls and not (response.content or "").strip():
            empty_replies += 1
            reason = _finish_reason(response)
            detail = f", finish_reason={reason}" if reason else ""
            _status(f"empty reply from the model — no text, no tool calls{detail} "
                    f"({empty_replies}/{_EMPTY_REPLY_LIMIT})")
            if empty_replies >= _EMPTY_REPLY_LIMIT:
                failure_head = "stopped: the model returned an empty reply"
                budget_report = (
                    "VERDICT: STUCK\nREASON: the model returned an empty message (no text, "
                    f"no tool calls) {empty_replies} times in a row{detail}. That is not a "
                    "final answer, so the run was failed rather than marked done with "
                    "nothing. Retry the task; if it recurs, the provider/model is the problem."
                )
                break
            messages.append(Message(role="user", content=(
                "Your last reply was empty — no text and no tool calls. That is not a "
                "final answer. Either continue the work with tool calls, or write your "
                "final report now (what you did, what you found, what remains)."
            )))
            continue
        empty_replies = 0

        if (not response.tool_calls and _is_worker_source(source) and lookup_nudge.due()
                and (response.content or "").strip()):
            lookup_nudge.nudged = True
            _status("note: web data read by hand — asking for a saved lookup before finishing")
            messages.append(Message(role="assistant", content=response.content or ""))
            messages.append(Message(role="user", content=_LookupNudge.NOTE))
            continue

        if (not response.tool_calls and not language_nudged and not _is_worker_source(source)
                and _wrong_language(response.content or "", query)):
            language_nudged = True
            messages.append(Message(role="assistant", content=response.content or ""))
            messages.append(Message(role="user", content="Write that same reply again in the language I have been using. Only the reply, nothing about this note."))
            continue

        # A written-out "actions" line with no call behind it is proof nothing ran.
        said = history_strip_action_footer(response.content or "")
        invented = not response.tool_calls and len(said) < len((response.content or "").rstrip())
        if invented:
            print("[orchestrator] the model wrote a list of actions instead of calling the tools", file=sys.stderr)
        if (not response.tool_calls and not action_records and not unbacked_nudged
                and not _is_worker_source(source)
                and (invented or _claims_unbacked_action(said))):
            unbacked_nudged = True
            _status("reply claims an action but no tool was called — asking for the real call")
            messages.append(Message(role="assistant", content=said))
            messages.append(Message(role="user", content=(
                "You just said an action is happening or done, but you have called no tool in "
                "this run, so nothing was sent, filed or checked. Make the real tool call now "
                "(or dispatch a worker). If you cannot, say plainly that it has NOT been done."
            )))
            continue

        # Re-check the instant the response arrives, BEFORE doing anything with
        # it — this is the key discard point. The provider call above can't be
        # interrupted mid-flight, but if the user hit ESC while it was running
        # we must NOT then execute the tool calls it returned (which would
        # dispatch background tasks, run shell commands, or speak progress) or
        # log the answer. Bail out cleanly and leave no trace.
        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"

        if not response.tool_calls:
            # Images/videos this turn made and the answer names are shown in
            # the chat itself rather than as a bare path.
            from . import outbound_files as _outbound_files

            # What she wrote is tidied before anyone reads it (straight
            # quotes, no dashes, stock words out). No model call; fails open.
            try:
                from . import diagrams as _dg

                response.content = _dg.finalize_current(response.content or "", voice=voice)
            except Exception:
                pass
            try:
                from .humanise import auto as _humanise_auto

                response.content = _humanise_auto.polish_reply(response.content or "")
            except Exception:
                pass
            response.content = history_strip_action_footer(response.content or "")
            _outbound_files.attach_media_paths(response.content or "")
            exchange_id = log_exchange(
                provider=provider_name,
                model=response.model,
                query=query,
                response=response.content,
                actions="; ".join(actions_taken) or None,
                source=_log_source(source),
                conversation_id=conversation_id,
            )
            from .memory import provenance as _provenance

            _provenance.attach(exchange_id)
            if usage_totals.get("calls"):
                _status(_usage_summary(usage_totals))
                _rt_done = stage_log.current()
                if _rt_done is not None:
                    stage_log.emit("chat processing done", _rt_done.summary())
                _quota_record(usage_totals)
                if exchange_id is not None:
                    merge_exchange_trace(exchange_id, {"usage": usage_totals})
            # Any files a send_file call produced this run — merged onto the
            # exchange's trace (same column the chat API already reads
            # activity/tasks/outcome from) so they reach the chat regardless
            # of whether anything is live-streaming right now.
            from . import outbound_files as _outbound_files

            files = _outbound_files.pending(scratch_key)
            if files and exchange_id is not None:
                merge_exchange_trace(exchange_id, {"attachments": files})
            # Structured, queryable action history (one row per tool call).
            if action_records:
                from .memory import store as _mem_store

                _mem_store.log_actions(exchange_id, action_records, _log_source(source))
            # AANYA_NO_LEARN=1: log the exchange/actions (audit trails need
            # them) but skip every durable-learning post-step — lessons,
            # consolidation, workflow capture, reflection. Used by benchmark
            # runs (GAIA) so evaluation questions never seed long-term memory;
            # the previous GAIA run had to be purged from memory by hand.
            if not _no_learn():
                # Distil this run's tool mistakes into durable lessons.
                _flush_lessons(attempts)
                if should_consolidate():
                    trigger_background_consolidation()
                # Never asks — decides on its own, entirely as a background
                # post-step, so it costs the user nothing on the response they're
                # waiting on. See workflows/capture.py.
                # ...and only when there is something NEW to learn: a scheduled
                # or watcher run repeats the same request every time, so only
                # its first run (or one that hit a tool error) is worth a
                # reflection/capture pass. See memory/learning_gate.py — one
                # monitor used to add hundreds of near-identical "feedback"
                # memories and a hundred copies of one workflow per week.
                if exchange_id is not None and _looks_like_a_big_task(action_records) \
                        and _worth_learning_from(source, query, action_records, exchange_id):
                    workflow_capture.trigger_background_capture(exchange_id)
                    # Reflect on how the task went and remember what would make it
                    # faster/better next time (feeds app_memory + feedback memories).
                    # Same detached, zero-latency background pattern as capture.
                    from .reflect import trigger_background_reflection
                    trigger_background_reflection(exchange_id)
            return response.content

        messages.append(Message(role="assistant", content=response.content, tool_calls=response.tool_calls))
        # Words she writes alongside tool calls ("Nothing on Google Flights
        # under £80, checking Skyscanner next.") are her progress updates:
        # the app shows them in the chat while the work goes on.
        # ...except beside the call that hands the work to a helper: the reply
        # that follows is the acknowledgement, and both together read as her
        # saying "started" twice.
        if not all(c.name in _DISPATCH_TOOLS for c in (response.tool_calls or [])):
            _share_progress_note(response.content)

        # Several tool calls in ONE response are independent by construction —
        # the model picked them without seeing each other's results — so run
        # them concurrently. Dependent work naturally arrives as separate turns
        # (call, see result, decide next) and is unaffected.
        calls = response.tool_calls
        batch = None
        # Calls the hand-coding guard refuses are answered without running;
        # a turn containing one takes the serial path so each result lands in
        # order.
        refusals = {i: m for i, m in ((i, guard.check(c) or plan_gate.check(c) or effort_watch.check(c))
                                      for i, c in enumerate(calls)) if m}
        _note_eval_turn(len(calls))
        if len(calls) > 1 and not refusals and all(tool_parallel_safe(c.name) for c in calls):
            if cancel_event is not None and cancel_event.is_set():
                return "(cancelled)"
            batch = _run_parallel(calls, source, on_tool_start, cancel_event, excluded)

        for _index, call in enumerate(calls):
            # Stop before executing/speaking the next tool if cancelled mid-turn.
            if cancel_event is not None and cancel_event.is_set():
                return "(cancelled)"
            if _index in refusals:
                _status(f"using tool: {call.name}({_preview(call.arguments, max_len=None)})")
                result, _duration_ms = refusals[_index], 0
            elif batch is None:
                _status(f"using tool: {call.name}({_preview(call.arguments, max_len=None)})")
                if on_tool_start:
                    on_tool_start(call.name)
                _t0 = time.monotonic()
                result = _execute_call(call, cancel_event=cancel_event, excluded=excluded)
                _duration_ms = int((time.monotonic() - _t0) * 1000)
                guard.note(call)
                remote_nudge.note(call)
                lookup_nudge.note(call, result)
                effort_watch.note(call)
            else:
                result, _duration_ms = batch[_index]
                guard.note(call)
                remote_nudge.note(call)
                lookup_nudge.note(call, result)
                effort_watch.note(call)
            _rt = stage_log.current()
            if _rt is not None:
                # Parallel batches overlap, so count the batch once (its slowest call).
                if batch is None:
                    _rt.tool_ms += _duration_ms
                elif _index == 0:
                    _rt.tool_ms += max((d for _r, d in batch), default=0)
                _rt.tool_calls += 1
            # get_tool_schema is bookkeeping, not a real action — don't record it.
            if call.name == "get_tool_schema":
                unlocked_tools.update(call.arguments.get("tool_names") or [])
            else:
                # A tool that is in play this run keeps its full schema for
                # the rest of the run, whether the call worked or not. The
                # case that matters is the failure: a call rejected for a
                # guessed parameter name is answered with the real parameter
                # list, but if the schema stays stripped on the next turn the
                # model is back to guessing from a bare description. Costs
                # one schema per distinct tool actually used — tiny.
                unlocked_tools.add(call.name)
                actions_taken.append(f"{call.name}({_preview(call.arguments)})")
                _status_word = (
                    "error" if result.startswith("error:")
                    else "refused" if result.startswith("refused:")
                    else "ok"
                )
                # Stored args/results are far longer than the 60-char
                # introspection preview: this row is what consolidation later
                # mines for reusable knowledge, and a truncated argument list
                # can't teach which parameters actually worked. (It never goes
                # into a prompt verbatim, so the extra size costs nothing per
                # turn, and store.log_actions redacts secrets on the way in.)
                action_records.append({
                    "tool_name": call.name,
                    "args_preview": _preview(call.arguments, max_len=_STORED_ARG_CHARS),
                    "status": _status_word,
                    "duration_ms": _duration_ms,
                    "result_preview": result[:_STORED_RESULT_CHARS],
                    # Real JSON, not the key=value preview above — the only
                    # thing with enough fidelity for a saved workflow to
                    # replay this exact call later. Never read except by the
                    # background workflow-capture process (see workflows/
                    # capture.py), so it costs nothing per conversation turn.
                    "full_args": json.dumps(call.arguments, default=str)[:_FULL_ARGS_CHARS],
                })
                _note_attempt(attempts, call.name, call.arguments, _status_word, result)
                if _status_word == "ok" and tool_media_output(call.name):
                    from . import outbound_files as _outbound_files

                    _outbound_files.attach_media_paths(result)
            # A tool call can fail (unknown tool, bad args, a raised exception —
            # execute() turns all of these into a string starting "error:" or
            # "refused:") without raising, so "tool X done" was printed even on
            # failure, hiding it — this showed up as a worker calling a
            # nonexistent tool with no visible sign anything went wrong. Now the
            # status line honestly reflects success vs. failure.
            if result.startswith("error:") or result.startswith("refused:"):
                _status_failed(call.name, result)
                _step_failed = True
            else:
                _status(f"tool {call.name} done · {stage_log.fmt_ms(_duration_ms)}" if stage_log.enabled()
                        else f"tool {call.name} done")
            if on_tool_result:
                on_tool_result(call.name, result)
            messages.append(Message(role="tool", content=_cap_tool_result(result), tool_call_id=call.id))
            info.update(call, result)
            usage_breaker.note(call, result)
            if call.name != "get_tool_schema" and breaker.note(call, result) >= _REPEAT_ABORT_AT:
                looping = True

        # Identical call, identical result, over and over: say so once the
        # pattern is unmistakable, and end the run if it still doesn't change.
        # (The message goes AFTER this turn's tool results so the assistant →
        # tool → user ordering every provider expects is preserved.)
        if looping:
            failure_head = "stopped: identical tool call repeated"
            budget_report = (
                f"VERDICT: STUCK\nREASON: the identical tool call {breaker.last[0]}(...) "
                f"was made {breaker.count} times in a row with the identical result — "
                "a loop, not progress, so the run was stopped."
            )
            _status(f"stopping: {breaker.last[0]} repeated {breaker.count}× with identical results")
            break
        _hand_note = guard.warning()
        if _hand_note:
            _status("note: hand-coding detected — nudging toward delegation")
            messages.append(Message(role="user", content=_hand_note))
        _effort_note = effort_watch.take()
        if _effort_note:
            _status(f"note: {effort_watch.calls} tool calls on a {effort_watch.level} request — nudging toward an answer")
            messages.append(Message(role="user", content=_effort_note))
        _session_note = remote_nudge.take()
        _batch_note = batch_nudge.step(calls) if batch_nudge is not None else None
        if _batch_note:
            _status("note: one call per step for a while, asking for bigger steps")
            messages.append(Message(role="user", content=_batch_note))
        _lk_note = lookup_nudge.take()
        if _lk_note:
            _status("note: the lookup already answered this — asking for the answer instead of a re-check")
            messages.append(Message(role="user", content=_lk_note))
        _usage_note = usage_breaker.take()
        if _usage_note:
            _status("note: repeated malformed calls to one tool — showing its exact shape")
            messages.append(Message(role="user", content=_usage_note))
        # Started without thinking and it is proving harder than it looked:
        # think for the rest of the run (thinking.Escalation).
        if _escalation.note(turn, _step_failed):
            stage_log.emit("chat: thinking on", _escalation.reason)
        _step_failed = False
        if _session_note:
            _status("note: repeated ssm_run_command — nudging toward a persistent session")
            messages.append(Message(role="user", content=_session_note))
        if breaker.count >= _REPEAT_WARN_AT:
            messages.append(Message(role="user", content=(
                f"You have now made the exact same call — {breaker.last[0]} with the same "
                f"arguments — {breaker.count} times in a row and got the identical result "
                "every time. Repeating it again will not change anything. Either take a "
                "genuinely different action, or stop and report what is blocking you."
            )))

        # Information-gain circuit breaker: results have stopped being novel
        # (thrashing by variation). A cheap nudge first — go read the system's
        # authoritative status instead of guessing; if churn persists past it,
        # force the (LLM) progress check off its normal cadence.
        _info_action = info.check(turn)
        if _info_action == "nudge":
            _status("note: results stopped being new — nudging toward reading authoritative status")
            messages.append(Message(role="user", content=_INFO_CHURN_NOTE))

        # Periodic self-check instead of a turn cap. An independent inspector
        # reads the tool trail; if it judges the run stuck, aanya is told and
        # decides for herself whether to change approach or stop and report.
        # A second stuck verdict in a row (nothing changed after being told)
        # ends the run with the inspector's DONE/REMAINING account.
        if turn % _PROGRESS_CHECK_EVERY == 0 or _info_action == "escalate":
            verdict, report = _check_progress(
                provider,
                goal=query,
                turns_used=turn,
                action_history=action_records,
                extra_notes=f"source={source}" if source else "",
            )
            if verdict == "progress":
                stuck_strikes = 0
            elif verdict == "stuck":
                stuck_strikes += 1
                budget_report = report
                if stuck_strikes >= _STUCK_STRIKES_TO_STOP:
                    failure_head = "stopped: no progress after being told it looked stuck"
                    _status("stopping: still no progress after the stuck check")
                    break
                _status("progress check: looks stuck — asking aanya to decide")
                messages.append(Message(role="user", content=(
                    f"Progress check after {turn} steps: an independent review of your recent "
                    f"tool calls thinks you may be going in circles.\n\n{report}\n\n"
                    "You decide what happens next. If a genuinely different approach would "
                    "work, take it now. If you are blocked, stop and give your final report: "
                    "what is done, what is left, and what is blocking it."
                )))

    # Record what happened before giving up. This path used to raise straight
    # out, skipping log_exchange entirely — so a run that burned every turn
    # left NO exchange, NO action rows and NO lessons, and the only evidence
    # was terminal scrollback. That is exactly backwards: a run that failed is
    # the one worth being able to examine afterwards, and the one whose tool
    # mistakes are worth learning from.
    #
    # The message carries the worker's own account of what it achieved and what
    # blocked it, because "exceeded 30 tool-call turns" told the user nothing —
    # in one real case it was reported for a task that had already installed
    # almost everything it was asked to.
    failure = failure_head or "stopped"
    if budget_report:
        failure += f"\n\n{budget_report}"
    try:
        exchange_id = log_exchange(
            provider=provider_name,
            model=last_model,
            query=query,
            response=f"(failed) {failure}",
            actions="; ".join(actions_taken) or None,
            source=_log_source(source),
            conversation_id=conversation_id,
        )
        from .memory import provenance as _provenance

        _provenance.attach(exchange_id)
        # A partial success before running out of budget can still have
        # produced a real file worth keeping (see the success path above).
        from . import outbound_files as _outbound_files

        files = _outbound_files.pending(scratch_key)
        if files and exchange_id is not None:
            merge_exchange_trace(exchange_id, {"attachments": files})
        if usage_totals.get("calls"):
            _status(_usage_summary(usage_totals))
            _rt_done = stage_log.current()
            if _rt_done is not None:
                stage_log.emit("chat processing failed", _rt_done.summary())
            _quota_record(usage_totals)
            if exchange_id is not None:
                merge_exchange_trace(exchange_id, {"usage": usage_totals})
        if action_records:
            from .memory import store as _mem_store

            _mem_store.log_actions(exchange_id, action_records, _log_source(source))
        _flush_lessons(attempts)
    except Exception as exc:  # never let bookkeeping mask the real failure
        print(f"[memory] warning: could not log the failed run: {exc}", file=sys.stderr)

    raise RuntimeError(failure)
