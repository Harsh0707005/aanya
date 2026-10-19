"""CLI for the humanise post-processor.

    aanya-humanise < in.md                      # stdin → stdout (deterministic)
    aanya-humanise --level heavy in.md
    aanya-humanise --stage llm in.md            # Stage 1 + optional LLM
    aanya-humanise --report in.md               # readable before/after report
    aanya-humanise --json in.md                 # machine-readable report
    aanya-humanise --no-markdown in.txt

Reads a file argument or stdin. Writes the rewritten text to stdout by
default; --report / --json write the report instead. Stage 2 is off unless
--stage llm (or the AANYA_HUMANISE/AANYA_HUMANISE_LLM env flags) selects it.
"""

from __future__ import annotations

import argparse
import json
import sys

from .pipeline import process, STAGE_OFF, STAGE_DETERMINISTIC, STAGE_LLM
from . import report as _report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aanya-humanise", description="Deterministic (+ optional LLM) de-LLM / humanising post-processor")
    ap.add_argument("file", nargs="?", help="input file; omit to read stdin")
    ap.add_argument("--level", choices=["light", "standard", "heavy"], default="standard",
                    help="deterministic aggressiveness (default standard)")
    ap.add_argument("--stage", choices=["off", "deterministic", "llm"], default=None,
                    help="off | deterministic (default) | llm (deterministic+LLM); also set by AANYA_HUMANISE")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--no-markdown", action="store_true", help="treat input as plain text, not markdown")
    ap.add_argument("--report", action="store_true", help="print a readable before/after report instead of the text")
    ap.add_argument("--json", action="store_true", help="print a JSON report instead of the text")
    args = ap.parse_args(argv)

    if args.file:
        with open(args.file, "r", encoding="utf-8") as fh:
            text = fh.read()
    else:
        text = sys.stdin.read()

    stage = {"off": STAGE_OFF, "deterministic": STAGE_DETERMINISTIC, "llm": STAGE_LLM}.get(args.stage) if args.stage else None
    result = process(text, level=args.level, seed=args.seed, markdown=not args.no_markdown, stage=stage)

    if args.json:
        print(json.dumps(_report.build_report(result), indent=2))
    elif args.report:
        print(_report.render_report(result, source_text=text))
    else:
        sys.stdout.write(result.text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
