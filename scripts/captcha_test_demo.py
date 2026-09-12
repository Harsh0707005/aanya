#!/usr/bin/env python
"""Live test driver for the CAPTCHA-solving pipeline (orchestrator/captcha/).

Three modes:
  1. Default (live demo): for a bounded number of attempts (default 5,
     hard-capped at 10 — this never loops forever), navigate aanya's
     automation browser fresh to https://accounts.hcaptcha.com/demo, click
     the checkbox, run the full solve() pipeline, and record what happened
     — the challenge prompt, detected kind/rows/cols where applicable, what
     was clicked, whether the response token became non-empty, elapsed
     seconds, and the reason for any failure. Self-rate-limits with a sleep
     between attempts.
  2. --class2-synthetic: no browser needed at all. Runs the Class 2 motion
     pipeline against a deterministic synthetic animated fixture (see
     tests/fixtures/captcha/synth_frames.py) and reports whether the CV
     pipeline correctly identified the intended mover. This is the honest
     way to test the animated path — a real animated hCaptcha challenge was
     never observed on the demo target during development, which
     consistently served a static 4x4 grid (see docs/captcha.md).
  3. --class1-only: reload the live demo fresh and open the challenge, up to
     `--opens` times (default 6), classifying what's served each time. An
     ANIMATED challenge is skipped (not counted, not attempted) and the loop
     reloads and tries again; only once a STATIC GRID is served does it run
     the full Class 1 pipeline end to end and record the result. This is the
     honest way to test the static-grid path in isolation, since the default
     live-demo mode above just solves whatever the demo happens to serve —
     which challenge kind that is varies over time (see docs/captcha.md).
     If no static grid is ever served within `--opens` tries, this says so
     plainly rather than fabricating a result — a legitimate outcome.

Writes a JSON report to docs/captcha_test_report.json and a markdown summary
to docs/captcha_test_report.md.

Usage:
  .venv/bin/python scripts/captcha_test_demo.py                  # live demo, 5 attempts
  .venv/bin/python scripts/captcha_test_demo.py --attempts 2
  .venv/bin/python scripts/captcha_test_demo.py --attempts 3 --verbose
  .venv/bin/python scripts/captcha_test_demo.py --class2-synthetic
  .venv/bin/python scripts/captcha_test_demo.py --class1-only
  .venv/bin/python scripts/captcha_test_demo.py --class1-only --opens 4 --verbose

`--verbose` sets AANYA_CAPTCHA_DEBUG=1 before calling solve(), so every
canvas-wait poll round (context id, has_canvas, prompt, banner state) is
printed to stderr as it happens — for diagnosing a failed attempt in one run
instead of re-running blind.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(_REPO_ROOT / ".env")

from orchestrator.captcha import detect, imageops, solve  # noqa: E402
from orchestrator.tools import browser_mcp  # noqa: E402

_DEMO_URL = "https://accounts.hcaptcha.com/demo"
_REPORT_JSON = _REPO_ROOT / "docs" / "captcha_test_report.json"
_REPORT_MD = _REPO_ROOT / "docs" / "captcha_test_report.md"
# hCaptcha degrades a session under repeated automated interaction, so this
# paces attempts a few seconds apart and keeps the cap low by default —
# never intended to loop indefinitely.
_BETWEEN_ATTEMPTS_SLEEP = 6.0
_MAX_ATTEMPTS_HARD_CAP = 4
# --class1-only: bounded reload+reopen loop dedicated to getting an isolated
# measurement of the static-grid path (see the module docstring). Same
# "never loop forever, pace it out" reasoning as the default live-demo mode.
_CLASS1_ONLY_MAX_OPENS_HARD_CAP = 6
_CLASS1_ONLY_PACING_SECONDS = 5.0


def _navigate_fresh() -> str | None:
    problem = browser_mcp.ensure_browser_reachable()
    if problem:
        return problem
    outcome = browser_mcp._server().call("browser_navigate", {"url": _DEMO_URL})
    if outcome.is_error:
        return outcome.text or "error: navigation failed"
    time.sleep(2.5)  # let the checkbox iframe finish loading
    return None


def _classify_kind(animated: bool | None) -> str | None:
    if animated is None:
        return None
    return "class2_animated" if animated else "class1_static"


def run_live_demo(attempts: int) -> dict:
    results = []
    for i in range(1, attempts + 1):
        record: dict = {"attempt": i, "prompt_text": None, "animated": None, "challenge_kind": None}
        err = _navigate_fresh()
        if err:
            record.update(outcome="error", reason=err)
            results.append(record)
            print(f"[attempt {i}] navigation failed: {err}")
            time.sleep(_BETWEEN_ATTEMPTS_SLEEP)
            continue

        det_before = detect.detect_host(url_substr="hcaptcha")
        record["vendor"] = det_before.vendor

        # solve() calls this (best-effort — see solve.py's `_notify`) once
        # the canvas-wait resolves and again once static/animated
        # classification is known, so the report captures the DETECTED
        # challenge per attempt, not just the final result string.
        def _on_attempt(info: dict, _record=record) -> None:
            if "prompt_text" in info and info["prompt_text"]:
                _record["prompt_text"] = info["prompt_text"]
            if "has_canvas" in info:
                _record["has_canvas"] = info["has_canvas"]
            if "error_text" in info and info["error_text"]:
                _record["banner_text"] = info["error_text"]
            if "animated" in info:
                _record["animated"] = info["animated"]
                _record["challenge_kind"] = _classify_kind(info["animated"])

        # max_attempts=1: solve() itself would otherwise retry internally up
        # to 3x per call, which combined with this script's own attempt loop
        # could reach far more than the intended attempt cap of real
        # interactions against the live CAPTCHA. The script's own loop
        # (capped at _MAX_ATTEMPTS_HARD_CAP) is the single source of truth
        # for how many times this actually pokes the real challenge.
        t0 = time.monotonic()
        result_str = solve.solve(url_substr="hcaptcha", max_attempts=1, on_attempt=_on_attempt)
        elapsed = time.monotonic() - t0

        det_after = detect.detect_host(url_substr="hcaptcha")
        record.update(
            result=result_str,
            elapsed_seconds=round(elapsed, 1),
            solved_after=det_after.solved,
        )
        results.append(record)
        print(
            f"[attempt {i}] kind={record['challenge_kind']} prompt={record['prompt_text']!r} "
            f"-> {result_str}  ({elapsed:.1f}s, solved_after={det_after.solved})"
        )
        time.sleep(_BETWEEN_ATTEMPTS_SLEEP)
    return {"mode": "live_demo", "target": _DEMO_URL, "attempts": results}


def run_class1_only(max_opens: int) -> dict:
    """Reload the demo fresh and open the challenge up to `max_opens` times,
    classifying what's served each round. An animated round is SKIPPED (not
    a failure — just doesn't count) and the loop reloads and tries again;
    the moment a static grid shows up, the full Class 1 pipeline runs end to
    end and this stops (success or failure, either way it's a real
    measurement). If no static grid is ever served, this says so plainly
    rather than fabricating a result."""
    results: list[dict] = []
    measured_class1 = False
    for i in range(1, max_opens + 1):
        record: dict = {
            "open": i,
            "prompt_text": None,
            "animated": None,
            "challenge_kind": None,
            "rows": None,
            "cols": None,
            "cells": None,
        }
        click_attempts: list[dict] = []
        err = _navigate_fresh()
        if err:
            record.update(outcome="error", reason=err)
            results.append(record)
            print(f"[open {i}] navigation failed: {err}")
            time.sleep(_CLASS1_ONLY_PACING_SECONDS)
            continue

        det_before = detect.detect_host(url_substr="hcaptcha")
        record["vendor"] = det_before.vendor

        def _on_attempt(info: dict, _record=record, _clicks=click_attempts) -> None:
            if "prompt_text" in info and info["prompt_text"]:
                _record["prompt_text"] = info["prompt_text"]
            if "has_canvas" in info:
                _record["has_canvas"] = info["has_canvas"]
            if "error_text" in info and info["error_text"]:
                _record["banner_text"] = info["error_text"]
            if "animated" in info:
                _record["animated"] = info["animated"]
                _record["challenge_kind"] = _classify_kind(info["animated"])
            if "rows" in info:
                _record["rows"] = info["rows"]
                _record["cols"] = info["cols"]
                _record["instruction"] = info.get("instruction")
            if "cells" in info:
                _record["cells"] = info["cells"]
                _record["select_confidence"] = info.get("select_confidence")
            if "click_attempt" in info:
                _clicks.append(
                    {
                        "attempt": info["click_attempt"],
                        "submit_label_before": info.get("submit_label_before"),
                        "submit_label_after": info.get("submit_label_after"),
                        "registered": info.get("registered"),
                    }
                )

        t0 = time.monotonic()
        result_str = solve.class1_only(url_substr="hcaptcha", on_attempt=_on_attempt)
        elapsed = time.monotonic() - t0

        det_after = detect.detect_host(url_substr="hcaptcha")
        record.update(
            result=result_str,
            click_attempts=click_attempts,
            elapsed_seconds=round(elapsed, 1),
            solved_after=det_after.solved,
        )
        if "vision_refused" in result_str:
            record["outcome"] = "vision_refused"
        elif result_str.startswith("skipped:"):
            record["outcome"] = "skipped_animated"
        elif result_str.startswith("solved:"):
            record["outcome"] = "solved"
        else:
            record["outcome"] = "not_measured_or_failed"
        results.append(record)
        print(
            f"[open {i}] kind={record['challenge_kind']} prompt={record['prompt_text']!r} "
            f"rows={record['rows']} cols={record['cols']} cells={record['cells']} "
            f"-> {result_str}  ({elapsed:.1f}s, solved_after={det_after.solved})"
        )

        if record["challenge_kind"] == "class1_static":
            # A real, isolated Class 1 measurement happened this round
            # (solved, failed, or needs_human all count — the point is it
            # was actually a static grid) — that's what this mode exists to
            # measure, so stop here rather than burning more opens.
            measured_class1 = True
            break
        # Anything else this round — an animated challenge (skipped:), or a
        # connection/canvas/detection hiccup that never even reached
        # classification — is NOT a Class 1 measurement either way. Reload
        # and try again rather than giving up on the first non-static round.
        time.sleep(_CLASS1_ONLY_PACING_SECONDS)
    else:
        print(
            f"\nClass 1 (static grid) could not be measured live this session — "
            f"the demo never served a static grid within {max_opens} open(s). "
            "That's an honest outcome, not a pipeline failure."
        )

    return {
        "mode": "class1_only",
        "target": _DEMO_URL,
        "opens": results,
        "measured_class1": measured_class1,
    }


def _is_expected_mover(track, criterion: str) -> bool:
    """The synthetic fixtures place exactly one mover clearly above these
    thresholds (see tests/fixtures/captcha/synth_frames.py) — track linking
    order isn't guaranteed to match generation order, so correctness is
    judged by the chosen track's OWN measured stat, not by an assumed id."""
    if criterion == "fastest":
        return track.mean_speed() > 10.0
    if criterion == "highest":
        return track.vertical_amplitude() > 50.0
    return False


def run_class2_synthetic() -> dict:
    from tests.fixtures.captcha import synth_frames

    cases = [
        ("fastest", synth_frames.generate_animated_frames(n_frames=20)),
        ("highest", synth_frames.generate_highest_jump_frames(n_frames=20)),
    ]
    outcomes = []
    for criterion, frames in cases:
        motion = imageops.motion_analysis(frames)
        chosen, info = imageops.pick_mover(motion, criterion)
        correct = chosen is not None and _is_expected_mover(chosen, criterion)
        outcomes.append(
            {
                "criterion": criterion,
                "n_tracks": len(motion.tracks),
                "chosen_track_id": chosen.id if chosen else None,
                "ambiguous": info.get("ambiguous"),
                "correct": correct,
                "track_stats": info.get("tracks"),
            }
        )
        print(f"[class2-synthetic:{criterion}] chosen_track={chosen.id if chosen else None} correct={correct}")
    return {"mode": "class2_synthetic", "outcomes": outcomes}


def _write_report(data: dict) -> None:
    _REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    _REPORT_JSON.write_text(json.dumps(data, indent=2, default=str))

    lines = ["# CAPTCHA solving test report", "", f"Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
    if data["mode"] == "live_demo":
        lines.append(f"Mode: live demo against {data['target']}")
        lines.append("")
        lines.append("| attempt | vendor | kind | prompt | result | elapsed(s) | solved after |")
        lines.append("|---|---|---|---|---|---|---|")
        for r in data["attempts"]:
            lines.append(
                f"| {r.get('attempt')} | {r.get('vendor', '?')} | {r.get('challenge_kind') or '?'} | "
                f"{r.get('prompt_text') or '?'} | "
                f"{r.get('result', r.get('reason', '?'))} | "
                f"{r.get('elapsed_seconds', '?')} | {r.get('solved_after', '?')} |"
            )
    elif data["mode"] == "class1_only":
        lines.append(f"Mode: class1-only live measurement against {data['target']}")
        lines.append(f"Measured Class 1 (static grid) this session: {data['measured_class1']}")
        lines.append("")
        lines.append("| open | vendor | kind | prompt | rows | cols | cells | result | elapsed(s) | solved after |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|")
        for r in data["opens"]:
            lines.append(
                f"| {r.get('open')} | {r.get('vendor', '?')} | {r.get('challenge_kind') or '?'} | "
                f"{r.get('prompt_text') or '?'} | {r.get('rows') or '?'} | {r.get('cols') or '?'} | "
                f"{r.get('cells') or '?'} | {r.get('result', r.get('reason', '?'))} | "
                f"{r.get('elapsed_seconds', '?')} | {r.get('solved_after', '?')} |"
            )
    else:
        lines.append("Mode: class2 synthetic (motion pipeline only, no browser — see docs/captcha.md for why)")
        lines.append("")
        lines.append("| criterion | tracks found | chosen track | ambiguous | correct |")
        lines.append("|---|---|---|---|---|")
        for o in data["outcomes"]:
            lines.append(
                f"| {o['criterion']} | {o['n_tracks']} | {o['chosen_track_id']} | "
                f"{o['ambiguous']} | {o['correct']} |"
            )
    _REPORT_MD.write_text("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--attempts", type=int, default=3,
        help=f"Number of live attempts (default 3, hard-capped at {_MAX_ATTEMPTS_HARD_CAP}).",
    )
    parser.add_argument(
        "--class2-synthetic", action="store_true",
        help="Run the animated/motion pipeline against a synthetic fixture instead of the live browser.",
    )
    parser.add_argument(
        "--class1-only", action="store_true",
        help=(
            "Reload the live demo and open the challenge up to --opens times, skipping/reloading "
            "past any animated challenge until a static grid is served, then run only the Class 1 "
            "pipeline against it — an isolated measurement of the static-grid path."
        ),
    )
    parser.add_argument(
        "--opens", type=int, default=_CLASS1_ONLY_MAX_OPENS_HARD_CAP,
        help=f"For --class1-only: max reload+reopen tries (default/hard-cap {_CLASS1_ONLY_MAX_OPENS_HARD_CAP}).",
    )
    parser.add_argument(
        "--verbose", action="store_true",
        help="Print each canvas-wait poll round's frame state to stderr (sets AANYA_CAPTCHA_DEBUG=1).",
    )
    args = parser.parse_args()

    if args.verbose:
        os.environ["AANYA_CAPTCHA_DEBUG"] = "1"

    if args.class2_synthetic:
        data = run_class2_synthetic()
    elif args.class1_only:
        data = run_class1_only(max(1, min(args.opens, _CLASS1_ONLY_MAX_OPENS_HARD_CAP)))
    else:
        data = run_live_demo(max(1, min(args.attempts, _MAX_ATTEMPTS_HARD_CAP)))

    _write_report(data)
    print(f"\nReport written to {_REPORT_MD} and {_REPORT_JSON}")


if __name__ == "__main__":
    main()
