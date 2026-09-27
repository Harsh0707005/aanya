"""Jev integration stage-1 replay harness.

Read-only measurement tooling: reconstructs real inputs from this project's
own Postgres tables and compares the existing (expensive) LLM-based decision
paths against typesafe.ai's Jev API on the SAME inputs. Never wires Jev into
any live decision — see docs/jev-integration-stage1-report.md.

Run as: python -m scripts.jev_replay.harness --decision <a|b|c|d|all> --limit <n>
"""
