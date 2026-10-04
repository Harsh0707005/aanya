"""Post-task reflection: after a substantive task, aanya looks back at how it
went and remembers what would make her faster or better next time.

The other background learners each capture ONE shape of thing: consolidation
extracts durable facts, workflow-capture saves replayable procedures, tool-
lessons record malformed calls. None of them capture the thing a person would
after finishing an awkward task — "that took too long because I probed the AX
tree, missed, and fell back to vision; next time, for that app, go straight to
vision." This closes that gap: it reflects on the whole trail (INCLUDING the
failures and retries, which is where the inefficiency lessons live) and writes
what it learned to the places that surface it back automatically —
`app_memory` for per-app control knowledge, and long-term `memories` (feedback
type) for general "work this way next time" guidance.

Same machinery as workflows/capture.py and memory/consolidate.py: a fully
detached subprocess so it never adds latency to the response, one independent
LLM call, best-effort DB handling. Gated (in core._looks_like_a_big_task) so it
only runs on tasks big enough to be worth reflecting on. Runnable directly:
`python -m orchestrator.reflect <exchange_id>`.
"""

import subprocess
import sys
from pathlib import Path

from .config import load_provider
from .memory import store as memory_store
from .memory.consolidate import _parse_json, _store_fact
from .providers.base import Message
from . import app_memory, user_scope

_REPO_ROOT = Path(__file__).resolve().parents[1]
_MAX_ACTIONS_SHOWN = 60

_REFLECTION_SYSTEM_PROMPT = """\
You are reviewing ONE task an AI assistant just completed — the request, the FULL ordered trail of tool calls it made (including the ones that FAILED and the retries), and its final answer. Your job is to reflect like a thoughtful operator doing a quick retro: what would make this faster or more reliable NEXT time?

Look especially for:
- Wasted or redundant steps — the same thing tried several ways, a probe that failed and was worked around, a verification repeated more than needed.
- The approach that actually WORKED for a fiddly action (so it can be reused instead of re-derived).
- Quirks of a specific app or website or tool that caused the friction (e.g. "this app's search field isn't in the accessibility tree, so find_element fails and vision is needed").

Return ONLY a JSON object (no prose before/after):
{
  "app_notes": [
    { "app": "exact app name, e.g. Finder or Slack", "kind": "quirk|approach|element|path|note", "note": "one concrete, reusable sentence about how to control this app faster/better next time" }
  ],
  "findings": [
    { "type": "feedback", "content": "one durable, reusable lesson about how to work better next time — general, not tied to this one target", "confidence": 0.0-1.0 }
  ]
}

Rules:
- Only include a note/finding that is GENUINELY reusable and would change what she does next time. If the task went smoothly and there is nothing to learn, return {"app_notes": [], "findings": []}.
- app_notes: ONLY when the task drove a native app (via desktop_control). Name the app exactly. Prefer 'quirk' for a gotcha and 'approach' for the working method. Be specific and imperative ("For Finder search, the field isn't in the AX tree — use look_at_screen/click_where_vision_says directly, skip find_element").
- findings: durable guidance about method, phrased as "do X next time" / "avoid Y". Keep them general (reusable across future tasks), NOT a fact about this one target. Almost always type "feedback".
- NEVER record a live/volatile value (a token, an IP, a current status, a specific person's message, a one-off id). Only stable know-how.
- Be terse. A handful of high-value notes beats a long list. Empty arrays are the right answer for a clean run.
"""


def _build_prompt(exchange: dict, actions: list[dict]) -> str:
    parts = [
        f"Request: {exchange['query']}",
        f"Final answer: {exchange['response']}",
        "",
        "Tool-call trail (in order; note which FAILED):",
    ]
    for a in actions[:_MAX_ACTIONS_SHOWN]:
        args = a.get("full_args") or a.get("args_preview") or ""
        status = a.get("status") or "ok"
        marker = "" if status == "ok" else f" [{status.upper()}]"
        line = f"- {a['tool_name']}({args}){marker}"
        if a.get("result_preview"):
            line += f"\n  -> {a['result_preview'][:200]}"
        parts.append(line)
    return "\n".join(parts)


def _store(parsed: dict, source_exchange_id: int | None = None) -> None:
    if not isinstance(parsed, dict):
        return
    # --- per-app control knowledge -> app_memory (surfaced back on next visit)
    app_notes = parsed.get("app_notes")
    if not isinstance(app_notes, list):
        app_notes = []
    saved_apps = 0
    for n in app_notes:
        if not isinstance(n, dict):
            continue
        app = (n.get("app") or "").strip()
        note = (n.get("note") or "").strip()
        kind = (n.get("kind") or "note").strip().lower()
        if app and note and app_memory.add(app, note, kind=kind, source="reflection"):
            saved_apps += 1

    # --- general method lessons -> long-term memory (feedback type)
    raw_findings = parsed.get("findings")
    findings = [f for f in raw_findings if isinstance(f, dict)] if isinstance(raw_findings, list) else []
    saved_findings = 0
    if findings:
        existing = memory_store.all_memories()  # for dedup/supersession
        entity_index = {k: set(v) for k, v in memory_store.entities_for_memories([m['id'] for m in existing]).items()}
        for f in findings:
            fact = {
                "type": f.get("type") or "feedback",
                "content": (f.get("content") or "").strip(),
                "confidence": f.get("confidence", 0.7),
            }
            if not fact["content"]:
                continue
            mem_id, _ = _store_fact(existing, fact, source_exchange_id=source_exchange_id, entity_index=entity_index)
            if mem_id is not None:
                saved_findings += 1
                # keep `existing` current so later findings dedup against it too
                existing.append({"id": mem_id, "content": fact["content"],
                                 "type": fact["type"], "embedding": None})
    if saved_apps or saved_findings:
        print(f"[reflect] learned {saved_apps} app note(s), {saved_findings} finding(s)",
              file=sys.stderr)


def main(exchange_id: int) -> None:
    exchange = memory_store.get_exchange(exchange_id)
    if exchange is None:
        return
    actions = memory_store.actions_for_exchanges([exchange_id])
    if len(actions) < 2:
        return  # too little happened to be worth reflecting on
    # Nothing to learn from unless there was some friction OR real multi-step
    # work — but let the LLM decide; it returns empty arrays for a clean run.
    try:
        provider = load_provider()
        response = provider.complete(
            messages=[Message(role="user", content=_build_prompt(exchange, actions))],
            system=_REFLECTION_SYSTEM_PROMPT,
        )
    except Exception as exc:
        print(f"[reflect] LLM call failed: {exc}", file=sys.stderr)
        return
    _store(_parse_json(response.content), source_exchange_id=exchange_id)


def trigger_background_reflection(exchange_id: int) -> None:
    """Spawn a fully detached process so the current call is never delayed —
    identical pattern to workflow-capture / consolidation triggers."""
    try:
        subprocess.Popen(
            [sys.executable, "-m", "orchestrator.reflect", str(exchange_id)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            cwd=str(_REPO_ROOT),
            env=user_scope.subprocess_env(),  # act as the run's user, not the owner
        )
    except Exception as exc:
        print(f"[reflect] warning: failed to start background reflection: {exc}", file=sys.stderr)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        user_scope.bind_from_env()
        main(int(sys.argv[1]))
