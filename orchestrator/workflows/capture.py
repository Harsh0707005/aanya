"""Decides on its own, entirely in the background, whether a just-completed
task should become a saved workflow — no confirmation, never asks the user.

Mirrors memory/consolidate.py's shape closely and deliberately: same
detached-subprocess trigger pattern (core.py spawns this instead of running it
inline, so capture never adds latency to the response the user is waiting on),
same "read the actions table, ask an independent LLM call to extract
something, write it" flow, same best-effort DB handling. The trigger CONDITION
is different — should_consolidate() fires off an accumulated BACKLOG across
many exchanges; this fires off ONE exchange's own tool-call count (see
core._looks_like_a_big_task), because the ask was specifically "when it
performed a big task", not a periodic batch.

Kept entirely separate from consolidation's own marker/threshold bookkeeping
(memory_state.consolidated_through_id) — this never reads or advances it, and
consolidation never touches the workflows table — so the two background
processes cannot interfere with each other even though they can both fire
from the same exchange.

Runnable directly: `python -m orchestrator.workflows.capture <exchange_id>`.
"""

import json
import subprocess
import threading
import sys
from pathlib import Path

from ..config import load_provider
from .. import user_scope
from ..memory import store as memory_store
from ..memory.consolidate import _parse_json  # same tolerant JSON extraction
from ..memory.embeddings import embed
from ..providers.base import Message
from . import rules, store

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEDUP_SIMILARITY = 0.90
_MAX_ACTIONS_SHOWN = 40

_EXTRACTION_SYSTEM_PROMPT = """\
You review ONE completed task (a user's request, the actions an assistant took to fulfil it, and its final answer) and decide whether it is worth saving as a REUSABLE WORKFLOW for next time — a concrete, replayable procedure, not a memory of a fact.

Return ONLY a JSON object (no prose before/after):
{
  "reusable": true | false,
  "title": "short name, e.g. 'Check SSM agent status on an EC2 instance'",
  "description": "a clear sentence describing what this accomplishes and when it applies — this is what FUTURE requests get matched against, so make it specific and complete",
  "mode": "guided" | "direct",
  "steps": [ { "tool": "exact registered tool name", "arguments": { ... }, "note": "optional" } ],
  "params": [ { "name": "placeholder_name", "description": "what value it needs" } ]
}
If not reusable, return {"reusable": false} and nothing else.

Only say true if this genuinely looks like something that will come up again in a similar form — a procedure, not a one-off action on one specific resource that won't recur (e.g. "delete THIS specific snapshot" is not reusable; "check disk space on a server" is). It must have taken more than one trivial step — a single simple tool call is never worth saving.

steps: copy the ACTUAL tool names and arguments from the actions shown below — do not paraphrase or invent one. Replace anything specific to THIS one target (an instance id, a path, a region, a hostname) with a {{param_name}} placeholder and declare it in params, so the workflow generalizes to a similar future request instead of only ever matching this exact one. A step with no target-specific value needs no placeholder.

mode is the most consequential field:
- 'direct': every step is deterministic and NONE of its values can go stale or change over time (a fixed command, a stable pathway). It will be replayed with NO reasoning per step, so only choose this when you are confident nothing here could have changed by the time it's replayed.
- 'guided': ANY step depends on something that could have changed since capture — a specific address or hostname, a resource that might be renamed/recreated/moved, a "current status" check, anything that would need re-verifying rather than blindly trusted. When genuinely unsure, choose 'guided'.
"""


def _build_extraction_prompt(exchange: dict, actions: list[dict]) -> str:
    parts = [
        f"User asked: {exchange['query']}",
        f"Assistant answered: {exchange['response']}",
        "",
        "Actions taken (in order):",
    ]
    for a in actions[:_MAX_ACTIONS_SHOWN]:
        if a["status"] != "ok":
            continue  # a failed step isn't part of the procedure that worked
        args = a.get("full_args") or a.get("args_preview") or ""
        line = f"- {a['tool_name']}({args})"
        if a.get("result_preview"):
            line += f"\n  -> {a['result_preview'][:300]}"
        parts.append(line)
    return "\n".join(parts)


def _save_if_reusable(parsed: dict, exchange_id: int) -> None:
    if not isinstance(parsed, dict) or not parsed.get("reusable"):
        return
    title = (parsed.get("title") or "").strip()
    description = (parsed.get("description") or "").strip()
    steps = parsed.get("steps")
    params = parsed.get("params") or []
    if not title or not description:
        return

    error = rules.validate_steps(steps, params)
    if error:
        print(f"[workflows] capture: extracted workflow failed validation, dropping: {error}",
              file=sys.stderr)
        return

    emb = embed(description)
    if emb is None:
        return  # no OPENAI_API_KEY — nothing to match against later anyway

    # SKIP if this is the same procedure as one already saved (shared target
    # site/app lowers the bar — see rules.redundant_workflow). Autonomous
    # background capture must NEVER supersede an existing workflow: a run can
    # fail or take the wrong surface, and a capture from it would otherwise
    # silently clobber a good TAUGHT workflow (this really happened — a failed
    # own-Chrome run replaced the Opera-GX one it couldn't use). Only the
    # user-driven paths (learn mode / save_workflow) supersede; capture only
    # ever ADDS something genuinely new.
    if rules.redundant_workflow(emb, f"{title} {description}", store.all_workflows(),
                                exclude_source_exchange_id=exchange_id) is not None:
        print("[workflows] capture: same procedure as an existing workflow, leaving it as is",
              file=sys.stderr)
        return

    mode, _note = rules.classify_mode(parsed.get("mode", "guided"), steps)
    new_id = store.create(
        title=title, description=description, description_embedding=emb,
        mode=mode, steps=json.dumps(steps), params=json.dumps(params),
        source_exchange_id=exchange_id,
    )
    if new_id is not None:
        print(f"[workflows] captured workflow #{new_id} (\"{title}\", mode={mode}) "
              f"from exchange {exchange_id}", file=sys.stderr)


def main(exchange_id: int) -> None:
    exchange = memory_store.get_exchange(exchange_id)
    if exchange is None:
        return
    actions = memory_store.actions_for_exchanges([exchange_id])
    successful = [a for a in actions if a["status"] == "ok"]
    if len(successful) < 2:
        return  # too little to be worth an LLM call at all

    try:
        provider = load_provider()
        response = provider.complete(
            messages=[Message(role="user",
                              content=_build_extraction_prompt(exchange, actions))],
            system=_EXTRACTION_SYSTEM_PROMPT,
        )
    except Exception as exc:
        print(f"[workflows] capture LLM call failed: {exc}", file=sys.stderr)
        return

    parsed = _parse_json(response.content)
    _save_if_reusable(parsed, exchange_id)


_children: list = []
_children_lock = threading.Lock()
_MAX_CHILDREN = 2


def trigger_background_capture(exchange_id: int) -> None:
    """Spawn a fully detached process so the current call is never delayed —
    identical pattern to consolidate.trigger_background_consolidation().

    At most `_MAX_CHILDREN` capture processes at once; past that the exchange
    is skipped (capture is best-effort learning, and a burst of turns must
    not become a burst of Python processes)."""
    with _children_lock:
        _children[:] = [c for c in _children if c.poll() is None]
        if len(_children) >= _MAX_CHILDREN:
            return
    try:
        child = subprocess.Popen(
            [sys.executable, "-m", "orchestrator.workflows.capture", str(exchange_id)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            cwd=str(_REPO_ROOT),
            env=user_scope.subprocess_env(),  # act as the run's user, not the owner
        )
        with _children_lock:
            _children.append(child)
    except Exception as exc:
        print(f"[workflows] warning: failed to start background capture: {exc}", file=sys.stderr)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python -m orchestrator.workflows.capture <exchange_id>", file=sys.stderr)
        sys.exit(1)
    user_scope.bind_from_env()
    main(int(sys.argv[1]))
