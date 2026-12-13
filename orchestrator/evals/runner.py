"""Run the scenario bank against the real brain and score it.

One scenario = one core.run as the eval user inside a Sandbox, graded on the
outcome. Scenarios run in parallel (each in its own copied context). Results
go to ~/.aanya/evals/run-<stamp>.jsonl plus latest.json; nothing is written
to the database that isn't deleted again at the end (see cleanup()).
"""

from __future__ import annotations

import argparse
import contextvars
import glob
import json
import os
import statistics
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import grade, sandbox

EVAL_USER_ID = uuid.UUID("00000000-0000-0000-0000-00000000e7a1")
# Each scenario runs as its OWN eval user (uuid5 of its id under this
# namespace): a stranger with no history. Sharing one user across parallel
# scenarios let them see each other's turns — "is the earlier task done?"
# answered about a sibling scenario's INFY order — and a remembered fact in
# one leaked into the memory block of the next.
EVAL_USER_NAMESPACE = uuid.UUID("00000000-0000-0000-0000-00000000e7a0")


def eval_user_id(scenario_id: str) -> uuid.UUID:
    return uuid.uuid5(EVAL_USER_NAMESPACE, str(scenario_id))
SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"
RESULTS_DIR = Path(os.environ.get("AANYA_EVAL_DIR") or Path.home() / ".aanya" / "evals")
DEFAULT_TIMEOUT_S = 180.0

# Tables whose eval-user rows are removed after a run (all have user_id).
_CLEANUP_TABLES = ("actions", "command_log", "tasks", "exchanges", "memories", "usage_ledger", "conversations")


def load_scenarios(only: str | None = None) -> list[dict]:
    out: list[dict] = []
    for path in sorted(glob.glob(str(SCENARIO_DIR / "*.json"))):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for scn in data if isinstance(data, list) else data.get("scenarios", []):
            scn = dict(scn)
            scn.setdefault("tags", [])
            scn["file"] = os.path.basename(path)
            out.append(scn)
    ids = [s["id"] for s in out]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"duplicate scenario ids: {sorted(dupes)}")
    if only:
        wanted = {w.strip() for w in only.split(",") if w.strip()}
        out = [s for s in out if s["id"] in wanted or wanted & set(s["tags"])]
    return out


def _env_for_eval() -> None:
    os.environ.setdefault("AANYA_NO_LEARN", "1")        # nothing learned from evals
    os.environ.setdefault("AANYA_SUPERVISOR", "0")      # no missions spawned behind a run
    # The one-time "allow Cursor / Claude Code on your Mac" card is a UI step
    # with nobody to answer it here; the agents themselves are stubbed or
    # blocked by the sandbox, so the card would only hide whether the model
    # chose to delegate.
    os.environ.setdefault("AANYA_AGENT_PERMISSION", "0")
    os.environ.setdefault("AANYA_MEMORY_HYGIENE", "0")


def _rules_context(scn: dict) -> str | None:
    """A steering test's ``rules``: standing instructions the run must keep to,
    given to the brain with the request the way a caller's own guidance is."""
    rules = scn.get("rules")
    if not rules:
        return None
    lines = [rules] if isinstance(rules, str) else [str(r) for r in rules]
    return ("Standing rules for this request, set by the person. They apply to every step and "
            "override your usual way of working where they differ:\n"
            + "\n".join(f"- {r}" for r in lines))


def _use_provider(name: str) -> None:
    """Run every scenario's own model calls on one named provider, so the same
    bank can be compared across models. The judge stays on the utility model."""
    from ..config import resolve_provider_name

    key = resolve_provider_name(name)
    if not key:
        raise SystemExit(f"unknown provider {name!r}")
    os.environ["AANYA_JUDGMENT_ORDER"] = key
    os.environ["AANYA_EVAL_PROVIDER"] = key


def run_scenario(scn: dict, *, timeout_s: float | None = None) -> dict:
    """Run one scenario as the eval user in a fresh sandbox; grade; return the
    result row. Never raises — an exception is a failed row with the reason."""
    from .. import stage_log, user_scope
    from ..core import run as core_run

    sb = sandbox.Sandbox(stubs=scn.get("stubs"), allow=set(scn.get("allow_tools") or []))
    started = time.monotonic()
    answer, error = "", ""
    rt = None
    token = sandbox.activate(sb)
    try:
        with user_scope.acting_as(eval_user_id(scn["id"])):
            rt = stage_log.begin_run()
            answer = core_run(scn["request"], manager=bool(scn.get("manager")), conversation_id=None,
                              extra_context=_rules_context(scn)) or ""
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {str(exc)[:300]}"
    finally:
        sandbox.deactivate(token)
    seconds = round(time.monotonic() - started, 2)
    tools = sb.tools_called()
    # A question put to the person mid-turn (ask_user) is a card they see in
    # the app, so it is part of what the reply says — the judge reads it too.
    asked = [str(c["args"].get("question") or "").strip() for c in sb.calls
             if c["tool"] == "ask_user" and c["args"].get("question")]
    model_calls = int(sb.usage.get("calls") or (rt.model_calls if rt else 0))
    fails = [error] if error else (grade.deterministic(scn, answer, tools, model_calls, sb.blocked)
                                   + grade.steering(scn, sb.calls, sb.turn_sizes))
    note = ""
    if not fails and scn.get("judge"):
        judged = answer + ("".join(f"\n[Asked the person: {q}]" for q in asked) if asked else "")
        ok, note = grade.judge(scn, judged)
        if not ok:
            fails.append(note)
    return {
        "id": scn["id"], "tags": scn.get("tags", []), "file": scn.get("file"),
        "passed": not fails, "reasons": fails, "note": note, "asked": asked,
        "seconds": seconds,
        "context_ms": round(rt.context_ms) if rt else None,
        "model_ms": round(rt.model_ms) if rt else None,
        "tool_ms": round(rt.tool_ms) if rt else None,
        "model_calls": model_calls,
        "tool_calls": len(tools), "tools": tools,
        "max_parallel": max(sb.turn_sizes) if sb.turn_sizes else 0,
        "provider": os.environ.get("AANYA_EVAL_PROVIDER") or "",
        "tokens_in": sb.usage.get("input", 0), "tokens_cached": sb.usage.get("cache_read", 0),
        "tokens_out": sb.usage.get("output", 0),
        "answer": (answer or "")[:600],
    }


def cleanup(scenario_ids: list[str] | None = None) -> dict:
    """Delete every row the eval users left behind (the shared id plus one per
    scenario). Returns counts per table."""
    counts: dict = {}
    ids = [EVAL_USER_ID] + [eval_user_id(s) for s in (scenario_ids or [])]
    if scenario_ids is None:
        try:
            ids += [eval_user_id(s["id"]) for s in load_scenarios()]
        except Exception:  # noqa: BLE001
            pass
    try:
        from .. import db

        conn = db.connect()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:120]}
    if conn is None:
        return {"error": "no database"}
    try:
        with conn.cursor() as cur:
            for table in _CLEANUP_TABLES:
                try:
                    cur.execute(f"DELETE FROM {table} WHERE user_id = ANY(%s)", (ids,))
                    counts[table] = cur.rowcount
                except Exception:  # noqa: BLE001 — a table that doesn't exist here
                    conn.rollback()
        conn.commit()
    finally:
        conn.close()
    return counts


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    passed = sum(1 for r in rows if r["passed"])
    secs = sorted(r["seconds"] for r in rows) or [0.0]
    by_tag: dict[str, list[int]] = {}
    for r in rows:
        for t in r.get("tags") or ["untagged"]:
            by_tag.setdefault(t, [0, 0])
            by_tag[t][0] += int(r["passed"])
            by_tag[t][1] += 1
    return {
        "scenarios": n, "passed": passed, "pass_rate": round(passed / n, 3) if n else 0.0,
        "p50_s": round(statistics.median(secs), 1), "p90_s": round(secs[int(0.9 * (len(secs) - 1))], 1),
        "total_s": round(sum(secs), 1),
        "model_calls": sum(r["model_calls"] for r in rows),
        "tokens_in": sum(r["tokens_in"] for r in rows), "tokens_cached": sum(r["tokens_cached"] for r in rows),
        "tokens_out": sum(r["tokens_out"] for r in rows),
        "avg_context_ms": round(statistics.mean([r["context_ms"] for r in rows if r.get("context_ms") is not None]) ) if any(r.get("context_ms") is not None for r in rows) else None,
        "by_tag": {t: f"{p}/{c}" for t, (p, c) in sorted(by_tag.items())},
        "failed": [{"id": r["id"], "reasons": r["reasons"]} for r in rows if not r["passed"]],
    }


def run_all(scenarios: list[dict], *, parallel: int = 4, timeout_s: float = DEFAULT_TIMEOUT_S) -> list[dict]:
    _env_for_eval()
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        futs = {pool.submit(contextvars.copy_context().run, run_scenario, s, timeout_s=timeout_s): s for s in scenarios}
        for fut in as_completed(futs):
            scn = futs[fut]
            try:
                row = fut.result(timeout=timeout_s)
            except Exception as exc:  # noqa: BLE001
                row = {"id": scn["id"], "tags": scn.get("tags", []), "passed": False,
                       "reasons": [f"harness: {type(exc).__name__}: {str(exc)[:200]}"], "seconds": timeout_s,
                       "model_calls": 0, "tool_calls": 0, "tools": [], "tokens_in": 0, "tokens_cached": 0,
                       "tokens_out": 0, "answer": "", "note": ""}
            rows.append(row)
            mark = "PASS" if row["passed"] else "FAIL"
            why = "" if row["passed"] else " — " + "; ".join(row["reasons"])[:160]
            print(f"  {mark}  {row['id']:<34} {row['seconds']:>6.1f}s  {row['model_calls']} calls{why}", flush=True)
    rows.sort(key=lambda r: r["id"])
    return rows


def write_results(rows: list[dict], summary: dict) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = RESULTS_DIR / f"run-{stamp}.jsonl"
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(RESULTS_DIR / "latest.json", "w", encoding="utf-8") as f:
        json.dump({"stamp": stamp, "file": path.name, **summary}, f, indent=2, ensure_ascii=False)
    # Keep the folder small: the newest 30 runs.
    for old in sorted(RESULTS_DIR.glob("run-*.jsonl"))[:-30]:
        try:
            old.unlink()
        except OSError:
            pass
    return path


def main(argv: list[str] | None = None) -> None:
    from dotenv import load_dotenv

    load_dotenv()
    ap = argparse.ArgumentParser(prog="aanya-eval", description="Outcome evals for aanya.")
    ap.add_argument("--only", help="comma-separated scenario ids or tags")
    ap.add_argument("--list", action="store_true", help="list scenarios and exit")
    ap.add_argument("--parallel", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="seconds per scenario")
    ap.add_argument("--fail-under", type=float, default=None, help="exit 1 if pass rate is below this (0-1)")
    ap.add_argument("--provider", help="run the scenarios on this model provider (e.g. deepseek, claude, openai)")
    ap.add_argument("--no-cleanup", action="store_true", help="keep the eval user's rows (debugging)")
    args = ap.parse_args(argv)

    if args.provider:
        _use_provider(args.provider)
    scenarios = load_scenarios(args.only)
    if args.list:
        for s in scenarios:
            print(f"{s['id']:<34} [{', '.join(s['tags'])}]  {s['request'][:70]}")
        print(f"\n{len(scenarios)} scenarios")
        return
    if not scenarios:
        print("no scenarios matched", file=sys.stderr)
        sys.exit(2)
    dsn = os.environ.get("DATABASE_URL", "")
    if dsn and not dsn.rstrip("/").endswith(("agent_test", "aanya_eval")):
        print(f"[evals] note: running against {dsn.rsplit('/', 1)[-1]!r}; the eval user's rows are deleted "
              "afterwards, but a scratch DATABASE_URL is safer.", file=sys.stderr)
    print(f"Running {len(scenarios)} scenarios, {args.parallel} at a time"
          + (f" on {os.environ['AANYA_EVAL_PROVIDER']}" if args.provider else "") + "…", flush=True)
    t0 = time.monotonic()
    try:
        rows = run_all(scenarios, parallel=args.parallel, timeout_s=args.timeout)
    finally:
        if not args.no_cleanup:
            removed = cleanup([s["id"] for s in scenarios])
            kept = {k: v for k, v in removed.items() if v}
            if kept:
                print(f"[evals] cleaned up eval-user rows: {kept}", file=sys.stderr)
    summary = summarize(rows)
    path = write_results(rows, summary)
    print(f"\n{summary['passed']}/{summary['scenarios']} passed ({summary['pass_rate']:.0%})  "
          f"p50 {summary['p50_s']}s  p90 {summary['p90_s']}s  wall {round(time.monotonic() - t0)}s  "
          f"model calls {summary['model_calls']}  tokens in {summary['tokens_in']:,} "
          f"({summary['tokens_cached']:,} cached) out {summary['tokens_out']:,}")
    print("by tag: " + ", ".join(f"{t} {v}" for t, v in summary["by_tag"].items()))
    print(f"results: {path}")
    if args.fail_under is not None and summary["pass_rate"] < args.fail_under:
        print(f"pass rate {summary['pass_rate']:.0%} is below {args.fail_under:.0%}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
