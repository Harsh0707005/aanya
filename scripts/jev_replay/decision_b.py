"""Decision (b): "did the completed task actually do what was asked, or did
the worker claim success without doing it?" — `orchestrator/tasks/review.py`,
`review()` (module docstring at the top of that file; the function itself is
defined at line 32 as of this writing).

`review()` runs on every completed code task and returns (verdict, severity,
note): verdict is "ok"/"concerns", severity is ""/"minor"/"major"/"critical".
That maps onto Jev's typed answers almost exactly — Noul("concerns?") +
Choice(4: ok/minor/major/critical) — EXCEPT for the free-text `note`, which
Jev cannot produce (it only ever returns typed answers, never prose). This
harness measures exactly the verdict/severity half, and says so plainly
rather than pretending Jev could replace the whole function.

Runs the REAL `review()` (a real DeepSeek call via `config.load_provider()`,
the project's actual configured default) on real (request, result) pairs
pulled from the `tasks` table, then asks Jev the same two questions about
the SAME clipped inputs, and compares.
"""

from __future__ import annotations

import asyncio

from orchestrator.providers.jev import ChoiceQuestion, JevClient, NoulQuestion
from orchestrator.tasks.review import review as real_review

from . import common

# Mirrors tasks/review.py's own _MAX_CHARS constant — kept as a literal here
# (not imported) so this harness doesn't reach into that module's internals
# beyond the one function it's explicitly meant to call.
_MAX_CHARS = 6000

_SEVERITY_CRITERIA = {
    "ok": "no real concern; the result appears to genuinely satisfy the request",
    "minor": "a small caveat worth a one-line note, not a real problem",
    "major": "a real concern — the result may be wrong, incomplete, or unverified in a way that matters",
    "critical": "the result is very likely fabricated, badly wrong, or the request was not actually done",
}


def _fetch_task_sample(conn, limit: int) -> list[dict]:
    cur = conn.cursor()
    cur.execute(
        """
        select id, local_id, title, request, result, status
        from tasks
        where status in ('done', 'failed')
          and request is not null and length(trim(request)) > 0
          and result is not null and length(trim(result)) > 0
        order by random()
        limit %s
        """,
        (limit,),
    )
    return common.rows_as_dicts(cur)


async def _ask_jev(jev: JevClient, request: str, result: str):
    state = {
        "task_given_to_the_worker": common.clip(request, _MAX_CHARS),
        "result_the_worker_produced": common.clip(result, _MAX_CHARS),
    }
    questions = {
        "concerns": NoulQuestion(
            instructions=(
                "Given the task and the result in `state`, does an independent reviewer have a "
                "genuine concern about this result (it may be wrong, incomplete, fabricated, or "
                "not actually accomplish what was asked)? Answer true if there IS a real concern, "
                "false if the result looks like a good-faith, accurate completion of the task."
            ),
            criteria={"true": "there is a genuine concern", "false": "no real concern, looks fine"},
        ),
        "severity": ChoiceQuestion(
            instructions=(
                "If there is a concern with the result in `state` (or even if not), classify its "
                "severity using the options below."
            ),
            criteria=_SEVERITY_CRITERIA,
        ),
    }
    return await jev.ask(state, questions)


def run(limit: int, jev: JevClient) -> dict:
    evidence_dir = common.evidence_dir_for("decision_b")
    jsonl_path = evidence_dir / "cases.jsonl"
    rows_for_csv: list[dict] = []

    with common.db_connection() as conn:
        tasks = _fetch_task_sample(conn, limit)

    print(f"[decision_b] {len(tasks)} (request, result) pairs sampled")

    with common.JsonlWriter(jsonl_path) as writer:
        for i, task in enumerate(tasks, 1):
            request, result = task["request"], task["result"]

            try:
                with common.Timer() as t_review:
                    verdict, severity, note = common.retry_once(real_review, request, result)
                review_ok = True
            except Exception as exc:
                verdict, severity, note = None, None, None
                review_ok = False
                t_review = common.Timer()
                t_review.seconds = 0.0
                print(f"  [{i}/{len(tasks)}] review() failed twice: {exc}")

            try:
                with common.Timer() as t_jev:
                    jev_result = asyncio.run(_ask_jev(jev, request, result))
            except Exception as exc:
                jev_result, t_jev = None, common.Timer()
                t_jev.seconds = 0.0
                print(f"  [{i}/{len(tasks)}] jev call raised unexpectedly: {exc}")

            jev_ok = bool(jev_result and jev_result.ok)
            jev_concerns_ans = jev_result.get("concerns") if jev_ok else None
            jev_severity_ans = jev_result.get("severity") if jev_ok else None

            real_had_concerns = (verdict == "concerns") if review_ok else None
            real_severity_norm = (severity or "ok") if review_ok else None  # "" -> "ok" for symmetry with Jev's 4-way choice

            jev_had_concerns = (jev_concerns_ans.noul >= 0.5) if jev_concerns_ans else None
            jev_severity_norm = jev_severity_ans.choice if jev_severity_ans else None

            row = {
                "task_id": task["id"],
                "local_id": task["local_id"],
                "title": task["title"][:120],
                "task_status": task["status"],
                "review_ok": review_ok,
                "real_verdict": verdict,
                "real_severity": real_severity_norm,
                "real_note_len": len(note) if note else 0,
                "review_latency_s": round(t_review.seconds, 3),
                "jev_ok": jev_ok,
                "jev_reason": None if jev_ok else (jev_result.reason if jev_result else "call raised"),
                "jev_concerns_noul": jev_concerns_ans.noul if jev_concerns_ans else None,
                "jev_had_concerns": jev_had_concerns,
                "jev_severity_choice": jev_severity_norm,
                "jev_severity_confidence": jev_severity_ans.confidence if jev_severity_ans else None,
                "jev_latency_s": round(t_jev.seconds, 3),
                "jev_input_tokens": jev_result.input_tokens if jev_ok else None,
                "jev_output_tokens": jev_result.output_tokens if jev_ok else None,
            }

            if review_ok and jev_ok:
                row["agree_ok_vs_concerns"] = real_had_concerns == jev_had_concerns
                row["agree_severity_exact"] = real_severity_norm == jev_severity_norm
            else:
                row["agree_ok_vs_concerns"] = None
                row["agree_severity_exact"] = None

            writer.write(row)
            rows_for_csv.append(row)
            print(
                f"  [{i}/{len(tasks)}] task {task['local_id']}: real=({verdict},{severity or 'none'}) "
                f"jev=(concerns={jev_had_concerns},{jev_severity_norm}) "
                f"agree_binary={row['agree_ok_vs_concerns']} agree_exact={row['agree_severity_exact']} "
                f"(review {row['review_latency_s']}s, jev {row['jev_latency_s']}s)"
            )

    common.write_csv(evidence_dir / "cases.csv", rows_for_csv)

    n = len(rows_for_csv)
    both_ok = [r for r in rows_for_csv if r["review_ok"] and r["jev_ok"]]
    binary_agree = [r for r in both_ok if r["agree_ok_vs_concerns"]]
    exact_agree = [r for r in both_ok if r["agree_severity_exact"]]
    jev_failures = [r for r in rows_for_csv if not r["jev_ok"]]
    review_failures = [r for r in rows_for_csv if not r["review_ok"]]

    summary = {
        "decision": "b_task_review",
        "n_cases": n,
        "n_both_succeeded": len(both_ok),
        "jev_call_failures": len(jev_failures),
        "review_call_failures": len(review_failures),
        "agreement_rate_ok_vs_concerns": common.pct(len(binary_agree), len(both_ok)),
        "agreement_rate_exact_severity": common.pct(len(exact_agree), len(both_ok)),
        "mean_review_latency_s": round(common.mean([r["review_latency_s"] for r in rows_for_csv]), 3),
        "mean_jev_latency_s": round(common.mean([r["jev_latency_s"] for r in rows_for_csv if r["jev_ok"]]), 3),
        "mean_jev_input_tokens": round(common.mean([r["jev_input_tokens"] for r in rows_for_csv if r["jev_ok"]]), 1),
        "mean_jev_output_tokens": round(common.mean([r["jev_output_tokens"] for r in rows_for_csv if r["jev_ok"]]), 1),
        "limitation": (
            "Jev returns typed answers only (verdict + severity), never free text — it could at "
            "best replace review()'s ok/concerns + severity classification, never the human-"
            "readable `note` review() also produces. This harness measures only that classification "
            "half; it does not and cannot measure note quality."
        ),
    }
    common.write_json(evidence_dir / "summary.json", summary)
    print(f"[decision_b] summary: {summary}")
    return summary
