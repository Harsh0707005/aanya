import contextvars
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable

from .config import load_provider
from .logging_store import log_exchange
from .memory import history, retrieval
from .memory.consolidate import should_consolidate, trigger_background_consolidation
from .providers.base import Message
from .system_prompt import load_system_prompt
from .tasks.runner import MANAGER_ONLY_TOOLS
from .tools import all_schemas, execute

# Raised 12 -> 30: a real background task (fix a scraper and verify it, do
# multi-source research, build+test a tool) legitimately needs many steps, and
# at 12 a worker was hard-failing with "exceeded tool-call turns" mid-task. The
# manager loop dispatches quickly and never approaches this; only workers use
# the headroom. Paired with anti-thrash guidance so a stuck worker stops and
# reports a limitation rather than grinding all the way to the cap.
MAX_TOOL_TURNS = 30

# Tools whose schemas are always sent in full, regardless of how many other
# tools exist — they're the mechanism for the lightweight-disclosure path
# itself (get_tool_schema) or otherwise small/always-relevant (create_tool).
_ALWAYS_FULL_TOOLS = {"create_tool", "get_tool_schema"}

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

# When a single model response requests several tool calls, they're independent
# by construction (the model chose them without seeing each other's results), so
# they can run concurrently instead of one-at-a-time. Observed motivating case:
# listing EC2 instances across 18 AWS regions arrived as 18 calls in ONE
# response and took 18 sequential round trips to the AWS API. Tool work here is
# IO-bound (HTTP/subprocess), so threads are the right primitive — same
# reasoning as the background-worker pool.
_MAX_PARALLEL_TOOLS = 8

# Tools never run concurrently with anything else: autonomous coding agents and
# the tool-builder. Each spawns a long subprocess that mutates the workspace or
# the tool registry, so two at once can corrupt each other's work — exactly the
# "two claude_code instances editing the same repo" failure seen before. A batch
# containing any of these runs sequentially, as it always did.
_SERIAL_TOOLS = {"create_tool", "cursor_agent", "claude_code"}


def _status(msg: str) -> None:
    from . import ui

    print(ui.status_line(ui.current_label(), msg), file=sys.stderr, flush=True)


def _status_failed(tool_name: str, error_result: str) -> None:
    from . import ui

    print(ui.status_line_failed(ui.current_label(), tool_name, error_result), file=sys.stderr, flush=True)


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


def _run_parallel(calls, source, on_tool_start) -> list[tuple[str, int]]:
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
        # speaks a progress phrase, and 18 copies of "Using aws integration."
        # would be unbearable.
        for name in dict.fromkeys(c.name for c in calls):
            on_tool_start(name)

    def _one(call) -> tuple[str, int]:
        # ui's run label is thread-local, so re-apply it here or this call's
        # status lines lose their "┃ t1 <title>" grouping. (The scratchpad's
        # ContextVar comes across via the copied context below.)
        ui.set_run_label(source)
        started = time.monotonic()
        try:
            result = execute(call.name, call.arguments)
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


def _build_tool_list(unlocked: set[str], exclude: set[str]) -> list[dict] | None:
    full = [s for s in all_schemas() if s["name"] not in exclude]
    if not full:
        return None

    meta = [s for s in full if s["name"] in _ALWAYS_FULL_TOOLS]
    content = [s for s in full if s["name"] not in _ALWAYS_FULL_TOOLS]

    if len(content) <= _LIGHTWEIGHT_DISCLOSURE_THRESHOLD:
        return full

    result = list(meta)
    for schema in content:
        if schema["name"] in unlocked:
            result.append(schema)
            continue
        result.append(
            {
                "name": schema["name"],
                "description": (
                    schema["description"]
                    + f" Call get_tool_schema(['{schema['name']}']) first to see its exact parameters "
                    "before calling it."
                ),
                "parameters": {"type": "object", "properties": {}},
            }
        )
    return result


def run(
    query: str,
    voice: bool = False,
    on_tool_start: Callable[[str], None] | None = None,
    on_tool_result: Callable[[str, str], None] | None = None,
    manager: bool = False,
    source: str | None = None,
    cancel_event: "threading.Event | None" = None,
    exclude_tools: set[str] | None = None,
) -> str:
    from . import ui

    ui.set_run_label(source)  # group this run's status lines (worker vs manager)
    provider = load_provider()
    provider_name = type(provider).__name__
    # Manager-only tools (start_task, etc.) are hidden from ordinary runs and
    # from workers — only the manager loop (manager=True) sees them, so a
    # background worker can't recursively spawn more tasks.
    excluded = set(exclude_tools or set())
    if not manager:
        excluded |= MANAGER_ONLY_TOOLS
    messages = history.recent_turns() + [Message(role="user", content=query)]
    system = load_system_prompt(voice=voice, manager=manager)
    memory_context = retrieval.relevant_memories(query)
    if memory_context:
        system += (
            "\n\nRelevant things you already know about the user/project, from past sessions:\n"
            + memory_context
            + "\n\nThese memories are background context only. For live integration "
            "state (linked accounts, boards, auth status, current emails/events/"
            "contents), always call the relevant tool's list/fetch action — do not "
            "treat a remembered inventory as current."
        )
    workflows = retrieval.learned_workflows()
    if workflows:
        system += (
            "\n\nTool-workflows you've repeated often before (use as a hint to "
            "anticipate the natural next step, not a rule to follow blindly):\n"
            + workflows
        )
    from . import projects as _projects
    project_block = _projects.prompt_block()
    if project_block:
        system += (
            "\n\nKnown projects (registered code bases you work on — when a request "
            "names one of these, even loosely or misspelled by voice transcription, "
            "use its path as the `workspace` for cursor_agent/claude_code/run_shell; "
            "never guess a different path):\n"
            + project_block
        )
    unlocked_tools: set[str] = set()
    actions_taken: list[str] = []  # tool calls made this run, for introspection later
    action_records: list[dict] = []  # structured, one per tool call, for the actions table

    # Per-task working scratchpad: give this run its own key so the task_note
    # tool appends to the right pad, and wipe it when the run ends (ephemeral).
    import uuid
    from .memory import scratchpad
    scratch_key = source or f"run:{uuid.uuid4().hex}"
    scratchpad.set_current(scratch_key)

    try:
        return _run_loop(
            provider, provider_name, messages, system, query, source,
            voice, on_tool_start, on_tool_result, cancel_event, excluded,
            unlocked_tools, actions_taken, action_records, scratch_key,
        )
    finally:
        scratchpad.clear(scratch_key)
        scratchpad.set_current(None)


def _run_loop(
    provider, provider_name, messages, system, query, source,
    voice, on_tool_start, on_tool_result, cancel_event, excluded,
    unlocked_tools, actions_taken, action_records, scratch_key,
) -> str:
    from .memory import scratchpad

    for _ in range(MAX_TOOL_TURNS):
        # Cooperative cancellation (workers only): a task the user cancelled
        # stops at the next step boundary rather than mid-tool.
        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"

        # Re-read each turn: a tool built by create_tool mid-run must appear here.
        tools = _build_tool_list(unlocked_tools, excluded)
        # Re-surface the working scratchpad at the top of every turn so the
        # agent's own notes (failed approaches, findings) never scroll out of
        # view as tool output accumulates.
        turn_system = system
        pad = scratchpad.render(scratch_key)
        if pad:
            turn_system = (
                system
                + "\n\nYour working notes for THIS task so far (things you chose to "
                "remember while working — don't re-tread failed approaches):\n"
                + pad
            )
        _status(f"thinking ({provider_name})...")
        response = provider.complete(messages, tools=tools, system=turn_system)

        # Re-check the instant the response arrives, BEFORE doing anything with
        # it — this is the key discard point. The provider call above can't be
        # interrupted mid-flight, but if the user hit ESC while it was running
        # we must NOT then execute the tool calls it returned (which would
        # dispatch background tasks, run shell commands, or speak progress) or
        # log the answer. Bail out cleanly and leave no trace.
        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"

        if not response.tool_calls:
            exchange_id = log_exchange(
                provider=provider_name,
                model=response.model,
                query=query,
                response=response.content,
                actions="; ".join(actions_taken) or None,
                source=source,
            )
            # Structured, queryable action history (one row per tool call).
            if action_records:
                from .memory import store as _mem_store

                _mem_store.log_actions(exchange_id, action_records, source)
            if should_consolidate():
                trigger_background_consolidation()
            return response.content

        messages.append(Message(role="assistant", content=response.content, tool_calls=response.tool_calls))

        # Several tool calls in ONE response are independent by construction —
        # the model picked them without seeing each other's results — so run
        # them concurrently. Dependent work naturally arrives as separate turns
        # (call, see result, decide next) and is unaffected.
        calls = response.tool_calls
        batch = None
        if len(calls) > 1 and not any(c.name in _SERIAL_TOOLS for c in calls):
            if cancel_event is not None and cancel_event.is_set():
                return "(cancelled)"
            batch = _run_parallel(calls, source, on_tool_start)

        for _index, call in enumerate(calls):
            # Stop before executing/speaking the next tool if cancelled mid-turn.
            if cancel_event is not None and cancel_event.is_set():
                return "(cancelled)"
            if batch is None:
                _status(f"using tool: {call.name}({_preview(call.arguments, max_len=None)})")
                if on_tool_start:
                    on_tool_start(call.name)
                _t0 = time.monotonic()
                result = execute(call.name, call.arguments)
                _duration_ms = int((time.monotonic() - _t0) * 1000)
            else:
                result, _duration_ms = batch[_index]
            # get_tool_schema is bookkeeping, not a real action — don't record it.
            if call.name == "get_tool_schema":
                unlocked_tools.update(call.arguments.get("tool_names") or [])
            else:
                actions_taken.append(f"{call.name}({_preview(call.arguments)})")
                _status_word = (
                    "error" if result.startswith("error:")
                    else "refused" if result.startswith("refused:")
                    else "ok"
                )
                action_records.append({
                    "tool_name": call.name,
                    "args_preview": _preview(call.arguments),
                    "status": _status_word,
                    "duration_ms": _duration_ms,
                })
            # A tool call can fail (unknown tool, bad args, a raised exception —
            # execute() turns all of these into a string starting "error:" or
            # "refused:") without raising, so "tool X done" was printed even on
            # failure, hiding it — this showed up as a worker calling a
            # nonexistent tool with no visible sign anything went wrong. Now the
            # status line honestly reflects success vs. failure.
            if result.startswith("error:") or result.startswith("refused:"):
                _status_failed(call.name, result)
            else:
                _status(f"tool {call.name} done")
            if on_tool_result:
                on_tool_result(call.name, result)
            messages.append(Message(role="tool", content=result, tool_call_id=call.id))

    raise RuntimeError(f"exceeded {MAX_TOOL_TURNS} tool-call turns without a final answer")
