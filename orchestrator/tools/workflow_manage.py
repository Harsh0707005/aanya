"""Capturing and managing saved workflows — explicit, user-triggered saving.

The AUTOMATIC counterpart — aanya deciding on her own, after a big task,
without asking — lives in workflows/capture.py and runs entirely in the
background (spawned from core.py). This file is for when the USER explicitly
asks her to save something as a workflow; per the same "never ask, just do"
rule, this also saves straight to active with no separate confirmation step.

  save_workflow    — saves a workflow now, at the user's explicit request.
  list_workflows   — what's saved.
  forget_workflow  — delete one, e.g. it's stale or wrong.

Validation and mode-classification are shared with workflows/capture.py via
workflows/rules.py, so the explicit and automatic paths can never disagree on
what counts as a valid step or a safe-to-run-directly one.

Same self-editing-tool shape as memory_self.py (remember/search_memory/
update_memory/forget) — deliberately mirrored, not reinvented.
"""

import json

from ..memory.embeddings import embed
from ..workflows import rules, store
from .base import Tool
from .registry import register

_DEDUP_SIMILARITY = 0.90


def _save_workflow(title, description, mode, steps, params=None) -> str:
    title = (title or "").strip()
    description = (description or "").strip()
    if not title or not description:
        return "error: both 'title' and 'description' are required"
    params = params or []

    error = rules.validate_steps(steps, params)
    if error:
        return error

    emb = embed(description)
    if emb is None:
        return "error: can't save a workflow — embeddings are unavailable (no OPENAI_API_KEY set)."

    # SKIP if the same procedure is already saved (shared target lowers the bar
    # — rules.redundant_workflow). Do NOT overwrite: a background worker that
    # saves a "corrected" workflow mid-run must never clobber a good taught one
    # (this happened repeatedly — a blob-based worker save kept replacing the
    # clean discrete-step workflow). Updating a workflow is the user's job:
    # re-teach (learn mode unlearns then persists) or forget_workflow first.
    dup = rules.redundant_workflow(emb, f"{title} {description}", store.all_workflows())
    if dup is not None:
        return (
            f"Already have a workflow for this: #{dup['id']} \"{dup['title']}\". Not overwriting it "
            "(a saved workflow is only changed by re-teaching or forget_workflow). Reuse it with "
            "run_workflow, or forget_workflow it first if it is stale and you want to re-save."
        )

    resolved_mode, note = rules.classify_mode(mode, steps)
    new_id = store.create(
        title=title, description=description, description_embedding=emb,
        mode=resolved_mode, steps=json.dumps(steps), params=json.dumps(params),
    )
    if new_id is None:
        return "error: could not save the workflow (database unavailable)"
    tail = f" {note}" if note else ""
    return f"Saved workflow #{new_id} (\"{title}\", mode={resolved_mode}).{tail}"


def _list_workflows() -> str:
    workflows = store.all_workflows()
    if not workflows:
        return "No saved workflows yet."
    lines = []
    for w in workflows:
        try:
            params = json.loads(w.get("params") or "[]")
        except (TypeError, ValueError):
            params = []
        param_names = ", ".join(p.get("name", "?") for p in params if isinstance(p, dict)) or "none"
        lines.append(
            f"#{w['id']} [{w['mode']}] {w['title']} — {w['description']} "
            f"(params: {param_names}; used {w['use_count']}x, "
            f"{w['success_count']} ok / {w['failure_count']} failed)"
        )
    return "\n".join(lines)


def _forget_workflow(workflow_id) -> str:
    try:
        wid = int(workflow_id)
    except (TypeError, ValueError):
        return "error: workflow_id must be the numeric #id (see list_workflows)"
    if store.delete(wid):
        return f"Deleted workflow #{wid}."
    return f"error: no workflow #{wid} (use list_workflows to find the right id)"


register(Tool(
    name="save_workflow",
    description=(
        "Save what you just did as a reusable workflow, when the USER EXPLICITLY asks you to "
        "('save this as a workflow', 'remember how you did that so it's faster next time'). Most "
        "workflows get captured automatically in the background after a big task — this tool is "
        "for an explicit ask, or for saving something right now instead of waiting. Saves "
        "immediately (no confirmation step) — use the exact tool names and arguments you just "
        "used, before they scroll out of context. Only worth doing for something genuinely "
        "reusable, not a one-off action on one specific resource that won't recur."
    ),
    parameters={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Short name, e.g. 'Check SSM agent status on an EC2 instance'."},
            "description": {
                "type": "string",
                "description": (
                    "A clear sentence describing what this accomplishes and when it applies — this is "
                    "what future requests get matched against, so make it specific and complete."
                ),
            },
            "mode": {
                "type": "string",
                "enum": ["guided", "direct"],
                "description": (
                    "'direct': every step is deterministic and none of its values can go stale or change "
                    "over time (a fixed command, a stable pathway) — safe to replay with no reasoning per "
                    "step, so it's fast. 'guided': ANY step depends on something that could have changed "
                    "since capture — a specific address or hostname, a resource that might be renamed, "
                    "recreated or moved, a 'current status' check, anything you'd want to re-verify rather "
                    "than blindly trust. When genuinely unsure, choose 'guided' — a wrongly-labelled "
                    "'direct' workflow is downgraded automatically, but don't rely on that."
                ),
            },
            "steps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "tool": {"type": "string", "description": "The exact registered tool name you called, e.g. 'run_shell' or 'aws_integration'."},
                        "arguments": {
                            "type": "object",
                            "description": (
                                "The exact arguments you used. Use {{param_name}} inside a string value "
                                "anywhere the value is specific to THIS run's target (an instance id, a "
                                "path, a region) instead of hardcoding it, and declare that name in "
                                "'params' — so the workflow generalizes instead of only ever matching today."
                            ),
                        },
                        "note": {"type": "string", "description": "Optional: what this step does."},
                    },
                    "required": ["tool", "arguments"],
                },
                "description": "The exact ordered tool calls that accomplished this, copied from what you actually just did — do not paraphrase or guess an argument you don't clearly remember.",
            },
            "params": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["name", "description"],
                },
                "description": "Every {{name}} placeholder used inside steps, with a short description of what value it needs at run time. Empty only if this workflow genuinely has no target-specific parameter.",
            },
        },
        "required": ["title", "description", "mode", "steps"],
    },
    handler=_save_workflow,
    # Read-modify-write (dedup check reads all workflows, then inserts) —
    # same reasoning as remember/update_memory/forget being non-parallel-safe.
    parallel_safe=False,
))

register(Tool(
    name="list_workflows",
    description="List every saved workflow, with its id, mode, and usage counts. Use when the user asks what workflows you have, or to find an id for forget_workflow.",
    parameters={"type": "object", "properties": {}},
    handler=_list_workflows,
))

register(Tool(
    name="forget_workflow",
    description="Permanently delete a saved workflow by its #id — the user no longer wants it kept, or it's stale/wrong. Find the id with list_workflows first.",
    parameters={
        "type": "object",
        "properties": {"workflow_id": {"type": "integer", "description": "The #id to delete."}},
        "required": ["workflow_id"],
    },
    handler=_forget_workflow,
    parallel_safe=False,
))
