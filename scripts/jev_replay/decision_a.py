"""Decision (a): "is a task actually running / is it stuck?"

Reconstructs real action histories for completed/failed tasks from the
`actions` table, runs the REAL `turn_limit_inspector.inspect_turn_limit()`
(the actual DeepSeek-backed inspector this project ships) on each as a
"budget exhausted right here" simulation, then asks Jev an equivalent Noul
question over the EXACT SAME textual context (we hand Jev the inspector's
own `_build_user_prompt(ctx)` output, so both judges see identical
information — no separate, possibly-unfair reconstruction). Ground truth is
the inspector's own verdict, not some external truth — this file never
claims otherwise.

`timeout_inspector.py` (the sibling module for subprocess wall/idle
timeouts) is not separately exercised here: it shares the exact same prompt
shape (VERDICT/REASON, STUCK vs PROGRESS), the same fail-closed posture, and
the same single-LLM-call mechanism as turn_limit_inspector — there's no
independent decision surface to measure a second time, only a different
trigger condition (idle/wall subprocess timeout vs turn-budget exhaustion)
that this project doesn't log historical instances of. Measuring one is
representative of the mechanism both use.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from orchestrator.providers.jev import JevClient, NoulQuestion
from orchestrator.turn_limit_inspector import (
    DEFAULT_LLM_TIMEOUT_SECONDS,
    TurnLimitInspectionContext,
    _build_user_prompt,
    inspect_turn_limit,
)

from . import common

_ABSTAIN_LOW, _ABSTAIN_HIGH = 0.4, 0.6


def _fetch_task_sample(conn, limit: int) -> list[dict]:
    cur = conn.cursor()
    cur.execute(
        """
        select id, local_id, title, request, status, created_at, started_at, finished_at
        from tasks
        where status in ('done', 'failed')
          and request is not null and length(trim(request)) > 0
        order by random()
        limit %s
        """,
        (limit * 4,),  # oversample; many will have too few/no matching actions
    )
    return common.rows_as_dicts(cur)


def _fetch_actions_for_task(conn, task: dict) -> list[dict]:
    source = f"task:{task['local_id']}:{task['title']}"
    cur = conn.cursor()
    cur.execute(
        """
        select tool_name, status, args_preview, result_preview, duration_ms, created_at
        from actions
        where source = %s
        order by created_at
        """,
        (source,),
    )
    rows = common.rows_as_dicts(cur)
    started, finished = task.get("started_at"), task.get("finished_at")
    slack = timedelta(minutes=10)

    def in_window(ts):
        if started and ts < started - slack:
            return False
        if finished and ts > finished + slack:
            return False
        return True

    filtered = [r for r in rows if in_window(r["created_at"])]
    for r in filtered:
        r.pop("created_at", None)
    return filtered


def run(limit: int, jev: JevClient, llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS) -> dict:
    evidence_dir = common.evidence_dir_for("decision_a")
    jsonl_path = evidence_dir / "cases.jsonl"
    rows_for_csv: list[dict] = []

    with common.db_connection() as conn:
        candidates = _fetch_task_sample(conn, limit)
        cases: list[dict] = []
        for task in candidates:
            actions = _fetch_actions_for_task(conn, task)
            if len(actions) < 2:
                continue
            cases.append({"task": task, "actions": actions})
            if len(cases) >= limit:
                break

    print(f"[decision_a] {len(cases)} tasks with a usable action trail (of {len(candidates)} sampled)")

    with common.JsonlWriter(jsonl_path) as writer:
        for i, case in enumerate(cases, 1):
            task, actions = case["task"], case["actions"]
            ctx = TurnLimitInspectionContext(
                goal=task["request"],
                turns_used=len(actions),
                turn_budget=len(actions),
                extension_round=0,
                action_history=actions,
                extra_notes=(
                    f"(Replay harness note, not seen by the real inspector in production: "
                    f"this task's real recorded status was '{task['status']}'.)"
                ),
            )
            shared_prompt = _build_user_prompt(ctx)

            try:
                with common.Timer() as t_llm:
                    inspector_result = common.retry_once(
                        inspect_turn_limit, ctx, llm_timeout_seconds=llm_timeout_seconds
                    )
                inspector_ok = True
            except Exception as exc:
                inspector_result, inspector_ok = None, False
                t_llm = common.Timer()
                t_llm.seconds = 0.0
                print(f"  [{i}/{len(cases)}] inspector call failed twice: {exc}")

            jev_question = NoulQuestion(
                instructions=(
                    "Based on the tool-call history and outputs given above, is this AI agent "
                    "still making genuine forward progress toward its stated goal, or is it "
                    "stuck/thrashing (repeating the same failure, looping with no new information, "
                    "blocked on something more attempts won't fix)?"
                ),
                criteria={
                    "true": "still making genuine forward progress (not stuck)",
                    "false": "stuck/thrashing, no genuine forward progress",
                },
            )

            # The harness uses a generous timeout (measurement, not a live
            # decision) so a larger real action history doesn't spuriously
            # count as "unavailable" — the production default is stricter
            # (JevClient's own DEFAULT_TIMEOUT_SECONDS, 2.0s); the
            # `would_have_timed_out_at_2s` field below reports, for every
            # call that DID succeed, whether it took longer than that
            # stricter production budget would allow.
            async def _ask():
                return await jev.ask_one(shared_prompt, jev_question, timeout_seconds=10.0)

            try:
                with common.Timer() as t_jev:
                    jev_result = asyncio.run(_ask())
            except Exception as exc:
                jev_result, t_jev = None, common.Timer()
                t_jev.seconds = 0.0
                print(f"  [{i}/{len(cases)}] jev call raised unexpectedly: {exc}")

            row = {
                "task_id": task["id"],
                "local_id": task["local_id"],
                "title": task["title"][:120],
                "task_status": task["status"],
                "n_actions": len(actions),
                "inspector_ok": inspector_ok,
                "inspector_stuck": inspector_result.stuck if inspector_ok else None,
                "inspector_fallback": inspector_result.fallback if inspector_ok else None,
                "inspector_reason": inspector_result.reason if inspector_ok else None,
                "inspector_latency_s": round(t_llm.seconds, 3),
                "jev_ok": bool(jev_result and jev_result.ok),
                "jev_reason": None if (jev_result and jev_result.ok) else (jev_result.reason if jev_result else "call raised"),
                "jev_noul": (jev_result.get("answer").noul if jev_result and jev_result.ok else None),
                "jev_confidence": (
                    jev_result.get("answer").effective_confidence if jev_result and jev_result.ok else None
                ),
                "jev_latency_s": round(t_jev.seconds, 3),
                "jev_input_tokens": jev_result.input_tokens if jev_result and jev_result.ok else None,
                "jev_output_tokens": jev_result.output_tokens if jev_result and jev_result.ok else None,
                "would_have_timed_out_at_prod_default_2s": (
                    (t_jev.seconds > 2.0) if (jev_result and jev_result.ok) else None
                ),
            }

            if row["jev_ok"] and row["jev_noul"] is not None:
                if _ABSTAIN_LOW <= row["jev_noul"] <= _ABSTAIN_HIGH:
                    row["jev_abstain"] = True
                    row["jev_stuck_prediction"] = None
                else:
                    row["jev_abstain"] = False
                    row["jev_stuck_prediction"] = row["jev_noul"] < 0.5
            else:
                row["jev_abstain"] = None
                row["jev_stuck_prediction"] = None

            if inspector_ok and row["jev_stuck_prediction"] is not None:
                row["agree"] = row["jev_stuck_prediction"] == inspector_result.stuck
            else:
                row["agree"] = None

            writer.write(row)
            rows_for_csv.append({k: v for k, v in row.items()})
            print(
                f"  [{i}/{len(cases)}] task {task['local_id']} ({task['status']}, {len(actions)} actions): "
                f"inspector_stuck={row['inspector_stuck']} jev_noul={row['jev_noul']} "
                f"agree={row['agree']} (llm {row['inspector_latency_s']}s, jev {row['jev_latency_s']}s)"
            )

    common.write_csv(evidence_dir / "cases.csv", rows_for_csv)

    n = len(rows_for_csv)
    confident_pairs = [r for r in rows_for_csv if r["agree"] is not None]
    agreements = [r for r in confident_pairs if r["agree"]]
    abstentions = [r for r in rows_for_csv if r.get("jev_abstain")]
    jev_failures = [r for r in rows_for_csv if not r["jev_ok"]]
    inspector_failures = [r for r in rows_for_csv if not r["inspector_ok"]]

    summary = {
        "decision": "a_stuck_task_inspector",
        "n_cases": n,
        "jev_call_failures": len(jev_failures),
        "inspector_call_failures": len(inspector_failures),
        "abstention_rate": common.pct(len(abstentions), n),
        "agreement_rate_among_confident_pairs": common.pct(len(agreements), len(confident_pairs)),
        "n_confident_pairs": len(confident_pairs),
        "mean_inspector_latency_s": round(common.mean([r["inspector_latency_s"] for r in rows_for_csv]), 3),
        "mean_jev_latency_s": round(common.mean([r["jev_latency_s"] for r in rows_for_csv if r["jev_ok"]]), 3),
        "mean_jev_input_tokens": round(common.mean([r["jev_input_tokens"] for r in rows_for_csv if r["jev_ok"]]), 1),
        "mean_jev_output_tokens": round(common.mean([r["jev_output_tokens"] for r in rows_for_csv if r["jev_ok"]]), 1),
        "harness_used_timeout_s": 10.0,
        "production_default_timeout_s": 2.0,
        "pct_successful_calls_that_would_have_missed_the_2s_prod_default": common.pct(
            len([r for r in rows_for_csv if r.get("would_have_timed_out_at_prod_default_2s")]),
            len([r for r in rows_for_csv if r["jev_ok"]]),
        ),
    }
    common.write_json(evidence_dir / "summary.json", summary)
    print(f"[decision_a] summary: {summary}")
    return summary
