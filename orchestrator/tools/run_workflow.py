"""Runs a saved workflow (see workflow_manage.py and workflows/capture.py for
the two ways one gets captured — both save straight to active, no separate
confirmation step). Two very different behaviours depending on its mode:

  'direct'  — executes each step programmatically via the registry, with NO
              LLM reasoning per step. Fast, but only reaches this path for
              steps save_workflow's capture-time classification judged
              deterministic. Verification is deliberately NOT done here — the
              result is handed back to the calling LLM, and system.md
              instructs it to check the real outcome before reporting
              success, the same "distrust a verification that contradicts
              itself" discipline used everywhere else in this project.

  'guided'  — executes nothing. Resolves the saved steps' {{param}}
              placeholders and hands back the concrete plan as text, for the
              calling LLM to carry out itself via its own normal tool calls
              — with reasoning at each step, since something in this
              workflow was judged capable of having changed since capture.

Whether a request actually matches a workflow, and which mode it runs in, are
NEVER decided here — this is just another tool call the LLM chooses to make
(or not), so "is this really the right workflow" stays a judgment call, never
a silent auto-run triggered by matching alone.
"""

import json
import re

from ..workflows import store
from .base import Tool
from .registry import execute as _execute
from .registry import register

_PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")


def _substitute(value, params: dict):
    if isinstance(value, str):
        def repl(m: re.Match) -> str:
            name = m.group(1)
            if name not in params:
                raise KeyError(name)
            return str(params[name])
        return _PLACEHOLDER_RE.sub(repl, value)
    if isinstance(value, dict):
        return {k: _substitute(v, params) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v, params) for v in value]
    return value


def _substitute_tolerant(value, params):
    """Like _substitute, but a missing param is left as its {{placeholder}}
    (params is a dict whose __missing__ returns that) instead of raising."""
    if isinstance(value, str):
        return _PLACEHOLDER_RE.sub(lambda m: str(params[m.group(1)]), value)
    if isinstance(value, dict):
        return {k: _substitute_tolerant(v, params) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_tolerant(v, params) for v in value]
    return value


def _run_workflow(workflow_id, params=None, cancel_event=None) -> str:
    try:
        wid = int(workflow_id)
    except (TypeError, ValueError):
        return "error: workflow_id must be the numeric #id (see the suggested workflow or list_workflows)"

    workflow = store.get(wid)
    if workflow is None:
        return f"error: no workflow #{wid} (use list_workflows to find the right id)"
    if workflow["status"] != "active":
        return f"error: workflow #{wid} is not active (status={workflow['status']})"

    try:
        steps = json.loads(workflow["steps"])
    except (TypeError, ValueError):
        return f"error: workflow #{wid} has corrupted step data"

    provided = dict(params or {})
    resolved_steps = []
    missing: list[str] = []
    if workflow["mode"] == "guided":
        # A guided plan is TEXT the model carries out itself, so an unfilled
        # placeholder is not fatal: leave it visible as {{name}} and say which
        # values are still needed. 4 of the first 26 run_workflow calls failed
        # here for a param the model could have supplied in its own next step.
        class _Tolerant(dict):
            def __missing__(self, key):
                if key not in missing:
                    missing.append(key)
                return "{{" + key + "}}"
        tolerant = _Tolerant(provided)
        for step in steps:
            resolved_steps.append({
                "tool": step["tool"],
                "arguments": _substitute_tolerant(step["arguments"], tolerant),
                "note": step.get("note", ""),
            })
    else:
        try:
            for step in steps:
                resolved_steps.append({
                    "tool": step["tool"],
                    "arguments": _substitute(step["arguments"], provided),
                    "note": step.get("note", ""),
                })
        except KeyError as exc:
            return (
                f"error: missing parameter '{exc.args[0]}' for workflow #{wid}. "
                f"Its declared params are: {workflow['params']}"
            )

    if workflow["mode"] == "guided":
        lines = [
            f"Guided plan for workflow #{wid} (\"{workflow['title']}\") — carry these out "
            "yourself via your own tool calls, verifying as you go since this involves "
            "something that could have changed since it was captured:"
        ]
        if missing:
            lines.append(
                f"(Values still needed, left as placeholders: {', '.join(missing)} — "
                "fill them from the request/context as you carry out each step.)"
            )
        for i, s in enumerate(resolved_steps, 1):
            note = f"  — {s['note']}" if s["note"] else ""
            lines.append(f"{i}. {s['tool']}({json.dumps(s['arguments'])}){note}")
        store.record_use(wid)  # usage counted; no pass/fail signal at this layer
        return "\n".join(lines)

    # mode == "direct": actually run it.
    results = []
    for i, s in enumerate(resolved_steps, 1):
        if cancel_event is not None and cancel_event.is_set():
            store.record_use(wid, success=False)
            return f"Cancelled at step {i}/{len(resolved_steps)}.\n" + "\n".join(results)
        result = _execute(s["tool"], s["arguments"], cancel_event=cancel_event)
        results.append(f"step {i} [{s['tool']}]: {result}")
        if result.startswith("error:") or result.startswith("refused:"):
            store.record_use(wid, success=False)
            return (
                f"Workflow #{wid} stopped at step {i}/{len(resolved_steps)} — {result}\n\n"
                "Steps so far:\n" + "\n".join(results) + "\n\n"
                "Decide whether to retry that step differently, fall back to doing the rest "
                "manually, or report the limitation — do not just re-run this workflow unchanged."
            )

    store.record_use(wid, success=True)
    return (
        f"Workflow #{wid} completed all {len(resolved_steps)} steps directly (no per-step "
        "reasoning was applied). VERIFY the actual outcome before reporting success to the "
        "user — do not trust that it worked just because nothing errored.\n\n" + "\n".join(results)
    )


register(Tool(
    name="run_workflow",
    description=(
        "Run a saved workflow by its #id (surfaced in your context as a 'Saved workflow that may "
        "apply', or found via list_workflows). Only call this when the workflow genuinely matches "
        "what was asked — picking the right one is a judgment call, not a formality; if it doesn't "
        "really fit, ignore it and proceed normally instead. Fill `params` with the real values "
        "this specific request needs (e.g. which instance, which project). A 'direct' workflow "
        "executes immediately with no per-step reasoning, so verify the real outcome afterward "
        "rather than trusting it blindly. A 'guided' workflow instead hands you back a concrete "
        "plan to carry out yourself via your own normal tool calls."
    ),
    parameters={
        "type": "object",
        "properties": {
            "workflow_id": {"type": "integer", "description": "The #id of the workflow to run."},
            "params": {
                "type": "object",
                "description": "Values for this workflow's declared placeholders, e.g. {\"instance_id\": \"i-0abc123\"}.",
            },
        },
        "required": ["workflow_id"],
    },
    handler=_run_workflow,
    # A 'direct' run executes a whole sequence of tool calls itself, which may
    # include ones that aren't individually safe to run concurrently with
    # something else (create_tool, remember, ...) — treat the batch as unsafe
    # to parallelize, same reasoning already applied to those tools.
    parallel_safe=False,
))
