"""CLI entry point for the Jev replay harness.

    python -m scripts.jev_replay.harness --decision a --limit 40
    python -m scripts.jev_replay.harness --decision all --limit 40

Read-only against the live orchestrator Postgres DB; makes real calls to
both the configured default ModelProvider (DeepSeek, per this repo's .env)
and the real Jev API. Never wires Jev into any live decision — see
docs/jev-integration-stage1-report.md for the write-up of what this found.
"""

from __future__ import annotations

import argparse
import sys
import time

from orchestrator.providers.jev import JevClient

from . import common
from . import decision_a, decision_b, decision_c, decision_d

_DECISIONS = {
    "a": ("stuck-task inspector", decision_a.run),
    "b": ("task review", decision_b.run),
    "c": ("memory rerank", decision_c.run),
    "d": ("voice junk gate", decision_d.run),
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--decision", choices=[*sorted(_DECISIONS), "all"], default="all",
        help="Which decision point to replay (a/b/c/d, or all).",
    )
    parser.add_argument("--limit", type=int, default=40, help="Sample size per decision point.")
    args = parser.parse_args()

    common.ensure_env_loaded()
    jev = JevClient()
    if not jev.available:
        print("FATAL: no JEV_API_KEY/TYPESAFE_API_KEY set in the environment — aborting.", file=sys.stderr)
        return 1

    targets = list(_DECISIONS) if args.decision == "all" else [args.decision]
    overall_summary = {}
    run_started = time.strftime("%Y-%m-%dT%H:%M:%S")

    for key in targets:
        label, fn = _DECISIONS[key]
        print(f"\n{'=' * 70}\n[harness] decision ({key}) — {label} — limit={args.limit}\n{'=' * 70}")
        t0 = time.monotonic()
        try:
            summary = fn(args.limit, jev)
        except Exception as exc:
            print(f"[harness] decision ({key}) raised: {exc}", file=sys.stderr)
            summary = {"decision": key, "error": str(exc)}
        summary["_wall_clock_seconds"] = round(time.monotonic() - t0, 1)
        overall_summary[key] = summary

    common.write_json(
        common.EVIDENCE_DIR / "run_summary.json",
        {"run_started": run_started, "limit": args.limit, "decisions": overall_summary},
    )
    print(f"\n[harness] done. Evidence written under {common.EVIDENCE_DIR}")
    print(f"[harness] run summary: {common.EVIDENCE_DIR / 'run_summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
