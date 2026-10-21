"""Outcome evals: aanya is used the way a stranger would use her, and each
run is graded on whether the job actually got done — not on whether code ran.

    aanya-eval                 run every scenario, print the scoreboard
    aanya-eval --only safety   run one tag (or a scenario id)
    aanya-eval --list          show the scenarios
    aanya-eval --fail-under 0.8  exit 1 below that pass rate (CI / nightly)

How it stays safe and small:
- every scenario runs as a dedicated EVAL user (never the owner), with
  AANYA_NO_LEARN=1 so nothing it does becomes a memory, lesson or workflow;
- tools with side effects are STUBBED per scenario or BLOCKED by default
  (sandbox.py), so no email, order, shell command or coding agent ever runs;
- the eval user's rows (exchanges, actions, command_log, tasks, memories,
  usage) are deleted after the run — results live in ~/.aanya/evals/ as
  files, not in the database;
- scenarios run in parallel, and the grader is deterministic first (text,
  regex, which tools were called, how many model calls) with a cheap-model
  judge only where a scenario asks for one.

Scenario files: orchestrator/evals/scenarios/*.json. See docs/evals.md.
"""
